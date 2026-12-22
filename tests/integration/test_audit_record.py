"""Adding an entry to the audit log, as the application does: as its own role, in its own
transaction, through the async engine."""

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.audit.log import AuditUnavailableError, DatabaseAuditTrail, record
from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from tests.integration.conftest import APP_PASSWORD, url_for

pytestmark = pytest.mark.integration


@pytest.fixture
async def engine(migrated: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(url_for(migrated, APP_ROLE, APP_PASSWORD))
    yield engine
    await engine.dispose()


async def entries(engine: AsyncEngine) -> list[Any]:
    async with engine.connect() as connection:
        query = text("SELECT id, event, subject, details FROM remitops.audit_log ORDER BY id")
        return list(await connection.execute(query))


async def test_an_entry_is_added_with_its_details(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        first = await record(
            connection, "authz.refused", "user-1", capability="admin.policy", path="/api/v1/x"
        )
        second = await record(connection, "auth.signed_out", "user-1")

    assert (first, second) == (1, 2)
    assert await entries(engine) == [
        (1, "authz.refused", "user-1", '{"capability":"admin.policy","path":"/api/v1/x"}'),
        (2, "auth.signed_out", "user-1", "{}"),
    ]


async def test_the_details_keep_their_characters_and_a_fixed_order(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await record(connection, "auth.signed_in", "user-1", b="Chennai, சென்னை", a=["x", 1])

    [(_, _, _, details)] = await entries(engine)
    assert details == '{"a":["x",1],"b":"Chennai, சென்னை"}'
    assert json.loads(details) == {"a": ["x", 1], "b": "Chennai, சென்னை"}


async def test_an_entry_without_a_known_user_is_allowed(engine: AsyncEngine) -> None:
    # For events where nobody is known yet, if there ever are any.
    async with engine.begin() as connection:
        await record(connection, "auth.refresh_failed", None)

    assert [entry.subject for entry in await entries(engine)] == [None]


async def test_an_entry_is_part_of_the_callers_transaction(engine: AsyncEngine) -> None:
    # Later, an action and its entry are written together, or neither is.
    async with engine.connect() as connection:
        await record(connection, "auth.signed_in", "user-1")
        await connection.rollback()

    assert await entries(engine) == []


@pytest.mark.parametrize(
    ("event", "details", "error"),
    [
        ("auth.signed_in_as_root", {}, ValueError),
        ("auth.signed_in", {"when": object()}, TypeError),
    ],
    ids=["unknown-event", "details-not-json"],
)
async def test_a_wrong_entry_is_refused_before_it_reaches_the_database(
    engine: AsyncEngine, event: Any, details: dict[str, Any], error: type[Exception]
) -> None:
    async with engine.begin() as connection:
        with pytest.raises(error):
            await record(connection, event, "user-1", **details)

    assert await entries(engine) == []


# --- The trail the API uses ------------------------------------------------------------------


async def test_the_trail_writes_each_entry_in_a_transaction_of_its_own(engine: AsyncEngine) -> None:
    trail = DatabaseAuditTrail(engine)

    number = await trail.record("auth.signed_out", "user-1", keycloak_session_ended=True)

    assert number == 1
    assert await entries(engine) == [
        (1, "auth.signed_out", "user-1", '{"keycloak_session_ended":true}')
    ]


async def test_an_unreachable_database_is_reported_as_unavailable() -> None:
    # Nothing listens on port 1. The caller decides what that means for its request.
    engine = create_async_engine(
        "postgresql+psycopg://remitops_app:pw@127.0.0.1:1/db",
        connect_args={"connect_timeout": 2},
    )
    try:
        with pytest.raises(AuditUnavailableError):
            await DatabaseAuditTrail(engine).record("auth.signed_in", "user-1")
    finally:
        await engine.dispose()
