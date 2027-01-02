"""The retrieval cache: chunk IDs and how each ranked, never text (S2-11, ADR-0006).

A key holds everything a cached ranking depends on:

    ret:v{FORMAT}:{generation}:{model id}:{ranking settings}:{who is asking}:{question}

- the corpus generation (migration 0015), read in the same transaction as the search, so any
  change to documents, access entries, chunks, the registry or vectors retires every older key;
- the active model's registry ID;
- a SHA-256 of the settings that rank (top_k, k_candidates, rrf_k, the three weights) and of
  RANKING_CODE, raised whenever the search's SQL or fuse() changes what a question ranks. The
  evidence gate's settings are left out: the gate is never cached, it weighs the hits on every
  request;
- a SHA-256 of the policy version, the subject, and the sorted roles and teams. The subject is
  there because an access entry may name one person: two people with the same roles and teams
  may read different runbooks;
- a SHA-256 of the question as searched: redacted, its spaces trimmed and collapsed. The search
  embeds and matches exactly that text, so the key describes what was searched, and a new
  redaction version makes a new key by itself.

A value holds, per hit, the chunk ID, fused score, both ranks and the similarity, and the best
similarity and both candidate counts: no chunk text, path, title or question. A value that does
not parse as this format is not a result. Entries are never deleted: an older key is simply
never built again, and Redis drops it at its TTL or sooner, as the least recently used.

The cache is never the authority. A hit's chunks are loaded again by ID as the user, under
row-level security (search.py). If Redis cannot be reached in time, the search goes on without
it: each failure is a warning naming the operation and the error type, nothing else.
"""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from remitops.core.db import Asker
from remitops.core.settings import RetrievalSettings
from remitops.knowledge.cache_metrics import Operation, count_unavailable

FORMAT = 1  # the value's layout and the key's: raised when either changes
# Raised whenever the search's SQL or fuse() ranks a question differently. 2: text matches are
# ordered in tiers (S2-14c). 3: plurals of capitals are not names, and the text list's weight is
# chosen per question (S2-14e).
RANKING_CODE = "3"
TTL_SECONDS = 600
TIMEOUT_SECONDS = 0.5  # for each GET or SET: a slow cache must not slow the search down

log = structlog.get_logger(__name__)


class CacheUnavailable(Exception):
    """Redis did not answer in time, or failed. The search goes on without the cache."""


def normalized(question: str) -> str:
    """Spaces trimmed and collapsed; nothing else changes, case included."""
    return " ".join(question.split())


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def key(
    *,
    generation: int,
    model_id: str,
    settings: RetrievalSettings,
    user: Asker,
    policy_version: str,
    question: str,
) -> str:
    """The key of a search; question is the redacted text."""
    ranking = _digest(
        {
            "code": RANKING_CODE,
            "top_k": settings.top_k,
            "k_candidates": settings.k_candidates,
            "rrf_k": settings.rrf_k,
            "weight_vector": settings.weight_vector,
            "weight_text": settings.weight_text,
            "weight_text_without_names": settings.weight_text_without_names,
        }
    )
    asker = _digest(
        {
            "policy": policy_version,
            "subject": user.subject,
            "roles": sorted(user.roles),
            "teams": sorted(user.teams),
        }
    )
    asked = hashlib.sha256(normalized(question).encode()).hexdigest()
    return f"ret:v{FORMAT}:{generation}:{model_id}:{ranking}:{asker}:{asked}"


@dataclass(frozen=True)
class CachedHit:
    chunk_id: str
    score: float
    vector_rank: int | None
    text_rank: int | None
    similarity: float | None


@dataclass(frozen=True)
class Cached:
    hits: tuple[CachedHit, ...]
    best_similarity: float | None
    vector_candidates: int
    text_candidates: int

    @classmethod
    def of(cls, result: Any) -> "Cached":
        """What is kept of a SearchResult (search.py)."""
        return cls(
            hits=tuple(
                CachedHit(
                    hit.chunk_id,
                    score=hit.score,
                    vector_rank=hit.vector_rank,
                    text_rank=hit.text_rank,
                    similarity=hit.similarity,
                )
                for hit in result.hits
            ),
            best_similarity=result.best_similarity,
            vector_candidates=result.vector_candidates,
            text_candidates=result.text_candidates,
        )

    def encode(self) -> bytes:
        return json.dumps(
            {
                "format": FORMAT,
                "hits": [
                    {
                        "chunk_id": hit.chunk_id,
                        "score": hit.score,
                        "vector_rank": hit.vector_rank,
                        "text_rank": hit.text_rank,
                        "similarity": hit.similarity,
                    }
                    for hit in self.hits
                ],
                "best_similarity": self.best_similarity,
                "vector_candidates": self.vector_candidates,
                "text_candidates": self.text_candidates,
            },
            separators=(",", ":"),
        ).encode()

    @classmethod
    def decode(cls, raw: bytes | str) -> "Cached | None":
        """The value, or None if it is not exactly this format. A client may answer either type."""
        try:
            value = _Value.model_validate(json.loads(raw))
        except (ValueError, ValidationError):  # a decoding error is a ValueError too
            return None
        return cls(
            hits=tuple(
                CachedHit(
                    hit.chunk_id,
                    score=hit.score,
                    vector_rank=hit.vector_rank,
                    text_rank=hit.text_rank,
                    similarity=hit.similarity,
                )
                for hit in value.hits
            ),
            best_similarity=value.best_similarity,
            vector_candidates=value.vector_candidates,
            text_candidates=value.text_candidates,
        )


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _Hit(_Strict):
    # Every field must be present: a missing one is a broken value, not a default.
    chunk_id: str = Field(min_length=1)
    score: float
    vector_rank: Annotated[int, Field(ge=1)] | None
    text_rank: Annotated[int, Field(ge=1)] | None
    similarity: float | None


class _Value(_Strict):
    format: Literal[1]
    hits: list[_Hit]
    best_similarity: float | None
    vector_candidates: int = Field(ge=0)
    text_candidates: int = Field(ge=0)


class RetrievalCache:
    """GET and SET on the cache's own Redis, each within TIMEOUT_SECONDS."""

    def __init__(self, redis: Redis, *, timeout_seconds: float = TIMEOUT_SECONDS) -> None:
        self.redis = redis
        self.timeout_seconds = timeout_seconds

    async def get(self, where: str) -> Cached | None:
        """The cached result, or None. Raises CacheUnavailable."""
        try:
            async with asyncio.timeout(self.timeout_seconds):
                raw = await self.redis.get(where)
        except (RedisError, OSError, TimeoutError) as error:
            raise _unavailable("get", error) from error
        return Cached.decode(raw) if raw is not None else None

    async def put(self, where: str, cached: Cached) -> None:
        """Store the result for TTL_SECONDS. Raises CacheUnavailable."""
        try:
            async with asyncio.timeout(self.timeout_seconds):
                await self.redis.set(where, cached.encode(), ex=TTL_SECONDS)
        except (RedisError, OSError, TimeoutError) as error:
            raise _unavailable("set", error) from error


def _unavailable(operation: Operation, error: Exception) -> CacheUnavailable:
    # The type only: the client's message may hold the address, never needed to act on it.
    found = type(error).__name__
    log.warning("retrieval cache unavailable", operation=operation, error=found)
    count_unavailable("retrieval", operation)
    return CacheUnavailable(f"{operation}: {found}")
