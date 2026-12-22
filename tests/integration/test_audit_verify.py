"""The check of the audit log against entries the database wrote, and as a command."""

import json
from collections.abc import AsyncIterator

import httpx2
import psycopg
import pytest
from psycopg.rows import TupleRow
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.api.app import create_app
from remitops.api.session import signed_in
from remitops.audit import verify
from remitops.audit.log import DatabaseAuditTrail, record
from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from remitops.core.settings import Settings
from remitops.identity.principal import Principal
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


# --- Through the API -------------------------------------------------------------------------


async def ask_api(settings: Settings, engine: AsyncEngine) -> httpx2.Response:
    """GET /api/v1/audit/verify as an auditor. Who may ask: test_route_declarations.py."""
    app = create_app(settings, checks={}, audit=DatabaseAuditTrail(engine))
    auditor = Principal("auditor-1", frozenset({"auditor"}), frozenset(), session_id="s")
    app.dependency_overrides[signed_in] = lambda: auditor
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/api/v1/audit/verify")


async def test_an_auditor_gets_the_verdict(settings: Settings, engine: AsyncEngine) -> None:
    response = await ask_api(settings, engine)

    assert response.status_code == 200
    assert response.json() == {
        "intact": True,
        "checked": 3,
        "last_hash": (await check(engine)).last_hash,
        "broken_at": None,
        "problem": None,
    }


async def test_a_broken_log_is_a_verdict_not_an_error(
    admin: Conn, settings: Settings, engine: AsyncEngine
) -> None:
    # The check worked: the answer is 200, and the body says the log is broken.
    tamper(admin, "DELETE FROM remitops.audit_log WHERE id = 2")

    response = await ask_api(settings, engine)

    assert response.status_code == 200
    assert (response.json()["intact"], response.json()["broken_at"]) == (False, 2)


async def test_an_unreachable_database_is_a_503(settings: Settings) -> None:
    unreachable = create_async_engine(
        "postgresql+psycopg://remitops_app:pw@127.0.0.1:1/db",
        connect_args={"connect_timeout": 2},
    )
    try:
        response = await ask_api(settings, unreachable)
    finally:
        await unreachable.dispose()

    assert response.status_code == 503
    assert response.json() == {"detail": "Audit log unavailable"}
