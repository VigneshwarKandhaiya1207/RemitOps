"""Typed configuration. Every process builds one Settings object at start-up and fails fast."""

import base64
import binascii
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Secrets in .env.example contain this marker. They are fine on a laptop, never in CI or a demo.
PLACEHOLDER_MARKER = "change-me"


class _Group(BaseModel):
    """Base for settings groups. Validation errors must never echo raw input: it may be a secret."""

    model_config = ConfigDict(hide_input_in_errors=True)


class DatabaseSettings(_Group):
    app_url: SecretStr
    # Only Alembic needs the migrator, which owns the schema. Processes that do not migrate (the
    # API, workers) are started without it, so they never hold the schema owner's credentials.
    migrator_url: SecretStr | None = None
    # Only the bulk worker writes runbooks, as remitops_ingest; nothing else is given its URL.
    ingest_url: SecretStr | None = None
    pool_size: int = Field(default=5, ge=1, le=50)
    statement_timeout_ms: int = Field(default=15_000, ge=100)

    @field_validator("app_url", "migrator_url", "ingest_url")
    @classmethod
    def _psycopg_driver(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("database URLs must start with postgresql+psycopg://")
        return value

    def require_migrator_url(self) -> SecretStr:
        """The migrator's URL, for code that migrates. Fails with the variable to set."""
        if self.migrator_url is None:
            raise RuntimeError(
                "REMITOPS_DB__MIGRATOR_URL is not set: migrations run as the migrator "
                "and need its URL"
            )
        return self.migrator_url

    def require_ingest_url(self) -> SecretStr:
        """The ingest role's URL, for code that writes runbooks. Fails naming the variable."""
        if self.ingest_url is None:
            raise RuntimeError(
                "REMITOPS_DB__INGEST_URL is not set: runbooks are written as remitops_ingest, "
                "by the bulk worker only"
            )
        return self.ingest_url


class RedisSettings(_Group):
    core_url: SecretStr
    cache_url: SecretStr

    @field_validator("core_url", "cache_url")
    @classmethod
    def _redis_scheme(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("redis URLs must start with redis:// or rediss://")
        return value


class WorkerSettings(_Group):
    """Celery workers. The broker is Redis core; these say how long a task may take."""

    # How long Redis waits for a task to be acknowledged before handing it to another worker.
    # Above the longest a task may run, or a task still running would start a second time.
    visibility_timeout_seconds: int = Field(default=7200, ge=10)
    # The hard time limit every task gets unless it sets its own; a warning comes at 90%.
    time_limit_seconds: int = Field(default=600, ge=1)

    @model_validator(mode="after")
    def _visibility_above_time_limit(self) -> Self:
        if self.visibility_timeout_seconds <= self.time_limit_seconds:
            raise ValueError(
                "workers.visibility_timeout_seconds must be longer than workers.time_limit_seconds,"
                " or a task still running would be handed to a second worker"
            )
        return self


class KnowledgeSettings(_Group):
    """How runbooks are cut into chunks (ADR-0004, ADR-0007). Sizes are in tokens.

    Every chunk records these values (with the chunker's version) as its document's chunking
    key, so changing one chunks every document again on the next run.
    """

    chunk_target_tokens: int = Field(default=500, ge=1)
    chunk_overlap: float = Field(default=0.15, ge=0, lt=0.5)  # a share of the target
    chunk_merge_below_tokens: int = Field(default=100, ge=0)
    chunk_code_max_tokens: int = Field(default=1500, ge=1)  # code is cut only above this
    # The title and heading path embedded in front of each chunk (ADR-0004, rule 7). Off only to
    # measure what it is worth (S2-14b): the cuts and the full-text index stay the same.
    chunk_heading_prefix: bool = True

    @model_validator(mode="after")
    def _limits_fit_together(self) -> Self:
        if self.chunk_merge_below_tokens >= self.chunk_target_tokens:
            raise ValueError(
                "knowledge.chunk_merge_below_tokens must be below knowledge.chunk_target_tokens"
            )
        if self.chunk_code_max_tokens < self.chunk_target_tokens:
            raise ValueError(
                "knowledge.chunk_code_max_tokens must be at least knowledge.chunk_target_tokens"
            )
        return self


# OpenAI's embedding models this code knows, with the dimensions each returns unless asked for
# fewer. An older model (text-embedding-ada-002) cannot shorten its vectors, so it is not offered.
OPENAI_EMBEDDING_MODELS = {"text-embedding-3-small": 1536, "text-embedding-3-large": 3072}
# pgvector's HNSW index takes vectors of up to this many dimensions.
HNSW_MAX_DIMENSIONS = 2000


class EmbeddingSettings(_Group):
    """Which model embeds chunks and questions (ADR-0008, ADR-0009). OpenAI is the default; the
    local model (Text Embeddings Inference, the local-embeddings Compose profile) needs a
    machine with memory to spare."""

    provider: Literal["openai", "tei"] = "openai"
    model: str = "text-embedding-3-small"
    # The model's revision the local server must serve; unset, whichever it serves is recorded.
    revision: str | None = None
    dimensions: int = Field(default=1536, ge=1, le=HNSW_MAX_DIMENSIONS)
    # Text Embeddings Inference, on the Compose network.
    tei_url: str = "http://tei:80"
    # Only processes that embed are given it, as the ingest URL; require_openai_key() asks.
    openai_api_key: SecretStr | None = None
    # Texts per request; a server's own lower limit wins. 32 keeps an OpenAI request of chunks at
    # the longest input under its 300,000-token cap.
    batch_size: int = Field(default=16, ge=1, le=32)
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    # Chunks one embedding run may send at most, checked before any is sent (S2-7b).
    max_texts_per_run: int = Field(default=5000, ge=1)

    @field_validator("openai_api_key", mode="before")
    @classmethod
    def _blank_key_is_no_key(cls, value: object) -> object:
        # Compose passes an unset variable on as an empty one.
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("tei_url")
    @classmethod
    def _http_scheme(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("embeddings.tei_url must start with http:// or https://")
        return value.rstrip("/")

    @model_validator(mode="after")
    def _openai_model_and_key(self) -> Self:
        if self.provider != "openai":
            return self
        native = OPENAI_EMBEDDING_MODELS.get(self.model)
        if native is None:
            raise ValueError(
                "embeddings.model must be one of "
                f"{', '.join(sorted(OPENAI_EMBEDDING_MODELS))} for OpenAI"
            )
        if self.dimensions > native:
            raise ValueError(
                f"embeddings.dimensions: {self.model} returns at most {native} dimensions"
            )
        return self

    def require_openai_key(self) -> SecretStr:
        """The OpenAI key, for code that embeds with OpenAI. Fails naming the variable."""
        if self.openai_api_key is None:
            raise RuntimeError(
                "REMITOPS_EMBEDDINGS__OPENAI_API_KEY is not set: embedding with OpenAI needs it"
            )
        return self.openai_api_key


class RetrievalSettings(_Group):
    """Hybrid search (S2-8a, RAG-5): the nearest vectors and the best full-text matches, each
    ranked, then fused by weighted reciprocal rank fusion. A chunk scores the sum, over the lists
    it is in, of the list's weight divided by rrf_k plus its rank there."""

    top_k: int = Field(default=8, ge=1, le=50)  # results returned
    k_candidates: int = Field(default=50, ge=1, le=1000)  # taken from each list before fusion
    rrf_k: int = Field(default=60, ge=1)
    # Set from evaluation results; a list weighted 0 is not searched at all. The text list weighs
    # half (S2-14c): on symptom questions its matches are less reliable than the nearest vectors,
    # and at half weight hybrid ranked better, losing no question asked by name
    # (eval/reports/2027-01-02-full-text-weight-0.5.md).
    weight_vector: float = Field(default=1.0, ge=0, le=10)
    weight_text: float = Field(default=0.5, ge=0, le=10)
    # The text list's weight for a question that names nothing (S2-14e, text_query.py): 0, so
    # such a question is not searched by text. On questions that describe a symptom its matches
    # found the answer a third of the time and pushed the nearest vectors' answer down; at 0,
    # hybrid matched vector alone (eval/reports/2027-01-02-without-names-0.md).
    weight_text_without_names: float = Field(default=0.0, ge=0, le=10)
    statement_timeout_ms: int = Field(default=3000, ge=1, le=60_000)

    # The evidence gate (S2-9, GRD-3, harness/guardrails.py). The best hit's cosine similarity must
    # reach the active model's threshold: similarity scales differ between models, so each model
    # has its own, and a model with none fails the gate. text-embedding-3-small's sits midway
    # between the highest off-topic best similarity, 0.4739 on the real corpus, and the lowest
    # answered one, 0.5298 over the sample runbooks (design §7). A refusal is the safe error.
    min_relevance: dict[str, Annotated[float, Field(gt=0, le=1)]] = Field(
        default_factory=lambda: {"text-embedding-3-small": 0.50}
    )
    # Distinct documents among the hits that reach the threshold, identical text counted once.
    min_sources: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _can_rank(self) -> Self:
        if self.weight_vector == 0 and self.weight_text == 0:
            raise ValueError("retrieval.weight_vector and weight_text cannot both be 0")
        if self.weight_vector == 0 and self.weight_text_without_names == 0:
            # A question that names nothing would search no list at all.
            raise ValueError(
                "retrieval.weight_vector and weight_text_without_names cannot both be 0"
            )
        if self.k_candidates < self.top_k:
            raise ValueError("retrieval.k_candidates must be at least retrieval.top_k")
        if self.min_sources > self.top_k:
            raise ValueError("retrieval.min_sources cannot exceed retrieval.top_k")
        return self


class GraphSettings(_Group):
    uri: str
    user: str = "neo4j"
    password: SecretStr
    database: str = "neo4j"
    query_timeout_ms: int = Field(default=5_000, ge=100)

    @field_validator("uri")
    @classmethod
    def _bolt_scheme(cls, value: str) -> str:
        if not value.startswith(("bolt://", "bolt+s://", "neo4j://", "neo4j+s://")):
            raise ValueError("graph URI must use bolt:// or neo4j:// (with +s for TLS)")
        return value


class SessionSettings(_Group):
    """Server-side sessions: the key that encrypts users' tokens in Redis, and their lifetimes."""

    # 32 random bytes, base64url-encoded. Generate one with:
    #   python -c "import secrets; print(secrets.token_urlsafe(32))"
    encryption_key: SecretStr
    idle_timeout_seconds: int = Field(default=30 * 60, ge=60)
    absolute_timeout_seconds: int = Field(default=8 * 60 * 60, ge=60)
    # __Host- makes browsers refuse the cookie unless it is Secure, host-only and Path=/.
    cookie_name: str = "__Host-remitops_session"

    @field_validator("encryption_key")
    @classmethod
    def _key_is_32_bytes(cls, value: SecretStr) -> SecretStr:
        if len(_decode_key(value.get_secret_value())) != 32:
            raise ValueError("the session encryption key must be 32 random bytes, base64url")
        return value

    @field_validator("cookie_name")
    @classmethod
    def _host_prefix(cls, value: str) -> str:
        if not value.startswith("__Host-"):
            raise ValueError("the session cookie name must start with __Host-")
        return value

    @model_validator(mode="after")
    def _idle_within_absolute(self) -> Self:
        if self.idle_timeout_seconds > self.absolute_timeout_seconds:
            raise ValueError("the idle timeout cannot be longer than the absolute timeout")
        return self

    def key_bytes(self) -> bytes:
        return _decode_key(self.encryption_key.get_secret_value())


def _decode_key(text: str) -> bytes:
    """base64url with or without padding; b"" when the text is not base64url at all."""
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        return b""


class OidcSettings(_Group):
    """The BFF's OpenID Connect client at Keycloak."""

    # Must equal the tokens' iss claim exactly, so no trailing slash.
    issuer: str
    # Where this process reaches Keycloak for discovery, tokens and keys: inside the Docker
    # network, e.g. http://keycloak:8080/realms/remitops. None means the issuer itself.
    internal_url: str | None = None
    client_id: str = "remitops-bff"
    client_secret: SecretStr
    redirect_uri: str
    http_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30)

    @field_validator("issuer", "redirect_uri")
    @classmethod
    def _https(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("the issuer and redirect URI must start with https://")
        return value

    @field_validator("internal_url")
    @classmethod
    def _http_or_https(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("the internal URL must start with http:// or https://")
        return value

    @field_validator("issuer", "internal_url")
    @classmethod
    def _no_trailing_slash(cls, value: str | None) -> str | None:
        if value is not None and value.endswith("/"):
            raise ValueError("the issuer and internal URL must not end with a trailing slash")
        return value

    def discovery_url(self) -> str:
        return f"{self.internal_url or self.issuer}/.well-known/openid-configuration"


class TelemetrySettings(_Group):
    enabled: bool = True
    otlp_endpoint: str = "http://localhost:4317"
    service_name: str = "remitops-api"
    capture_content: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REMITOPS_",
        env_nested_delimiter="__",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    env: Literal["local", "ci", "demo"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Relative to the working directory. The image has its own copy; no deployment overrides it.
    policy_path: Path = Path("policy/policy.yaml")
    sources_path: Path = Path("sources/sources.yaml")
    redaction_path: Path = Path("guardrails/redaction.yaml")
    db: DatabaseSettings
    redis: RedisSettings
    graph: GraphSettings
    telemetry: TelemetrySettings = Field(default_factory=TelemetrySettings)
    workers: WorkerSettings = Field(default_factory=WorkerSettings)
    knowledge: KnowledgeSettings = Field(default_factory=KnowledgeSettings)
    embeddings: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    # Only processes that sign users in (the API) are given the session key and the client secret.
    session: SessionSettings | None = None
    oidc: OidcSettings | None = None

    def require_session(self) -> SessionSettings:
        """The session settings, for code that handles logins. Fails with the variable to set."""
        if self.session is None:
            raise RuntimeError(
                "REMITOPS_SESSION__ENCRYPTION_KEY is not set: signing users in needs the key "
                "that encrypts their tokens"
            )
        return self.session

    def require_oidc(self) -> OidcSettings:
        """The OIDC settings, for code that handles logins. Fails with the variable to set."""
        if self.oidc is None:
            raise RuntimeError(
                "REMITOPS_OIDC__ISSUER is not set: signing users in needs the BFF's client "
                "settings (issuer, client secret, redirect URI)"
            )
        return self.oidc

    @model_validator(mode="after")
    def _no_placeholder_secrets_outside_local(self) -> Self:
        if self.env == "local":
            return self
        for path, secret in _secrets(self):
            if PLACEHOLDER_MARKER in secret.get_secret_value():
                raise ValueError(
                    f"{path} holds a placeholder secret; not allowed in env={self.env!r}"
                )
        return self


def _secrets(model: BaseModel, prefix: str = "") -> Iterator[tuple[str, SecretStr]]:
    """Yield every SecretStr in a model and its nested models, with a dotted path."""
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, SecretStr):
            yield f"{prefix}{name}", value
        elif isinstance(value, BaseModel):
            yield from _secrets(value, f"{prefix}{name}.")


@lru_cache
def get_settings() -> Settings:
    """The process-wide settings, built once. Tests build their own Settings instead."""
    return Settings()
