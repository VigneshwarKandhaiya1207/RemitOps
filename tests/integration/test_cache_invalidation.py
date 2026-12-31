"""Each event that changes what a search may return retires its cached results (S2-13a).

A cached search, the real event, then the same search again: it must miss the cache and answer
from the data as it now stands, exactly as a search with no cache would. ADR-0006 and design §7.1
name four events:

- ingestion: a write to documents or chunks moves the corpus generation (S2-10);
- an access change: a write to the access entries moves it too, and the reload under row-level
  security hides the runbook even before then (S2-11);
- a model switch: it moves the generation, and the key holds the active model's registry ID;
- a policy change: the key holds the policy version.

The mechanisms exist already, so these tests are expected to pass when first run: they prove
each event end to end, and one that fails is a bug.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog.testing import capture_logs

from remitops.core.settings import RetrievalSettings
from remitops.identity.principal import Principal
from remitops.knowledge.embed import RegisteredModel, embed_source
from remitops.knowledge.embeddings import EmbeddingProvider
from remitops.knowledge.retrieval_cache import RetrievalCache
from remitops.knowledge.search import SearchResult, search
from remitops.knowledge.switch_model import switch_model
from tests.integration.test_ingest_write import REDACTOR, SOURCE, Conn, engine, registered, run
from tests.integration.test_search import (
    BOTH,
    READ,
    SAM,
    STOREFRONT,
    TARGET,
    app_engine,
    corpus,
    repository,
)
from tests.integration.test_switch_model import migrator
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "migrator", "registered"]  # fixtures, used by name

POLICY = "2026-12-01.1"
ANSWERS = "operator-runbook.md"  # the storefront runbook that answers TARGET first
LARGE = "text-embedding-3-large"
SMALL = "text-embedding-3-small"


class Searching:
    """One search, through the cache or not, with a recorded provider for whichever model is
    active, noting each model asked for and how the cache took part."""

    def __init__(self, app: AsyncEngine, redis: Redis) -> None:
        self.app = app
        self.cache = RetrievalCache(redis)
        self.models: list[str] = []
        self.parts: list[str] = []

    async def provider_for(self, active: RegisteredModel) -> EmbeddingProvider:
        self.models.append(active.model)
        return RecordedProvider(model=active.model, dimensions=active.dimensions)

    async def __call__(
        self, user: Principal = BOTH, *, policy: str = POLICY, cached: bool = True
    ) -> SearchResult:
        with capture_logs() as logs:
            result = await search(
                self.app,
                user,
                TARGET,
                capabilities=READ,
                provider_for=self.provider_for,
                provider_kind="openai",
                redactor=REDACTOR,
                settings=RetrievalSettings(),
                cache=self.cache if cached else None,
                policy_version=policy if cached else None,
            )
        self.parts += [entry["cache"] for entry in logs if entry["event"] == "search"]
        return result


@pytest.fixture
def searching(app_engine: AsyncEngine, redis_client: Redis) -> Searching:
    return Searching(app_engine, redis_client)


def files(result: SearchResult) -> set[str]:
    return {Path(hit.path).name for hit in result.hits}


async def cached_then(
    searching: Searching, event: Callable[[], Awaitable[Any]], **asking: Any
) -> tuple[SearchResult, SearchResult]:
    """The search twice, the second a hit; then the event; then the search again."""
    first = await searching(**asking)
    assert await searching(**asking) == first
    assert searching.parts == ["miss", "hit"]
    await event()
    return first, await searching(**asking)


async def uncached(searching: Searching, **asking: Any) -> SearchResult:
    return await searching(**{**asking, "cached": False})


# --- Ingestion -------------------------------------------------------------------------------


async def test_after_an_ingestion_removes_a_runbook_the_next_search_misses_and_lacks_it(
    engine: AsyncEngine, searching: Searching
) -> None:
    kept = tuple(name for name in STOREFRONT if name != ANSWERS)

    async def ingest_without_it() -> None:
        await run(engine, repository(SOURCE, kept))

    first, after = await cached_then(searching, ingest_without_it)

    assert ANSWERS in files(first)
    assert searching.parts[2:] == ["miss"]
    assert ANSWERS not in files(after)
    assert after == await uncached(searching)


# --- An access change ----------------------------------------------------------------------------


async def test_after_a_team_loses_access_the_next_search_misses_and_lacks_the_runbook(
    admin: Conn, searching: Searching
) -> None:
    async def withdraw() -> None:
        admin.execute(
            "DELETE FROM remitops.document_acl WHERE grantee_type = 'team'"
            " AND grantee = 'storefront' AND document_id IN"
            " (SELECT id FROM remitops.documents WHERE path = %s)",
            (f"runbooks/{ANSWERS}",),
        )

    first, after = await cached_then(searching, withdraw, user=SAM)

    assert ANSWERS in files(first)
    assert searching.parts[2:] == ["miss"]
    assert ANSWERS not in files(after)
    assert after == await uncached(searching, user=SAM)


# --- A model switch ------------------------------------------------------------------------------


async def test_after_a_model_switch_and_back_each_next_search_misses(
    engine: AsyncEngine, migrator: AsyncEngine, searching: Searching
) -> None:
    # The second model's table, filled as the embed job fills it before a switch.
    for source in ("storefront-runbooks", "payments-runbooks"):
        await embed_source(
            source,
            engine,
            RecordedProvider(model=LARGE, dimensions=1536),
            provider_kind="openai",
            max_texts=5000,
        )

    async def to_large() -> None:
        await switch_model(migrator, engine, LARGE, 1536)

    _, on_large = await cached_then(searching, to_large)
    assert searching.parts[2:] == ["miss"]
    assert searching.models[-1] == LARGE
    assert on_large.model == LARGE

    await switch_model(migrator, engine, SMALL, 1536)
    back = await searching()

    assert searching.parts[3:] == ["miss"]  # the entry made before the switch is never read
    assert back.model == SMALL
    assert back == await uncached(searching)


# --- A policy change -----------------------------------------------------------------------------


async def test_after_a_new_policy_the_next_search_misses(searching: Searching) -> None:
    async def nothing_else() -> None:
        return None

    first, after = await cached_then(searching, nothing_else, policy=POLICY)
    assert searching.parts[2:] == ["hit"]  # nothing changed yet: the same key

    await searching(policy="2026-12-01.2")

    assert searching.parts[3:] == ["miss"]
    assert after == first
