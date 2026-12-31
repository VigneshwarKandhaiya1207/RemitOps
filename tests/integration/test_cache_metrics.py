"""The cache metrics a real search and a real cache make (S2-13b), read through the real SDK.

A search counts one lookup under its result; a hit counts the chunks its reload did not return;
the embedding cache counts its texts, cached or sent, by purpose. After all of it, no label of
any counter holds the person, the question, a path or a chunk ID.
"""

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from redis.asyncio import Redis

from remitops.knowledge.cache_metrics import DROPPED, LOOKUPS, TEXTS
from remitops.knowledge.embedding_cache import CachedEmbeddings
from remitops.knowledge.retrieval_cache import TTL_SECONDS, Cached, CachedHit
from tests.integration.test_embedding_cache import Counting
from tests.integration.test_ingest_write import Conn, engine, registered
from tests.integration.test_retrieval_cache import (
    Asking,
    ask,
    cache,
    chunk_of,
    planted_key,
)
from tests.integration.test_search import BOTH, SAM, TARGET, app_engine, corpus
from tests.metrics import Readings

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "ask", "cache", "corpus", "engine", "registered"]  # fixtures, by name


@pytest.fixture
def readings(metric_reader: InMemoryMetricReader) -> Readings:
    return Readings(metric_reader)


async def test_a_search_counts_a_miss_and_its_repeat_a_hit(ask: Asking, readings: Readings) -> None:
    await ask()
    await ask()

    assert readings.moved(LOOKUPS, result="miss") == 1
    assert readings.moved(LOOKUPS, result="hit") == 1
    assert readings.moved(DROPPED) == 0


async def test_a_hit_counts_the_chunks_its_reload_did_not_return(
    admin: Conn, ask: Asking, readings: Readings, redis_client: Redis
) -> None:
    # One chunk Sam may not read, one that is gone, and one of his own.
    planted = Cached(
        hits=(
            CachedHit(
                chunk_of(admin, "no-headings.md"),
                score=0.03,
                vector_rank=1,
                text_rank=1,
                similarity=0.7,
            ),
            CachedHit(
                "00000000-0000-4000-8000-000000000000",
                score=0.02,
                vector_rank=2,
                text_rank=2,
                similarity=0.6,
            ),
            CachedHit(
                chunk_of(admin, "alert-runbook.md"),
                score=0.01,
                vector_rank=3,
                text_rank=3,
                similarity=0.5,
            ),
        ),
        best_similarity=0.7,
        vector_candidates=3,
        text_candidates=3,
    )
    await redis_client.set(planted_key(admin, SAM), planted.encode(), ex=TTL_SECONDS)

    result = await ask(user=SAM)

    assert len(result.hits) == 1
    assert readings.moved(LOOKUPS, result="hit") == 1
    assert readings.moved(DROPPED) == 2


async def test_the_embedding_cache_counts_cached_and_sent_texts_by_purpose(
    readings: Readings, redis_client: Redis
) -> None:
    embeddings = CachedEmbeddings(Counting(), redis_client, provider_kind="openai")

    await embeddings.embed(["a", "b"], "document")
    await embeddings.embed(["b", "c"], "document")
    await embeddings.embed(["a"], "query")

    assert readings.moved(TEXTS, purpose="document", result="sent") == 3
    assert readings.moved(TEXTS, purpose="document", result="cached") == 1
    assert readings.moved(TEXTS, purpose="query", result="sent") == 1
    assert readings.moved(TEXTS, purpose="query", result="cached") == 0


async def test_no_label_holds_the_person_the_question_a_path_or_a_chunk(
    admin: Conn, ask: Asking, readings: Readings
) -> None:
    result = await ask(user=BOTH)
    await ask(user=SAM)

    forbidden = {BOTH.subject, SAM.subject, TARGET, *TARGET.split()}
    forbidden |= {hit.path for hit in result.hits} | {hit.chunk_id for hit in result.hits}
    forbidden |= {hit.document_id for hit in result.hits}
    for name, attributes, _ in readings.all():
        for value in attributes.values():
            assert str(value) not in forbidden, (name, value)
