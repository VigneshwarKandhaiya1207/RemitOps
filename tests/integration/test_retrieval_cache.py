"""The retrieval cache against a real Postgres and a real Redis (S2-11, ADR-0006).

The cache holds chunk IDs only, under a key holding the corpus generation read in the same
transaction as the search. A hit makes no model call: its chunks are loaded again by ID as the
user, under row-level security, so a chunk the user may no longer read, or that is gone, is
simply not returned, even from an entry that names it. If Redis cannot be reached, the search
answers from Postgres as before.
"""

import re
from collections.abc import AsyncIterator
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from remitops.core.settings import RetrievalSettings
from remitops.identity.principal import Principal
from remitops.knowledge.retrieval_cache import (
    TTL_SECONDS,
    Cached,
    CachedHit,
    RetrievalCache,
    key,
)
from remitops.knowledge.search import SearchResult, search
from tests.integration.test_ingest_write import REDACTOR, Conn, engine, registered
from tests.integration.test_search import (
    BOTH,
    READ,
    SAM,
    TARGET,
    Serving,
    app_engine,
    corpus,
    person,
)
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "registered"]  # fixtures, used by name

POLICY = "2026-12-01.1"


@pytest.fixture
async def cache(redis_client: Redis) -> RetrievalCache:
    return RetrievalCache(redis_client)


class Asking:
    """Searches through one cache, counting the questions sent to the embedding model."""

    def __init__(self, app: AsyncEngine, cache: RetrievalCache) -> None:
        self.app = app
        self.cache = cache
        self.provider = RecordedProvider()

    @property
    def embedded(self) -> int:
        return len(self.provider.sent)

    async def __call__(
        self, question: str = TARGET, user: Principal = BOTH, **settings: Any
    ) -> SearchResult:
        return await search(
            self.app,
            user,
            question,
            capabilities=READ,
            provider_for=Serving(self.provider),
            provider_kind="openai",
            redactor=REDACTOR,
            settings=RetrievalSettings(**settings),
            cache=self.cache,
            policy_version=POLICY,
        )


@pytest.fixture
def ask(app_engine: AsyncEngine, cache: RetrievalCache) -> Asking:
    return Asking(app_engine, cache)


def searches(logs: list[dict[str, Any]]) -> list[str]:
    return [entry["cache"] for entry in logs if entry["event"] == "search"]


def planted_key(admin: Conn, user: Principal, question: str = TARGET) -> str:
    """The key the next search by this user would read, from the database as it stands."""
    generation = admin.execute("SELECT generation FROM remitops.corpus_state").fetchone()
    model = admin.execute("SELECT id::text FROM remitops.embedding_models WHERE is_active")
    model_id = model.fetchone()
    assert generation is not None and model_id is not None
    return key(
        generation=int(generation[0]),
        model_id=str(model_id[0]),
        settings=RetrievalSettings(),
        user=user,
        policy_version=POLICY,
        question=REDACTOR.redact(question).text,
    )


def chunk_of(admin: Conn, file: str) -> str:
    row = admin.execute(
        "SELECT c.id::text FROM remitops.chunks c JOIN remitops.documents d"
        " ON d.id = c.document_id WHERE d.path = %s ORDER BY c.ordinal LIMIT 1",
        (f"runbooks/{file}",),
    ).fetchone()
    assert row is not None
    return str(row[0])


# --- A hit -------------------------------------------------------------------------------------


async def test_the_same_question_again_is_answered_the_same_with_no_model_call(
    ask: Asking,
) -> None:
    with capture_logs() as logs:
        first = await ask()
        again = await ask()

    assert first.hits
    assert again == first
    assert ask.embedded == 1
    assert searches(logs) == ["miss", "hit"]


async def test_the_question_as_searched_is_the_key_so_spacing_does_not_matter(
    ask: Asking,
) -> None:
    first = await ask()
    again = await ask(f"  {TARGET.replace(' ', '  ')} ")

    assert again == first
    assert ask.embedded == 1


async def test_a_new_threshold_for_the_evidence_gate_still_hits(ask: Asking) -> None:
    await ask()
    await ask(min_relevance={"text-embedding-3-small": 0.6}, min_sources=2)

    assert ask.embedded == 1


# --- The cache is never the authority: every hit is read again under row-level security ---------


async def test_an_entry_naming_a_chunk_the_user_may_not_read_returns_without_it(
    admin: Conn, ask: Asking, redis_client: Redis
) -> None:
    # Sam reads the storefront's runbooks only. An entry under his own key names one of the
    # payments team's chunks first: whatever put it there, he is not shown it.
    theirs = chunk_of(admin, "no-headings.md")
    his = chunk_of(admin, "alert-runbook.md")
    planted = Cached(
        hits=(
            CachedHit(theirs, score=0.033, vector_rank=1, text_rank=1, similarity=0.7),
            CachedHit(his, score=0.032, vector_rank=2, text_rank=2, similarity=0.6),
        ),
        best_similarity=0.7,
        vector_candidates=2,
        text_candidates=2,
    )
    await redis_client.set(planted_key(admin, SAM), planted.encode(), ex=TTL_SECONDS)

    result = await ask(user=SAM)

    assert [hit.chunk_id for hit in result.hits] == [his]
    assert result.hits[0].path == "runbooks/alert-runbook.md"
    assert ask.embedded == 0  # it was a hit: what it named was checked, not searched again


