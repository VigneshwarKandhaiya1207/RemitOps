"""The embedding cache against a real Redis, the embed job and the search (S2-12).

CachedEmbeddings wraps any provider: it reads every text's key at once, sends only the texts it
does not hold, in one call, and returns every vector in order, as stored. A text refused as too
long is not kept. If Redis cannot be reached, every text goes to the provider. Each call logs
counts, never text.
"""

import struct
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from remitops.core.settings import RetrievalSettings
from remitops.knowledge.embedding_cache import TTL_SECONDS, CachedEmbeddings, key
from remitops.knowledge.embeddings import Purpose, Vector
from remitops.knowledge.retrieval_cache import RetrievalCache
from remitops.knowledge.search import SearchResult, search
from tests.integration.test_embed_write import TABLE, Provider, embed, stored
from tests.integration.test_ingest_write import REDACTOR, Conn, checkout, engine, registered, run
from tests.integration.test_search import BOTH, READ, TARGET, Serving, app_engine, corpus
from tests.unit.knowledge.fake_embedders import vector
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "registered"]  # fixtures, used by name

TOO_LONG = "TOO-LONG"


class Counting:
    """A model that answers any text, differently for each purpose, noting every call."""

    def __init__(self, **changes: Any) -> None:
        self.model: str = changes.get("model", "text-embedding-3-small")
        self.revision: str | None = changes.get("revision")
        self.dimensions: int = changes.get("dimensions", 8)
        self.max_input_tokens = 8192
        self.sent: list[tuple[Purpose, list[str]]] = []

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        self.sent.append((purpose, list(texts)))
        return [
            None if TOO_LONG in text else tuple(vector(f"{purpose}:{text}", self.dimensions))
            for text in texts
        ]


def as_stored(values: Vector) -> Vector:
    """The vector as 32-bit floats, as the cache and pgvector keep it."""
    return struct.unpack(f"<{len(values)}f", struct.pack(f"<{len(values)}f", *values))


def cached(provider: Any, redis: Redis) -> CachedEmbeddings:
    return CachedEmbeddings(provider, redis, provider_kind="openai")


# --- What is sent, and what comes back -----------------------------------------------------------


async def test_texts_embedded_once_are_not_sent_again_and_come_back_the_same(
    redis_client: Redis,
) -> None:
    model = Counting()
    embeddings = cached(model, redis_client)

    first = await embeddings.embed(["a", "b"], "document")
    again = await embeddings.embed(["a", "b"], "document")

    assert model.sent == [("document", ["a", "b"])]
    assert again == first
    assert first == [as_stored(vector(f"document:{t}", 8)) for t in ("a", "b")]


async def test_only_the_texts_not_held_are_sent_in_one_call_and_the_order_is_kept(
    redis_client: Redis,
) -> None:
    model = Counting()
    embeddings = cached(model, redis_client)
    await embeddings.embed(["a", "b"], "document")

    mixed = await embeddings.embed(["b", "c", "a", "d"], "document")

    assert model.sent[1:] == [("document", ["c", "d"])]
    assert mixed == [as_stored(vector(f"document:{t}", 8)) for t in ("b", "c", "a", "d")]


async def test_a_text_asked_twice_in_one_call_is_sent_once(redis_client: Redis) -> None:
    model = Counting()

    result = await cached(model, redis_client).embed(["a", "a"], "document")

    assert model.sent == [("document", ["a"])]
    assert result[0] == result[1]


async def test_a_question_and_a_document_of_the_same_text_are_kept_apart(
    redis_client: Redis,
) -> None:
    model = Counting()
    embeddings = cached(model, redis_client)

    [as_document] = await embeddings.embed(["a"], "document")
    [as_query] = await embeddings.embed(["a"], "query")

    assert len(model.sent) == 2
    assert as_document != as_query


async def test_another_model_does_not_read_this_ones_vectors(redis_client: Redis) -> None:
    small, large = Counting(), Counting(model="text-embedding-3-large")
    await cached(small, redis_client).embed(["a"], "document")

    await cached(large, redis_client).embed(["a"], "document")

    assert len(large.sent) == 1


async def test_a_text_refused_as_too_long_is_not_kept(redis_client: Redis) -> None:
    model = Counting()
    embeddings = cached(model, redis_client)

    for _ in range(2):
        assert await embeddings.embed([f"{TOO_LONG} a"], "document") == [None]

    assert len(model.sent) == 2
    assert await redis_client.keys("*") == []


async def test_nothing_to_embed_reads_and_sends_nothing(redis_client: Redis) -> None:
    model = Counting()

    assert await cached(model, redis_client).embed([], "document") == []
    assert model.sent == []


# --- What is stored ---------------------------------------------------------------------------


