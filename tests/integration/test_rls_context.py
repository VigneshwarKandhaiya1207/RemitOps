"""Who is asking, against a real Postgres: present inside the transaction, gone after it.

The application keeps a pool of connections, and behind Supabase's transaction pooler the next
transaction on a connection may serve someone else. So these tests use a pool of exactly one
connection, check that it really is the same one, and look for anything left behind.

The settings are seen at work through the real row-level security rules (S2-3): the test runbook
may be read by the storefront team.
"""

from collections.abc import AsyncIterator

import psycopg
import pytest
from psycopg.rows import TupleRow
from sqlalchemy import exc, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from remitops.core.db import as_user
from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from remitops.identity.principal import Principal
from tests.integration.conftest import APP_PASSWORD, url_for
from tests.integration.test_knowledge_tables import add_runbook

pytestmark = pytest.mark.integration

TIMEOUT_MS = 15_000
READ = frozenset({"runbook.read"})
STOREFRONT = Principal(
    subject="sam-subject",
    roles=frozenset({"responder"}),
    teams=frozenset({"storefront"}),
    session_id="not-used",
)
PAYMENTS = Principal(
    subject="rhea-subject",
    roles=frozenset({"responder"}),
    teams=frozenset({"payments"}),
    session_id="not-used",
)


@pytest.fixture
async def engine(
    admin: psycopg.Connection[TupleRow], migrated: BootstrapSettings
) -> AsyncIterator[AsyncEngine]:
    add_runbook(admin)  # readable by the storefront team
    # One connection, reused by every transaction: whatever one leaves behind, the next sees.
    engine = create_async_engine(
        url_for(migrated, APP_ROLE, APP_PASSWORD), pool_size=1, max_overflow=0
    )
    yield engine
    await engine.dispose()


async def scalar(connection: AsyncConnection, query: str) -> object:
    return (await connection.execute(text(query))).scalar_one()


async def test_inside_the_transaction_postgres_knows_who_is_asking(engine: AsyncEngine) -> None:
    async with as_user(
        engine, STOREFRONT, capabilities=READ, statement_timeout_ms=TIMEOUT_MS
    ) as connection:
        settings = (
            await connection.execute(
                text(
                    "SELECT current_setting('remitops.subject'), current_setting('remitops.roles'),"
                    " current_setting('remitops.teams'), current_setting('remitops.capabilities'),"
                    " current_setting('statement_timeout')"
                )
            )
        ).one()

    assert tuple(settings) == (
        "sam-subject",
        "responder",
        "storefront",
        "runbook.read",
        "15s",
    )


async def test_each_user_reads_only_what_the_rule_allows_them(engine: AsyncEngine) -> None:
    async with as_user(
        engine, STOREFRONT, capabilities=READ, statement_timeout_ms=TIMEOUT_MS
    ) as connection:
        storefront = await scalar(connection, "SELECT count(*) FROM remitops.documents")
    async with as_user(
        engine, PAYMENTS, capabilities=READ, statement_timeout_ms=TIMEOUT_MS
    ) as connection:
        payments = await scalar(connection, "SELECT count(*) FROM remitops.documents")

    assert (storefront, payments) == (1, 0)


async def test_a_transaction_without_the_helper_reads_nothing(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        assert await scalar(connection, "SELECT count(*) FROM remitops.documents") == 0


async def test_nothing_is_left_behind_for_the_next_transaction_on_the_connection(
    engine: AsyncEngine,
) -> None:
    async with as_user(
        engine, STOREFRONT, capabilities=READ, statement_timeout_ms=500
    ) as connection:
        used = await scalar(connection, "SELECT pg_backend_pid()")
        assert await scalar(connection, "SELECT count(*) FROM remitops.documents") == 1

    async with engine.begin() as connection:
        assert await scalar(connection, "SELECT pg_backend_pid()") == used  # the same connection
        assert await scalar(connection, "SELECT count(*) FROM remitops.documents") == 0
        assert await scalar(connection, "SELECT current_setting('remitops.teams', true)") in {
            "",
            None,
        }
        assert await scalar(connection, "SHOW statement_timeout") == "0"


async def test_the_time_limit_stops_a_slow_query(engine: AsyncEngine) -> None:
    with pytest.raises(exc.OperationalError) as stopped:
        async with as_user(
            engine, STOREFRONT, capabilities=READ, statement_timeout_ms=200
        ) as connection:
            await connection.execute(text("SELECT pg_sleep(5)"))

    assert isinstance(stopped.value.orig, psycopg.errors.QueryCanceled)


async def test_a_failed_block_is_rolled_back(engine: AsyncEngine) -> None:
    # The audit log is the one table the application may write today: it shows what was kept.
    with pytest.raises(RuntimeError):
        async with as_user(
            engine, STOREFRONT, capabilities=READ, statement_timeout_ms=TIMEOUT_MS
        ) as connection:
            await connection.execute(
                text(
                    "INSERT INTO remitops.audit_log (event, subject, details)"
                    " VALUES ('auth.signed_in', 'x', '{}')"
                )
            )
            raise RuntimeError("the block failed")

    async with engine.begin() as connection:
        assert await scalar(connection, "SELECT count(*) FROM remitops.audit_log") == 0
