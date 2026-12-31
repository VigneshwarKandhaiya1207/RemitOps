"""The embedding cache: a provider's vectors kept in Redis, so a text is embedded once (S2-12).

An embedding is a pure function of what serves it, the purpose and the text, so an entry is never
invalidated: it leaves Redis at its 30-day TTL, or sooner as the least recently used.

    emb:v{FORMAT}:{sha256(provider, model, revision, dimensions)}:{purpose}:{sha256(text)}

- The purpose is part of the key because a local model prefixes a question and a document
  differently (embeddings.py): the same text has two vectors.
- The model is what the provider serves, not a registry row: the vector depends on nothing else,
  and the embed job and the search both know it.
- The value is the vector as little-endian 32-bit floats, the precision pgvector stores, so a
  cached vector searches and is stored exactly as the provider's was. CachedEmbeddings returns
  every vector that way, sent or not, so a text answers the same either way. Any other length,
  or a value that is not a finite number, is a miss.

CachedEmbeddings wraps any provider, for the search's questions (searcher.QueryProviders) and the
embed job's documents (workers/tasks.py): it reads every text's key with one MGET, sends only the
texts it does not hold, once each and in one call, and stores what comes back. A text refused as
too long is not kept. If Redis cannot be reached in time, every text goes to the provider, and a
warning names only the operation and the error type. Questions are redacted before they are
embedded, and neither a text nor its vector is ever logged; each call logs counts.
"""

import asyncio
import hashlib
import json
import math
import struct
from collections.abc import Sequence

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from remitops.knowledge.cache_metrics import Operation, count_texts, count_unavailable
from remitops.knowledge.embeddings import EmbeddingProvider, Purpose, Vector

FORMAT = 1
TTL_SECONDS = 30 * 24 * 3600
TIMEOUT_SECONDS = 0.5  # for each MGET or batch of SETs

log = structlog.get_logger(__name__)


def key(
    *,
    provider_kind: str,
    model: str,
    revision: str | None,
    dimensions: int,
    purpose: Purpose,
    text: str,
) -> str:
    served = hashlib.sha256(
        json.dumps([provider_kind, model, revision, dimensions], separators=(",", ":")).encode()
    ).hexdigest()
    return f"emb:v{FORMAT}:{served}:{purpose}:{hashlib.sha256(text.encode()).hexdigest()}"


def encode(vector: Vector) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def decode(raw: bytes, dimensions: int) -> Vector | None:
    """The vector, or None unless the value is exactly `dimensions` finite 32-bit floats."""
    if len(raw) != 4 * dimensions:
        return None
    values: Vector = struct.unpack(f"<{dimensions}f", raw)
    return values if all(math.isfinite(value) for value in values) else None


class CachedEmbeddings:
    """An EmbeddingProvider that asks its provider only for the texts the cache does not hold."""

    def __init__(
        self,
        provider: EmbeddingProvider,
        redis: Redis,
        *,
        provider_kind: str,
        timeout_seconds: float = TIMEOUT_SECONDS,
    ) -> None:
        self.provider = provider
        self.redis = redis
        self.provider_kind = provider_kind
        self.timeout_seconds = timeout_seconds
        # What the provider serves, as EmbeddingProvider names it: the key is made of it.
        self.model = provider.model
        self.revision = provider.revision
        self.dimensions = provider.dimensions
        self.max_input_tokens = provider.max_input_tokens
        # Running counts of texts, for a caller that reports them (the embed job).
        self.cached = 0
        self.sent = 0

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        """One vector per text, in order, as 32-bit floats; None for a text over the limit."""
        if not texts:
            return []
        keys = [self._key(text, purpose) for text in texts]
        held = await self._read(keys)
        found: dict[str, Vector | None] = {
            text: vector for text, vector in zip(texts, held, strict=True) if vector is not None
        }
        missing = list(dict.fromkeys(text for text in texts if text not in found))  # once each
        if missing:
            answered = await self.provider.embed(missing, purpose)
            fresh = {
                text: decode(encode(vector), self.dimensions) if vector is not None else None
                for text, vector in zip(missing, answered, strict=True)
            }
            found.update(fresh)
            await self._write(
                {
                    self._key(text, purpose): vector
                    for text, vector in fresh.items()
                    if vector is not None
                }
            )
        cached = len(texts) - len([text for text in texts if text in missing])
        self.cached += cached
        self.sent += len(missing)
        count_texts(purpose, cached=cached, sent=len(missing))
        log.info("embeddings", purpose=purpose, texts=len(texts), cached=cached, sent=len(missing))
        return [found[text] for text in texts]

    def _key(self, text: str, purpose: Purpose) -> str:
        return key(
            provider_kind=self.provider_kind,
            model=self.model,
            revision=self.revision,
            dimensions=self.dimensions,
            purpose=purpose,
            text=text,
        )

    async def _read(self, keys: list[str]) -> list[Vector | None]:
        try:
            async with asyncio.timeout(self.timeout_seconds):
                raw = await self.redis.mget(keys)
        except (RedisError, OSError, TimeoutError) as error:
            _unavailable("get", error)
            return [None] * len(keys)
        return [
            decode(value.encode() if isinstance(value, str) else value, self.dimensions)
            if value is not None
            else None
            for value in raw
        ]

    async def _write(self, vectors: dict[str, Vector]) -> None:
        if not vectors:
            return
        try:
            async with asyncio.timeout(self.timeout_seconds):
                pipeline = self.redis.pipeline(transaction=False)
                for where, vector in vectors.items():
                    pipeline.set(where, encode(vector), ex=TTL_SECONDS)
                await pipeline.execute()
        except (RedisError, OSError, TimeoutError) as error:
            _unavailable("set", error)


def _unavailable(operation: Operation, error: Exception) -> None:
    # The type only: the client's message may hold the address.
    log.warning("embedding cache unavailable", operation=operation, error=type(error).__name__)
    count_unavailable("embedding", operation)
