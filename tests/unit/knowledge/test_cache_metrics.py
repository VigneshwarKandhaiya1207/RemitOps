"""The cache metrics (S2-13b): four counters, each label from a fixed set in code.

| Counter | Labels |
|---|---|
| remitops.retrieval_cache.lookups | result: hit, miss, unavailable |
| remitops.retrieval_cache.dropped_chunks | none |
| remitops.embedding_cache.texts | purpose: document, query; result: cached, sent |
| remitops.cache.unavailable | cache: retrieval, embedding; operation: get, set |

No label ever holds a person, a question, a path or a chunk ID.
"""

from collections.abc import AsyncIterator, Callable, Sequence

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from redis.asyncio import Redis

from remitops.knowledge.cache_metrics import (
    DROPPED,
    LOOKUPS,
    TEXTS,
    UNAVAILABLE,
    count_dropped,
    count_lookup,
    count_texts,
    count_unavailable,
)
from remitops.knowledge.embedding_cache import CachedEmbeddings
from remitops.knowledge.embeddings import Purpose, Vector
from remitops.knowledge.retrieval_cache import CacheUnavailable, RetrievalCache
from tests.metrics import Readings

ALLOWED = {
    "result": {"hit", "miss", "unavailable", "cached", "sent"},
    "purpose": {"document", "query"},
    "cache": {"retrieval", "embedding"},
    "operation": {"get", "set"},
}


@pytest.fixture
def readings(metric_reader: InMemoryMetricReader) -> Readings:
    return Readings(metric_reader)


def test_the_counters_have_these_names() -> None:
    assert (LOOKUPS, DROPPED, TEXTS, UNAVAILABLE) == (
        "remitops.retrieval_cache.lookups",
        "remitops.retrieval_cache.dropped_chunks",
        "remitops.embedding_cache.texts",
        "remitops.cache.unavailable",
    )


@pytest.mark.parametrize("result", ["hit", "miss", "unavailable"])
def test_each_lookup_counts_once_under_its_result(readings: Readings, result: str) -> None:
    count_lookup(result)  # type: ignore[arg-type]

    assert readings.moved(LOOKUPS, result=result) == 1


def test_dropped_chunks_count_by_number(readings: Readings) -> None:
    count_dropped(3)
    count_dropped(0)

    assert readings.moved(DROPPED) == 3


def test_texts_count_cached_and_sent_apart_for_each_purpose(readings: Readings) -> None:
    count_texts("query", cached=3, sent=1)
    count_texts("document", cached=0, sent=5)

    assert readings.moved(TEXTS, purpose="query", result="cached") == 3
    assert readings.moved(TEXTS, purpose="query", result="sent") == 1
    assert readings.moved(TEXTS, purpose="document", result="cached") == 0
    assert readings.moved(TEXTS, purpose="document", result="sent") == 5


@pytest.mark.parametrize(
    ("cache", "operation"),
    [("retrieval", "get"), ("retrieval", "set"), ("embedding", "get"), ("embedding", "set")],
)
def test_each_failure_counts_under_its_cache_and_operation(
    readings: Readings, cache: str, operation: str
) -> None:
    count_unavailable(cache, operation)  # type: ignore[arg-type]

    assert readings.moved(UNAVAILABLE, cache=cache, operation=operation) == 1


# --- The caches count their own failures ---------------------------------------------------------


@pytest.fixture
async def unreachable() -> AsyncIterator[Redis]:
    # A real socket: nothing listens on port 1, so the operating system refuses the connection.
    client = Redis.from_url("redis://127.0.0.1:1", socket_timeout=1, socket_connect_timeout=1)
    yield client
    await client.aclose()


async def test_the_retrieval_cache_counts_a_failed_get(
    readings: Readings, unreachable: Redis
) -> None:
    with pytest.raises(CacheUnavailable):
        await RetrievalCache(unreachable).get("ret:v1:probe")

    assert readings.moved(UNAVAILABLE, cache="retrieval", operation="get") == 1


class Local:
    model = "text-embedding-3-small"
    revision = None
    dimensions = 2
    max_input_tokens = 8192

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        return [(0.6, 0.8) for _ in texts]


async def test_the_embedding_cache_counts_its_failures_and_what_it_sent(
    readings: Readings, unreachable: Redis
) -> None:
    await CachedEmbeddings(Local(), unreachable, provider_kind="openai").embed(["a", "b"], "query")

    assert readings.moved(UNAVAILABLE, cache="embedding", operation="get") == 1
    assert readings.moved(UNAVAILABLE, cache="embedding", operation="set") == 1
    assert readings.moved(TEXTS, purpose="query", result="sent") == 2
    assert readings.moved(TEXTS, purpose="query", result="cached") == 0


# --- What a label may hold ---------------------------------------------------------------------


def test_every_label_of_every_cache_counter_comes_from_its_fixed_set(
    metric_reader: InMemoryMetricReader,
) -> None:
    count_lookup("hit")
    count_texts("document", cached=1, sent=1)
    count_unavailable("embedding", "set")

    for name, attributes, _ in Readings(metric_reader).all():
        if name not in (LOOKUPS, DROPPED, TEXTS, UNAVAILABLE):
            continue
        for label, value in attributes.items():
            assert value in ALLOWED[label], (name, label, value)


def unknown_lookup() -> None:
    count_lookup("sam-subject")  # type: ignore[arg-type]


def unknown_purpose() -> None:
    count_texts("kubectl", cached=1, sent=0)  # type: ignore[arg-type]


def unknown_operation() -> None:
    count_unavailable("retrieval", "runbooks/a.md")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "call",
    [unknown_lookup, unknown_purpose, unknown_operation],
    ids=["lookup", "texts", "unavailable"],
)
def test_a_label_value_outside_its_set_is_refused(
    readings: Readings, call: Callable[[], None]
) -> None:
    with pytest.raises(ValueError, match="not a label value"):
        call()

    for name, attributes, _ in readings.all():
        assert not {"sam-subject", "kubectl", "runbooks/a.md"} & set(attributes.values()), name
