"""Silent refresh against a real Redis: when it happens, who does it, and what a failure means.

Keycloak is played by a stand-in that signs real tokens and, like the real one, accepts each
refresh token only once. A second refresh of the same session therefore shows up as a user who is
signed out, not only as a wrong count. The real Keycloak is tested in tests/platform.
"""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest
from redis.asyncio import Redis
from structlog.testing import capture_logs

from remitops.identity import refresh
from remitops.identity.crypto import TokenCipher
from remitops.identity.oidc import OidcClient
from remitops.identity.refresh import IdentityUnavailableError, SessionRefresher
from remitops.identity.session import LOCK_SECONDS, Session, SessionStore, Tokens, lock_key
from tests.unit.identity.test_oidc import CLIENT, OLD_KEY, Keycloak, signed
from tests.unit.identity.test_oidc import settings as oidc_settings

pytestmark = pytest.mark.integration


class RefreshingKeycloak(Keycloak):
    """Accepts every refresh token once. The user is a viewer now, whatever they were before."""

    def __init__(self) -> None:
        super().__init__()
        self.used: set[str] = set()
        self.subject = "user-1"
        self.token_outage = False
        self.key_outage = False
        self.delay = 0.05  # long enough for simultaneous requests to overlap
        self.refresh_started = asyncio.Event()

    async def answer(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/certs") and self.key_outage:
            return httpx2.Response(503)
        if not path.endswith("/token"):
            return self(request)
        self.requests.append(request)
        self.refresh_started.set()
        await asyncio.sleep(self.delay)
        if self.token_outage:
            return httpx2.Response(503)
        [token] = parse_qs(request.content.decode())["refresh_token"]
        if token in self.used:
            return httpx2.Response(400, json={"error": "invalid_grant"})
        self.used.add(token)
        return httpx2.Response(200, json=self.new_tokens())

    def new_tokens(self) -> dict[str, Any]:
        access: dict[str, Any] = {"realm_access": {"roles": ["viewer"]}, "teams": ["payments"]}
        return {
            "access_token": signed(
                OLD_KEY, "old", sub=self.subject, aud="account", typ="Bearer", **access
            ),
            "refresh_token": f"refresh-token-{len(self.used) + 1}",
            "id_token": signed(OLD_KEY, "old", sub=self.subject, aud=CLIENT, typ="ID"),
            "token_type": "Bearer",
            "expires_in": 300,
        }

    @property
    def refreshes(self) -> int:
        return self.count("/token")


@pytest.fixture
def keycloak() -> RefreshingKeycloak:
    return RefreshingKeycloak()


@pytest.fixture
def sessions(redis_client: Redis) -> SessionStore:
    return SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=1800,
        absolute_timeout_seconds=28800,
    )


@pytest.fixture
async def refresher(
    keycloak: RefreshingKeycloak, sessions: SessionStore
) -> AsyncIterator[SessionRefresher]:
    transport = httpx2.MockTransport(keycloak.answer)
    async with httpx2.AsyncClient(transport=transport) as http:
        yield SessionRefresher(OidcClient(oidc_settings(), http), sessions)


async def session_expiring_in(
    sessions: SessionStore, seconds: int, role: str = "responder"
) -> Session:
    """A session, a responder's by default, whose access token expires in that many seconds."""
    return await sessions.create(
        subject="user-1",
        roles=frozenset({role}),
        teams=frozenset({"storefront"}),
        tokens=Tokens(
            access_token="access-token-1",
            refresh_token="refresh-token-1",
            id_token="id-token-1",
            expires_at=int(time.time()) + seconds,
        ),
    )


# --- When a refresh happens ------------------------------------------------------------------


async def test_a_fresh_session_is_used_as_it_is(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 120)

    assert await refresher.current(session.session_id) == session
    assert keycloak.refreshes == 0


async def test_no_session_means_nobody_is_signed_in(refresher: SessionRefresher) -> None:
    assert await refresher.current(secrets.token_urlsafe(32)) is None


@pytest.mark.parametrize("seconds_left", [30, -30], ids=["about-to-expire", "expired"])
async def test_a_due_session_gets_new_tokens_a_new_id_and_the_roles_of_now(
    refresher: SessionRefresher,
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
    seconds_left: int,
) -> None:
    old = await session_expiring_in(sessions, seconds_left)

    new = await refresher.current(old.session_id)

    assert new is not None
    assert new.session_id != old.session_id
    assert new.roles == frozenset({"viewer"})  # no longer a responder
    assert new.teams == frozenset({"payments"})
    assert new.tokens.refresh_token == "refresh-token-2"
    assert keycloak.refreshes == 1
    assert await sessions.load(new.session_id) == new


# --- Simultaneous requests -------------------------------------------------------------------


@pytest.mark.parametrize("seconds_left", [30, -30], ids=["about-to-expire", "expired"])
async def test_simultaneous_requests_cause_exactly_one_refresh(
    refresher: SessionRefresher,
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
    seconds_left: int,
) -> None:
    old = await session_expiring_in(sessions, seconds_left)

    results = await asyncio.gather(*(refresher.current(old.session_id) for _ in range(10)))

    assert keycloak.refreshes == 1
    assert None not in results  # nobody was signed out
    if seconds_left < 0:  # an expired token is never used: everyone waited for the new one
        assert {result.session_id for result in results if result} != {old.session_id}
        assert len({result.session_id for result in results if result}) == 1


