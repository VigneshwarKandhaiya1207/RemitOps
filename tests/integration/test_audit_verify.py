"""The check of the audit log against entries the database wrote, and as a command."""

import json
from collections.abc import AsyncIterator

import psycopg
import pytest
from psycopg.rows import TupleRow
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.audit import verify
from remitops.audit.log import record
from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from remitops.core.settings import Settings
from tests.integration.conftest import APP_PASSWORD, url_for
from tests.integration.test_audit_log import add, login

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]


@pytest.fixture
async def engine(migrated: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(url_for(migrated, APP_ROLE, APP_PASSWORD))
    async with engine.begin() as connection:
        await record(connection, "auth.signed_in", "user-1", city="Chennai, சென்னை")
        await record(connection, "auth.refresh_failed", None)
        await record(connection, "authz.refused", "user-1", capability="admin.policy")
    yield engine
    await engine.dispose()


def tamper(admin: Conn, statement: str) -> None:
    """As a superuser who switched the triggers off: what the chain is there to reveal."""
    admin.execute("SET session_replication_role = replica")
    try:
        admin.execute(statement)
    finally:
        admin.execute("RESET session_replication_role")


async def check(engine: AsyncEngine) -> verify.Verdict:
    async with engine.connect() as connection:
        return await verify.verify(connection)


async def test_entries_the_database_wrote_are_intact(admin: Conn, engine: AsyncEngine) -> None:
    # The database and this check calculate each hash independently, and agree.
    verdict = await check(engine)

    last = admin.execute("SELECT hash FROM remitops.audit_log WHERE id = 3").fetchone()
    assert verdict == verify.Verdict(True, 3, last[0] if last else None, None, None)


@pytest.mark.parametrize(
    ("statement", "broken_at", "problem"),
    [
        ("UPDATE remitops.audit_log SET subject = 'user-2' WHERE id = 1", 1, "changed"),
        ("DELETE FROM remitops.audit_log WHERE id = 2", 2, "missing"),
    ],
    ids=["changed", "removed"],
)
async def test_tampering_is_found(
    admin: Conn, engine: AsyncEngine, statement: str, broken_at: int, problem: str
) -> None:
    tamper(admin, statement)

    verdict = await check(engine)

    assert (verdict.intact, verdict.broken_at, verdict.problem) == (False, broken_at, problem)


def test_the_command_prints_the_verdict_and_fails_if_the_log_is_broken(
    admin: Conn,
    migrated: BootstrapSettings,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = SecretStr(url_for(migrated, APP_ROLE, APP_PASSWORD))  # reading is enough
    deployed = settings.model_copy(update={"db": settings.db.model_copy(update={"app_url": url})})
    monkeypatch.setattr(verify, "get_settings", lambda: deployed)
    with login(migrated) as app:
        for _ in range(3):
            add(app)

    verify.main()
    intact = json.loads(capsys.readouterr().out)

    tamper(admin, """UPDATE remitops.audit_log SET details = '{"reason":"other"}' WHERE id = 3""")
    with pytest.raises(SystemExit) as stopped:
        verify.main()
    broken = json.loads(capsys.readouterr().out)

    assert (intact["intact"], intact["checked"]) == (True, 3)
    assert stopped.value.code == 1
    assert (broken["intact"], broken["broken_at"], broken["problem"]) == (False, 3, "changed")