async def test_an_entry_naming_a_chunk_that_is_gone_returns_without_it(
    admin: Conn, ask: Asking, redis_client: Redis
) -> None:
    gone = "00000000-0000-4000-8000-000000000000"
    his = chunk_of(admin, "alert-runbook.md")
    planted = Cached(
        hits=(
            CachedHit(gone, score=0.033, vector_rank=1, text_rank=1, similarity=0.7),
            CachedHit(his, score=0.032, vector_rank=2, text_rank=2, similarity=0.6),
        ),
        best_similarity=0.7,
        vector_candidates=2,
        text_candidates=2,
    )
    await redis_client.set(planted_key(admin, SAM), planted.encode(), ex=TTL_SECONDS)

    result = await ask(user=SAM)

    assert [hit.chunk_id for hit in result.hits] == [his]


async def test_an_entry_that_is_not_this_format_is_searched_again_and_replaced(
    admin: Conn, ask: Asking, redis_client: Redis
) -> None:
    where = planted_key(admin, SAM)
    await redis_client.set(where, b"not a cached result", ex=TTL_SECONDS)

    result = await ask(user=SAM)

    assert result.hits
    assert ask.embedded == 1
    stored = await redis_client.get(where)
    assert stored is not None and Cached.decode(stored) == Cached.of(result)


# --- What makes the next search a miss ----------------------------------------------------------


async def test_a_change_to_the_corpus_makes_the_next_search_a_miss(
    admin: Conn, ask: Asking
) -> None:
    await ask()
    admin.execute("UPDATE remitops.documents SET title = title || ' ' WHERE true")

    with capture_logs() as logs:
        await ask()

    assert ask.embedded == 2
    assert searches(logs) == ["miss"]


async def test_another_person_with_the_same_roles_and_teams_has_their_own_entry(
    ask: Asking,
) -> None:
    twin = person("sam-twin", {"storefront"})
    first = await ask(user=SAM)

    again = await ask(user=twin)

    assert ask.embedded == 2
    assert [hit.chunk_id for hit in again.hits] == [hit.chunk_id for hit in first.hits]


async def test_other_ranking_settings_make_a_miss(ask: Asking) -> None:
    await ask()
    await ask(top_k=4)

    assert ask.embedded == 2


# --- What is stored ---------------------------------------------------------------------------


async def test_one_entry_is_stored_for_ten_minutes_holding_no_text_and_no_question(
    ask: Asking, redis_client: Redis
) -> None:
    result = await ask()

    keys = await redis_client.keys("*")
    assert len(keys) == 1
    [stored] = keys
    value = await redis_client.get(stored)
    assert value is not None
    for hit in result.hits:
        assert hit.content not in value.decode()
        assert hit.path not in value.decode()
    assert TARGET not in value.decode()
    # After the generation and the model's ID, only SHA-256 hashes: no word of the question.
    prefix, version, _, _, *hashed = stored.decode().split(":")
    assert (prefix, version) == ("ret", "v1")
    assert len(hashed) == 3
    assert all(re.fullmatch(r"[0-9a-f]{64}", part) for part in hashed)
    assert TTL_SECONDS - 10 < await redis_client.ttl(stored) <= TTL_SECONDS == 600


async def test_nothing_is_read_or_stored_for_a_question_that_is_not_searched(
    app_engine: AsyncEngine, cache: RetrievalCache, redis_client: Redis
) -> None:
    for question, capabilities in (("   ", READ), (TARGET, frozenset())):
        result = await search(
            app_engine,
            BOTH,
            question,
            capabilities=capabilities,
            provider_for=Serving(RecordedProvider()),
            provider_kind="openai",
            redactor=REDACTOR,
            settings=RetrievalSettings(),
            cache=cache,
            policy_version=POLICY,
        )
        assert result.hits == ()

    assert await redis_client.keys("*") == []


# --- Without Redis ----------------------------------------------------------------------------


@pytest.fixture
async def unreachable() -> AsyncIterator[RetrievalCache]:
    # Nothing listens on port 1: the operating system refuses the connection.
    client = Redis.from_url("redis://127.0.0.1:1", socket_timeout=1, socket_connect_timeout=1)
    yield RetrievalCache(client)
    await client.aclose()


async def test_without_redis_the_search_answers_from_postgres_and_says_so(
    app_engine: AsyncEngine, ask: Asking, unreachable: RetrievalCache
) -> None:
    expected = await ask()
    without = Asking(app_engine, unreachable)

    with capture_logs() as logs:
        result = await without()

    assert result == expected
    assert searches(logs) == ["unavailable"]
    warnings = [entry for entry in logs if entry["event"] == "retrieval cache unavailable"]
    assert warnings and all(entry["log_level"] == "warning" for entry in warnings)
    assert all(set(entry) <= {"event", "log_level", "error", "operation"} for entry in warnings)