async def test_a_request_that_read_the_session_just_before_a_refresh_does_not_repeat_it(
    refresher: SessionRefresher,
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = await session_expiring_in(sessions, 30)
    new = await refresher.current(old.session_id)
    load, stale = sessions.load, [old]

    async def load_stale_once(session_id: str) -> Session | None:
        return stale.pop() if stale else await load(session_id)

    monkeypatch.setattr(sessions, "load", load_stale_once)

    # It sees the old tokens, finds the lock free, and must notice that the work is done.
    assert await refresher.current(old.session_id) == new
    assert keycloak.refreshes == 1


# --- Keycloak says no ------------------------------------------------------------------------


async def test_a_refused_refresh_ends_the_session(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)
    keycloak.used.add("refresh-token-1")

    assert await refresher.current(session.session_id) is None
    assert await sessions.load(session.session_id) is None


async def test_new_tokens_for_another_user_end_the_session(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)
    keycloak.subject = "user-2"

    assert await refresher.current(session.session_id) is None
    assert await sessions.load(session.session_id) is None


async def test_signing_out_during_a_refresh_wins(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)

    refreshing = asyncio.create_task(refresher.current(session.session_id))
    await asyncio.wait_for(keycloak.refresh_started.wait(), timeout=5)
    await sessions.delete(session.session_id)

    assert await refreshing is None
    assert await sessions.load(session.session_id) is None


# --- Keycloak cannot be reached --------------------------------------------------------------


async def test_during_an_outage_a_valid_token_keeps_working(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)
    keycloak.token_outage = True

    assert await refresher.current(session.session_id) == session


async def test_during_an_outage_an_expired_token_is_not_used_and_the_session_is_kept(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, -30)
    keycloak.token_outage = True

    with pytest.raises(IdentityUnavailableError):
        await refresher.current(session.session_id)

    keycloak.token_outage = False  # Keycloak is back: the user is still signed in
    assert await refresher.current(session.session_id) is not None


async def test_a_refresh_token_is_not_spent_when_the_answer_could_not_be_verified(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)
    keycloak.key_outage = True

    assert await refresher.current(session.session_id) == session
    assert keycloak.refreshes == 0


async def test_a_hanging_keycloak_is_given_up_before_the_lock_expires(
    refresher: SessionRefresher,
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Otherwise a second request could start refreshing while the first still is.
    assert refresh.REFRESH_TIMEOUT_SECONDS < LOCK_SECONDS
    monkeypatch.setattr(refresh, "REFRESH_TIMEOUT_SECONDS", 0.05)
    keycloak.delay = 5
    session = await session_expiring_in(sessions, 30)

    assert await refresher.current(session.session_id) == session
    assert await redis_client.exists(lock_key(session.session_id)) == 0  # released


# --- Logging ---------------------------------------------------------------------------------


async def test_the_reason_for_a_sign_out_is_logged_without_credentials(
    refresher: SessionRefresher, sessions: SessionStore, keycloak: RefreshingKeycloak
) -> None:
    session = await session_expiring_in(sessions, 30)
    keycloak.used.add("refresh-token-1")

    with capture_logs() as logs:
        await refresher.current(session.session_id)

    assert "invalid_grant" in str(logs)
    assert "refresh-token-1" not in str(logs)
    assert session.session_id not in str(logs)


# --- Who is told when a refresh ends a session -----------------------------------------------


@pytest.fixture
async def reporting(
    keycloak: RefreshingKeycloak, sessions: SessionStore
) -> AsyncIterator[tuple[SessionRefresher, list[tuple[str, str]]]]:
    ended: list[tuple[str, str]] = []

    async def report(subject: str, reason: str) -> None:
        ended.append((subject, reason))

    transport = httpx2.MockTransport(keycloak.answer)
    async with httpx2.AsyncClient(transport=transport) as http:
        oidc = OidcClient(oidc_settings(), http)
        yield SessionRefresher(oidc, sessions, on_ended=report), ended


async def test_a_session_ended_by_a_refresh_is_reported(
    reporting: tuple[SessionRefresher, list[tuple[str, str]]],
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
) -> None:
    refresher, ended = reporting
    session = await session_expiring_in(sessions, 30)
    keycloak.used.add("refresh-token-1")

    await refresher.current(session.session_id)

    [(subject, reason)] = ended
    assert subject == "user-1"
    assert "invalid_grant" in reason


async def test_a_session_kept_through_an_outage_is_not_reported(
    reporting: tuple[SessionRefresher, list[tuple[str, str]]],
    sessions: SessionStore,
    keycloak: RefreshingKeycloak,
) -> None:
    refresher, ended = reporting
    session = await session_expiring_in(sessions, 30)
    keycloak.token_outage = True

    assert await refresher.current(session.session_id) is not None
    assert ended == []