async def test_a_vector_is_kept_for_thirty_days_as_32_bit_floats_under_no_text(
    redis_client: Redis,
) -> None:
    secret_free = "restart the checkout pods one at a time"
    await cached(Counting(), redis_client).embed([secret_free], "document")

    [stored_key] = await redis_client.keys("*")
    assert secret_free.encode() not in stored_key
    value = await redis_client.get(stored_key)
    assert value is not None and len(value) == 8 * 4
    assert TTL_SECONDS == 30 * 24 * 3600
    assert TTL_SECONDS - 10 < await redis_client.ttl(stored_key) <= TTL_SECONDS


async def test_a_value_of_the_wrong_length_is_embedded_again_and_replaced(
    redis_client: Redis,
) -> None:
    model = Counting()
    where = key(
        provider_kind="openai",
        model=model.model,
        revision=None,
        dimensions=8,
        purpose="document",
        text="a",
    )
    await redis_client.set(where, b"\x00" * 12)

    [result] = await cached(model, redis_client).embed(["a"], "document")

    assert len(model.sent) == 1
    assert result == as_stored(vector("document:a", 8))
    assert len(await redis_client.get(where) or b"") == 8 * 4


async def test_each_call_logs_counts_and_never_a_text(redis_client: Redis) -> None:
    embeddings = cached(Counting(), redis_client)
    await embeddings.embed(["first text"], "query")

    with capture_logs() as logs:
        await embeddings.embed(["first text", "second text"], "query")

    [line] = [entry for entry in logs if entry["event"] == "embeddings"]
    assert {k: line[k] for k in ("purpose", "texts", "cached", "sent")} == {
        "purpose": "query",
        "texts": 2,
        "cached": 1,
        "sent": 1,
    }
    assert "first text" not in repr(logs) and "second text" not in repr(logs)
    assert (embeddings.cached, embeddings.sent) == (1, 2)  # running counts, for the embed job


# --- Without Redis ----------------------------------------------------------------------------


@pytest.fixture
async def unreachable() -> AsyncIterator[Redis]:
    # Nothing listens on port 1: the operating system refuses the connection.
    client = Redis.from_url("redis://127.0.0.1:1", socket_timeout=1, socket_connect_timeout=1)
    yield client
    await client.aclose()


async def test_without_redis_every_text_goes_to_the_model(unreachable: Redis) -> None:
    model = Counting()

    with capture_logs() as logs:
        result = await cached(model, unreachable).embed(["a", "b"], "document")

    assert model.sent == [("document", ["a", "b"])]
    assert result == [as_stored(vector(f"document:{t}", 8)) for t in ("a", "b")]
    warnings = [entry for entry in logs if entry["event"] == "embedding cache unavailable"]
    assert warnings and all(entry["log_level"] == "warning" for entry in warnings)
    assert all(set(entry) <= {"event", "log_level", "error", "operation"} for entry in warnings)


# --- The embed job and the search ---------------------------------------------------------------


async def test_the_embed_job_fills_a_table_again_from_the_cache_without_sending_a_text(
    admin: Conn, engine: AsyncEngine, redis_client: Redis
) -> None:
    await run(engine, checkout())
    first = Provider(admin)
    await embed(engine, cached(first, redis_client))
    # Each chunk's vector; the rows are written again, so their versions (xmin) are new.
    before = {chunk: values for chunk, (_, values) in stored(admin).items()}
    admin.execute(f"DELETE FROM {TABLE}")  # noqa: S608

    again = Provider(admin)
    wrapped = cached(again, redis_client)
    summary = await embed(engine, wrapped)

    assert first.sent and again.sent == []
    assert summary.embedded == len(before) == wrapped.cached
    assert {chunk: values for chunk, (_, values) in stored(admin).items()} == before


async def test_after_a_corpus_change_the_same_question_is_searched_with_no_model_call(
    admin: Conn, app_engine: AsyncEngine, redis_client: Redis
) -> None:
    model = RecordedProvider()
    provider_for = Serving(cached(model, redis_client))  # as the API's QueryProviders wraps it

    async def ask() -> SearchResult:
        return await search(
            app_engine,
            BOTH,
            TARGET,
            capabilities=READ,
            provider_for=provider_for,
            provider_kind="openai",
            redactor=REDACTOR,
            settings=RetrievalSettings(),
            cache=RetrievalCache(redis_client),
            policy_version="2026-12-01.1",
        )

    first = await ask()
    admin.execute("UPDATE remitops.documents SET title = title || ' ' WHERE true")
    with capture_logs() as logs:
        again = await ask()

    assert len(model.sent) == 1  # the retrieval cache missed; the embedding cache did not
    assert [entry["cache"] for entry in logs if entry["event"] == "search"] == ["miss"]
    assert [(h.chunk_id, h.similarity) for h in again.hits] == [
        (h.chunk_id, h.similarity) for h in first.hits
    ]
