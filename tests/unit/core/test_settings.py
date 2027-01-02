"""Typed settings: load from the environment, fail fast on bad values, never render secrets."""

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from remitops.core.settings import Settings

BASE_ENV = {
    "REMITOPS_DB__APP_URL": "postgresql+psycopg://app:pw@localhost:5433/remitops",
    "REMITOPS_DB__MIGRATOR_URL": "postgresql+psycopg://mig:pw@localhost:5433/remitops",
    "REMITOPS_REDIS__CORE_URL": "redis://localhost:6379/0",
    "REMITOPS_REDIS__CACHE_URL": "redis://localhost:6380/0",
    "REMITOPS_GRAPH__URI": "bolt://localhost:7687",
    "REMITOPS_GRAPH__PASSWORD": "pw-local-only",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A clean, known environment: no REMITOPS_ variables leak in from the developer's shell."""
    for key in list(os.environ):
        if key.startswith("REMITOPS_"):
            monkeypatch.delenv(key)
    for key, value in BASE_ENV.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def load() -> Settings:
    """Build settings from the environment only, ignoring any local .env file."""
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_loads_nested_settings_from_environment(env: pytest.MonkeyPatch) -> None:
    settings = load()
    assert settings.env == "local"
    assert settings.db.pool_size == 5
    assert settings.redis.cache_url.get_secret_value().endswith(":6380/0")
    assert settings.graph.user == "neo4j"
    assert settings.telemetry.capture_content is False


def test_missing_required_setting_fails(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_DB__APP_URL")
    with pytest.raises(ValidationError, match="app_url"):
        load()


def test_rejects_database_url_without_psycopg_driver(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__APP_URL", "postgresql://app:pw@localhost/remitops")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()


def test_rejects_non_redis_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_REDIS__CORE_URL", "http://localhost:6379")
    with pytest.raises(ValidationError, match="redis://"):
        load()


def test_rejects_non_bolt_graph_uri(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_GRAPH__URI", "http://localhost:7474")
    with pytest.raises(ValidationError, match="bolt://"):
        load()


def test_secrets_are_not_rendered(env: pytest.MonkeyPatch) -> None:
    rendered = repr(load())
    assert "pw@" not in rendered
    assert "pw-local-only" not in rendered


def test_validation_errors_do_not_echo_secrets(env: pytest.MonkeyPatch) -> None:
    # A short URL so pydantic would print it whole if it echoed the input.
    env.setenv("REMITOPS_DB__APP_URL", "postgresql://a:s3cret@h/db")
    with pytest.raises(ValidationError) as error:
        load()
    assert "s3cret" not in str(error.value)


@pytest.mark.parametrize("shared_env", ["ci", "demo"])
def test_placeholder_secret_rejected_outside_local(
    env: pytest.MonkeyPatch, shared_env: str
) -> None:
    env.setenv("REMITOPS_ENV", shared_env)
    env.setenv("REMITOPS_GRAPH__PASSWORD", "change-me-local-only")
    with pytest.raises(ValidationError, match="placeholder"):
        load()


def test_placeholder_secret_allowed_locally(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_GRAPH__PASSWORD", "change-me-local-only")
    assert load().env == "local"


def test_migrator_url_is_optional_for_processes_that_do_not_migrate(
    env: pytest.MonkeyPatch,
) -> None:
    # The API must be able to run without the schema owner's credentials.
    env.delenv("REMITOPS_DB__MIGRATOR_URL")
    assert load().db.migrator_url is None


def test_requiring_a_missing_migrator_url_names_the_variable(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_DB__MIGRATOR_URL")
    with pytest.raises(RuntimeError, match="REMITOPS_DB__MIGRATOR_URL is not set"):
        load().db.require_migrator_url()


def test_migrator_url_is_still_validated_when_set(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__MIGRATOR_URL", "postgresql://mig:pw@localhost/remitops")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()


def test_the_sources_file_is_found_like_the_policy_file(env: pytest.MonkeyPatch) -> None:
    # Relative to the working directory: /app in the image, the repository locally.
    assert load().sources_path == Path("sources/sources.yaml")


def test_ingest_url_is_optional_for_processes_that_do_not_ingest(env: pytest.MonkeyPatch) -> None:
    # Only the bulk worker holds the credentials that write runbooks.
    assert load().db.ingest_url is None


def test_requiring_a_missing_ingest_url_names_the_variable(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="REMITOPS_DB__INGEST_URL is not set"):
        load().db.require_ingest_url()


def test_ingest_url_is_loaded_and_validated_when_set(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__INGEST_URL", "postgresql+psycopg://remitops_ingest:pw@localhost/db")
    assert load().db.require_ingest_url().get_secret_value().endswith("@localhost/db")

    env.setenv("REMITOPS_DB__INGEST_URL", "postgresql://remitops_ingest:pw@localhost/db")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()


# --- Sessions --------------------------------------------------------------------------------

# 43 base64url characters: exactly 32 bytes, as secrets.token_urlsafe(32) produces.
SESSION_KEY = "Vh3_x0fL2mQ9sT7wYb1cN5dR8gJ4kE6aZpU0iO3lH2s"  # gitleaks:allow (made up)


def test_session_settings_are_optional_for_processes_without_logins(
    env: pytest.MonkeyPatch,
) -> None:
    # Migrations and workers never hold the key that decrypts users' tokens.
    assert load().session is None


def test_requiring_missing_session_settings_names_the_variable(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="REMITOPS_SESSION__ENCRYPTION_KEY is not set"):
        load().require_session()


def test_session_settings_load_with_defaults(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", SESSION_KEY)

    session = load().require_session()

    assert len(session.key_bytes()) == 32
    assert session.idle_timeout_seconds == 30 * 60
    assert session.absolute_timeout_seconds == 8 * 60 * 60
    assert session.cookie_name == "__Host-remitops_session"


@pytest.mark.parametrize(
    "key",
    [SESSION_KEY[:-1], SESSION_KEY + "AAAA", "not base64 at all!!", ""],
    ids=["31-bytes", "35-bytes", "not-base64", "empty"],
)
def test_session_key_must_be_32_bytes_of_base64url(env: pytest.MonkeyPatch, key: str) -> None:
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", key)
    with pytest.raises(ValidationError, match="32 random bytes"):
        load()


def test_session_key_errors_do_not_echo_the_key(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", SESSION_KEY[:-1])
    with pytest.raises(ValidationError) as error:
        load()
    assert SESSION_KEY[:-1] not in str(error.value)


def test_idle_timeout_cannot_exceed_absolute_timeout(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", SESSION_KEY)
    env.setenv("REMITOPS_SESSION__IDLE_TIMEOUT_SECONDS", "7200")
    env.setenv("REMITOPS_SESSION__ABSOLUTE_TIMEOUT_SECONDS", "3600")
    with pytest.raises(ValidationError, match="idle timeout"):
        load()


def test_session_cookie_name_must_keep_the_host_prefix(env: pytest.MonkeyPatch) -> None:
    # __Host- makes browsers refuse the cookie unless it is Secure, host-only and Path=/.
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", SESSION_KEY)
    env.setenv("REMITOPS_SESSION__COOKIE_NAME", "remitops_session")
    with pytest.raises(ValidationError, match="__Host-"):
        load()


def test_placeholder_session_key_rejected_outside_local(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_ENV", "ci")
    env.setenv("REMITOPS_SESSION__ENCRYPTION_KEY", "change-me-local-only-session-encryption-key")
    with pytest.raises(ValidationError, match="placeholder"):
        load()


# --- OIDC (the BFF's client at Keycloak) ------------------------------------------------------

ISSUER = "https://auth.remitops.localhost/realms/remitops"
OIDC_ENV = {
    "REMITOPS_OIDC__ISSUER": ISSUER,
    "REMITOPS_OIDC__CLIENT_SECRET": "bff-secret-local-only",
    "REMITOPS_OIDC__REDIRECT_URI": "https://remitops.localhost/auth/callback",
}


@pytest.fixture
def oidc_env(env: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key, value in OIDC_ENV.items():
        env.setenv(key, value)
    return env


def test_oidc_settings_are_optional_for_processes_without_logins(env: pytest.MonkeyPatch) -> None:
    # Only the API holds the BFF's client secret.
    assert load().oidc is None


def test_requiring_missing_oidc_settings_names_the_variable(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="REMITOPS_OIDC__ISSUER is not set"):
        load().require_oidc()


def test_oidc_settings_load_with_defaults(oidc_env: pytest.MonkeyPatch) -> None:
    oidc = load().require_oidc()

    assert oidc.issuer == ISSUER
    assert oidc.client_id == "remitops-bff"
    assert oidc.internal_url is None
    assert oidc.http_timeout_seconds == 5.0
    # Without an internal URL, discovery goes to the issuer itself.
    assert oidc.discovery_url() == f"{ISSUER}/.well-known/openid-configuration"


def test_discovery_uses_the_internal_url_when_set(oidc_env: pytest.MonkeyPatch) -> None:
    # Containers reach Keycloak on the Docker network; the issuer stays the public https URL.
    oidc_env.setenv("REMITOPS_OIDC__INTERNAL_URL", "http://keycloak:8080/realms/remitops")

    oidc = load().require_oidc()

    assert oidc.issuer == ISSUER
    assert oidc.discovery_url() == (
        "http://keycloak:8080/realms/remitops/.well-known/openid-configuration"
    )


@pytest.mark.parametrize(
    ("variable", "value", "message"),
    [
        ("REMITOPS_OIDC__ISSUER", "http://auth.remitops.localhost/realms/remitops", "https://"),
        ("REMITOPS_OIDC__ISSUER", f"{ISSUER}/", "trailing slash"),
        ("REMITOPS_OIDC__REDIRECT_URI", "http://remitops.localhost/auth/callback", "https://"),
        ("REMITOPS_OIDC__INTERNAL_URL", "keycloak:8080/realms/remitops", "http:// or https://"),
        ("REMITOPS_OIDC__INTERNAL_URL", "http://keycloak:8080/realms/remitops/", "trailing slash"),
    ],
    ids=["http-issuer", "issuer-slash", "http-redirect", "internal-scheme", "internal-slash"],
)
def test_oidc_urls_are_validated(
    oidc_env: pytest.MonkeyPatch, variable: str, value: str, message: str
) -> None:
    oidc_env.setenv(variable, value)
    with pytest.raises(ValidationError, match=message):
        load()


@pytest.mark.parametrize("timeout", ["0", "0.1", "31"])
def test_oidc_timeout_is_bounded(oidc_env: pytest.MonkeyPatch, timeout: str) -> None:
    oidc_env.setenv("REMITOPS_OIDC__HTTP_TIMEOUT_SECONDS", timeout)
    with pytest.raises(ValidationError, match="http_timeout_seconds"):
        load()


def test_oidc_client_secret_is_not_rendered(oidc_env: pytest.MonkeyPatch) -> None:
    assert "bff-secret-local-only" not in repr(load())


def test_placeholder_client_secret_rejected_outside_local(oidc_env: pytest.MonkeyPatch) -> None:
    oidc_env.setenv("REMITOPS_ENV", "ci")
    oidc_env.setenv("REMITOPS_OIDC__CLIENT_SECRET", "change-me-local-only-bff-secret")
    with pytest.raises(ValidationError, match="placeholder"):
        load()


# --- Knowledge: how runbooks are chunked and redacted -------------------------------------------


def test_chunking_and_redaction_have_working_defaults(env: pytest.MonkeyPatch) -> None:
    settings = load()

    assert (
        settings.knowledge.chunk_target_tokens,
        settings.knowledge.chunk_overlap,
        settings.knowledge.chunk_merge_below_tokens,
        settings.knowledge.chunk_code_max_tokens,
    ) == (500, 0.15, 100, 1500)
    assert settings.redaction_path == Path("guardrails/redaction.yaml")


def test_chunk_limits_come_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_KNOWLEDGE__CHUNK_TARGET_TOKENS", "300")
    env.setenv("REMITOPS_KNOWLEDGE__CHUNK_OVERLAP", "0.1")
    env.setenv("REMITOPS_KNOWLEDGE__CHUNK_CODE_MAX_TOKENS", "900")

    knowledge = load().knowledge

    assert (
        knowledge.chunk_target_tokens,
        knowledge.chunk_overlap,
        knowledge.chunk_code_max_tokens,
    ) == (300, 0.1, 900)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("CHUNK_TARGET_TOKENS", "0"),
        ("CHUNK_OVERLAP", "-0.1"),
        ("CHUNK_OVERLAP", "0.5"),
        ("CHUNK_MERGE_BELOW_TOKENS", "-1"),
        ("CHUNK_MERGE_BELOW_TOKENS", "500"),  # not below the target
        ("CHUNK_CODE_MAX_TOKENS", "499"),  # below the target
    ],
)
def test_chunk_limits_that_cannot_work_are_refused(
    env: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    env.setenv(f"REMITOPS_KNOWLEDGE__{variable}", value)

    with pytest.raises(ValidationError):
        load()


# --- Embeddings (ADR-0008, ADR-0009) ----------------------------------------------------------


def test_openai_embeddings_are_the_default(env: pytest.MonkeyPatch) -> None:
    embeddings = load().embeddings

    assert (embeddings.provider, embeddings.model, embeddings.dimensions) == (
        "openai",
        "text-embedding-3-small",
        1536,
    )
    assert (embeddings.tei_url, embeddings.batch_size) == ("http://tei:80", 16)
    assert (embeddings.revision, embeddings.openai_api_key) == (None, None)


def test_the_openai_key_is_needed_only_to_embed(env: pytest.MonkeyPatch) -> None:
    # Processes that never embed (the API today) start without it, as without the ingest URL.
    embeddings = load().embeddings

    with pytest.raises(RuntimeError, match="REMITOPS_EMBEDDINGS__OPENAI_API_KEY is not set"):
        embeddings.require_openai_key()


def test_an_empty_openai_key_is_no_key(env: pytest.MonkeyPatch) -> None:
    # As Compose passes it when .env does not set it.
    env.setenv("REMITOPS_EMBEDDINGS__OPENAI_API_KEY", "")

    with pytest.raises(RuntimeError, match="REMITOPS_EMBEDDINGS__OPENAI_API_KEY is not set"):
        load().embeddings.require_openai_key()


def test_the_local_model_comes_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_EMBEDDINGS__PROVIDER", "tei")
    env.setenv("REMITOPS_EMBEDDINGS__MODEL", "nomic-ai/nomic-embed-text-v1.5")
    env.setenv("REMITOPS_EMBEDDINGS__DIMENSIONS", "768")

    embeddings = load().embeddings

    assert (embeddings.provider, embeddings.model, embeddings.dimensions) == (
        "tei",
        "nomic-ai/nomic-embed-text-v1.5",
        768,
    )


def test_openai_embeddings_come_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_EMBEDDINGS__PROVIDER", "openai")
    env.setenv("REMITOPS_EMBEDDINGS__MODEL", "text-embedding-3-small")
    env.setenv("REMITOPS_EMBEDDINGS__DIMENSIONS", "1536")
    env.setenv("REMITOPS_EMBEDDINGS__OPENAI_API_KEY", "sk-local-only")

    embeddings = load().embeddings

    assert embeddings.provider == "openai"
    assert "sk-local-only" not in repr(embeddings)


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        (
            {"PROVIDER": "openai", "MODEL": "text-embedding-ada-002", "OPENAI_API_KEY": "sk-x"},
            "text-embedding-3",
        ),
        (
            {
                "PROVIDER": "openai",
                "MODEL": "text-embedding-3-small",
                "DIMENSIONS": "2000",
                "OPENAI_API_KEY": "sk-x",
            },
            "1536",
        ),
        ({"DIMENSIONS": "2001"}, "2000"),
        ({"DIMENSIONS": "0"}, "dimensions"),
        ({"TEI_URL": "ftp://tei"}, "http"),
        ({"BATCH_SIZE": "0"}, "batch_size"),
        ({"BATCH_SIZE": "33"}, "batch_size"),
        ({"PROVIDER": "elsewhere"}, "provider"),
    ],
    ids=[
        "older-openai-model",
        "more-than-the-model-has",
        "over-the-hnsw-limit",
        "no-dimensions",
        "not-http",
        "empty-batch",
        "batch-over-32",
        "unknown-provider",
    ],
)
def test_embedding_settings_that_cannot_work_are_refused(
    env: pytest.MonkeyPatch, changes: dict[str, str], problem: str
) -> None:
    for name, value in changes.items():
        env.setenv(f"REMITOPS_EMBEDDINGS__{name}", value)

    with pytest.raises(ValidationError, match=problem):
        load()


def test_an_embedding_run_has_a_budget(env: pytest.MonkeyPatch) -> None:
    # Checked before any text is sent: a bug or a huge source cannot run up a bill.
    assert load().embeddings.max_texts_per_run == 5000

    env.setenv("REMITOPS_EMBEDDINGS__MAX_TEXTS_PER_RUN", "0")
    with pytest.raises(ValidationError, match="max_texts_per_run"):
        load()


# --- Retrieval (S2-8a) -------------------------------------------------------------------------


def test_retrieval_weighs_the_text_list_half_by_default(env: pytest.MonkeyPatch) -> None:
    retrieval = load().retrieval

    assert (retrieval.top_k, retrieval.k_candidates, retrieval.rrf_k) == (8, 50, 60)
    # Set from evaluation (S2-14c): against equal weights, the text list at half weight raised
    # hybrid MRR from 0.624 to 0.691 and Hit@1 from 0.483 to 0.567, lost no question asked by
    # name, and left abstention as it was (eval/reports/2027-01-02-full-text-weight-0.5.md).
    assert (retrieval.weight_vector, retrieval.weight_text) == (1.0, 0.5)
    # A question that names nothing is not searched by text (S2-14e): on the main set, hybrid
    # Hit@8 rose from 0.900 to 0.950, level with vector alone, MRR from 0.691 to 0.793, no
    # question asked by name lost, abstention unchanged; 0.25 was worse on every measure
    # (eval/reports/2027-01-02-without-names-0.md, -0.25.md).
    assert retrieval.weight_text_without_names == 0.0
    assert retrieval.statement_timeout_ms == 3000


def test_each_lists_weight_is_a_setting(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_RETRIEVAL__WEIGHT_VECTOR", "0.7")
    env.setenv("REMITOPS_RETRIEVAL__WEIGHT_TEXT", "0")
    env.setenv("REMITOPS_RETRIEVAL__WEIGHT_TEXT_WITHOUT_NAMES", "0.25")

    retrieval = load().retrieval

    assert (retrieval.weight_vector, retrieval.weight_text) == (0.7, 0.0)
    assert retrieval.weight_text_without_names == 0.25


@pytest.mark.parametrize(
    ("variables", "problem"),
    [
        ({"WEIGHT_VECTOR": "0", "WEIGHT_TEXT": "0"}, "weight"),
        ({"WEIGHT_TEXT": "-1"}, "weight_text"),
        ({"WEIGHT_TEXT_WITHOUT_NAMES": "-1"}, "weight_text_without_names"),
        # A question without a name would search no list at all.
        ({"WEIGHT_VECTOR": "0", "WEIGHT_TEXT_WITHOUT_NAMES": "0"}, "weight_text_without_names"),
        ({"TOP_K": "0"}, "top_k"),
        ({"TOP_K": "20", "K_CANDIDATES": "10"}, "k_candidates"),
        ({"RRF_K": "0"}, "rrf_k"),
        ({"STATEMENT_TIMEOUT_MS": "0"}, "statement_timeout_ms"),
    ],
    ids=[
        "no-list",
        "negative-weight",
        "negative-weight-without-names",
        "no-list-without-names",
        "no-results",
        "fewer-candidates",
        "rrf-k",
        "no-timeout",
    ],
)
def test_retrieval_settings_that_cannot_rank_are_refused(
    env: pytest.MonkeyPatch, variables: dict[str, str], problem: str
) -> None:
    for name, value in variables.items():
        env.setenv(f"REMITOPS_RETRIEVAL__{name}", value)

    with pytest.raises(ValidationError, match=problem):
        load()


# --- The evidence gate (S2-9) ------------------------------------------------------------------


def test_the_gate_is_calibrated_for_the_default_model_only(env: pytest.MonkeyPatch) -> None:
    # Its value comes from the recorded golden and off-topic questions (design §7); any other
    # model fails the gate until it is calibrated too.
    retrieval = load().retrieval

    assert set(retrieval.min_relevance) == {"text-embedding-3-small"}
    assert 0 < retrieval.min_relevance["text-embedding-3-small"] < 1
    assert retrieval.min_sources == 1


def test_the_gate_s_thresholds_come_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv(
        "REMITOPS_RETRIEVAL__MIN_RELEVANCE",
        '{"text-embedding-3-small": 0.5, "text-embedding-3-large": 0.4}',
    )
    env.setenv("REMITOPS_RETRIEVAL__MIN_SOURCES", "2")

    retrieval = load().retrieval

    assert retrieval.min_relevance == {"text-embedding-3-small": 0.5, "text-embedding-3-large": 0.4}
    assert retrieval.min_sources == 2


@pytest.mark.parametrize(
    ("variables", "problem"),
    [
        ({"MIN_RELEVANCE": '{"text-embedding-3-small": 1.01}'}, "min_relevance"),
        ({"MIN_RELEVANCE": '{"text-embedding-3-small": 0}'}, "min_relevance"),
        ({"MIN_RELEVANCE": '{"text-embedding-3-small": -0.2}'}, "min_relevance"),
        ({"MIN_SOURCES": "0"}, "min_sources"),
        ({"TOP_K": "3", "MIN_SOURCES": "4"}, "min_sources"),
    ],
    ids=["above-one", "zero", "negative", "no-source", "more-sources-than-hits"],
)
def test_a_gate_that_cannot_work_is_refused(
    env: pytest.MonkeyPatch, variables: dict[str, str], problem: str
) -> None:
    for name, value in variables.items():
        env.setenv(f"REMITOPS_RETRIEVAL__{name}", value)

    with pytest.raises(ValidationError, match=problem):
        load()
