"""/auth/login and /auth/callback against a real Redis: what starts, ends and refuses a login.

Keycloak is played by the stand-in from the OIDC client's tests, so a login can be made to fail at
any step; its tokens carry real signatures. The same flow against the real Keycloak, through the
HTTPS edge, is tested in tests/platform/test_login.py.
"""

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from redis.asyncio import Redis
from structlog.testing import capture_logs

from remitops.api.app import create_app
from remitops.api.auth import Auth
from remitops.core.settings import Settings
from remitops.identity.cookie import LOGIN_COOKIE
from remitops.identity.crypto import TokenCipher
from remitops.identity.login import LoginStateStore, login_key
from remitops.identity.oidc import OidcClient
from remitops.identity.refresh import SessionRefresher
from remitops.identity.session import SessionStore
from tests.unit.audit.recorder import Recorder
from tests.unit.identity.test_oidc import CLIENT, OLD_KEY, Keycloak, signed
from tests.unit.identity.test_oidc import settings as oidc_settings

pytestmark = pytest.mark.integration

ORIGIN = "https://remitops.localhost"
SESSION_COOKIE = "__Host-remitops_session"


@dataclass
class Site:
    """The API with one browser pointed at it, and the stores behind it."""

    browser: httpx2.AsyncClient
    keycloak: Keycloak
    sessions: SessionStore
    redis: Redis
    audit: Recorder

    async def start_login(self, path: str = "/auth/login") -> str:
        """Start a login; Keycloak will answer it with valid tokens. Returns the state."""
        response = await self.browser.get(path)
        params = parse_qs(urlsplit(response.headers["location"]).query)
        self.answer_with_tokens(nonce=params["nonce"][0])
        return params["state"][0]

    def answer_with_tokens(self, nonce: str) -> None:
        self.keycloak.token_reply = httpx2.Response(
            200,
            json={
                "access_token": signed(
                    OLD_KEY,
                    "old",
                    aud="account",
                    typ="Bearer",
                    realm_access={"roles": ["responder", "offline_access"]},
                    teams=["storefront"],
                ),
                "refresh_token": "refresh-token-value",
                "id_token": signed(OLD_KEY, "old", aud=CLIENT, typ="ID", nonce=nonce, sid="kc-1"),
                "token_type": "Bearer",
                "expires_in": 300,
            },
        )

    async def callback(self, state: str, code: str = "c0de-value") -> httpx2.Response:
        return await self.browser.get("/auth/callback", params={"code": code, "state": state})

    async def session_count(self) -> int:
        return len([key async for key in self.redis.scan_iter("sess:sub:*")])


@pytest.fixture
async def site(settings: Settings, redis_client: Redis) -> AsyncIterator[Site]:
    keycloak = Keycloak()
    sessions = SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=1800,
        absolute_timeout_seconds=28800,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(keycloak)) as http:
        oidc = OidcClient(oidc_settings(), http)
        auth = Auth(
            oidc=oidc,
            logins=LoginStateStore(redis_client),
            sessions=sessions,
            refresher=SessionRefresher(oidc, sessions),
            cookie_name=SESSION_COOKIE,
        )
        audit = Recorder()
        app = create_app(settings, checks={}, auth=auth, audit=audit)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url=ORIGIN
        ) as browser:
            yield Site(browser, keycloak, sessions, redis_client, audit)


def cookies_set(response: httpx2.Response) -> str:
    return "\n".join(response.headers.get_list("set-cookie"))


def assert_refused(response: httpx2.Response, status: int = 400) -> None:
    """The one error page: no session, nothing about the reason, and a way to try again."""
    assert response.status_code == status
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert 'href="/auth/login"' in response.text
    assert SESSION_COOKIE not in cookies_set(response)
    for detail in ("state", "nonce", "token", "code", "invalid", "Keycloak"):
        assert detail not in response.text


# --- /auth/login -----------------------------------------------------------------------------


async def test_login_sends_the_browser_to_keycloak_with_a_matching_cookie(site: Site) -> None:
    response = await site.browser.get("/auth/login")

    location = urlsplit(response.headers["location"])
    state = parse_qs(location.query)["state"][0]
    assert response.status_code == 303
    assert location.netloc == "auth.remitops.localhost"
    assert response.headers["cache-control"] == "no-store"
    assert cookies_set(response).startswith(f"{LOGIN_COOKIE}={state};")
    assert await site.redis.exists(login_key(state)) == 1


async def test_login_is_unavailable_when_keycloak_is(site: Site) -> None:
    site.keycloak.metadata = {}  # an answer that cannot be trusted

    response = await site.browser.get("/auth/login")

    assert_refused(response, status=503)
    assert await site.redis.dbsize() == 0  # nothing left behind


# --- /auth/callback: success -----------------------------------------------------------------


async def test_a_completed_login_creates_a_session(site: Site) -> None:
    state = await site.start_login("/auth/login?next=/incidents/42")

    response = await site.callback(state)

    assert response.status_code == 303
    assert response.headers["location"] == "/incidents/42"
    assert response.headers["cache-control"] == "no-store"
    session = await site.sessions.load(site.browser.cookies[SESSION_COOKIE])
    assert session is not None
    assert session.subject == "user-1"
    assert session.roles == frozenset({"responder"})
    assert session.teams == frozenset({"storefront"})
    assert session.keycloak_session == "kc-1"  # Keycloak's logout token will name it
    assert LOGIN_COOKIE not in site.browser.cookies  # its job is done


async def test_no_token_is_sent_to_the_browser(site: Site) -> None:
    state = await site.start_login()

    response = await site.callback(state)

    sent = f"{response.headers} {response.text}"
    tokens = site.keycloak.token_reply.json()
    for name in ("access_token", "refresh_token", "id_token"):
        assert tokens[name] not in sent


async def test_the_browser_cannot_be_sent_to_another_site(site: Site) -> None:
    state = await site.start_login("/auth/login?next=//evil.example")

    response = await site.callback(state)

    assert response.headers["location"] == "/"


async def test_signing_in_again_ends_the_previous_session(site: Site) -> None:
    await site.callback(await site.start_login())
    previous = site.browser.cookies[SESSION_COOKIE]

    await site.callback(await site.start_login())

    assert site.browser.cookies[SESSION_COOKIE] != previous
    assert await site.sessions.load(previous) is None


# --- /auth/callback: refusals ----------------------------------------------------------------


async def test_a_replayed_callback_is_refused(site: Site) -> None:
    state = await site.start_login()
    await site.callback(state)
    site.browser.cookies.clear()

    # Even with the login cookie put back, the state is gone.
    response = await site.browser.get(
        "/auth/callback",
        params={"code": "c0de-value", "state": state},
        headers={"cookie": f"{LOGIN_COOKIE}={state}"},
    )

    assert_refused(response)


async def test_a_callback_link_from_someone_else_is_refused(site: Site) -> None:
    # Login CSRF: the attacker started this login; the victim's browser has no login cookie.
    state = await site.start_login()
    site.browser.cookies.clear()

    response = await site.callback(state)

    assert_refused(response)
    assert site.keycloak.count("/token") == 0
    assert await site.redis.exists(login_key(state)) == 1  # the real login is not used up


async def test_a_foreign_callback_link_does_not_disturb_a_login_in_progress(site: Site) -> None:
    mine = await site.start_login()

    assert_refused(await site.callback("x" * 43))

    assert (await site.callback(mine)).status_code == 303


async def test_a_cancelled_login_is_refused_and_used_up(site: Site) -> None:
    state = await site.start_login()

    response = await site.browser.get(
        "/auth/callback", params={"error": "access_denied", "state": state}
    )

    assert_refused(response)
    assert await site.redis.exists(login_key(state)) == 0


@pytest.mark.parametrize("query", ["", "code=c0de-value", "state=", "state=%C3%A9"])
async def test_an_incomplete_callback_is_refused(site: Site, query: str) -> None:
    await site.start_login()

    assert_refused(await site.browser.get(f"/auth/callback?{query}"))


async def test_a_callback_without_a_code_is_refused(site: Site) -> None:
    state = await site.start_login()

    assert_refused(await site.browser.get("/auth/callback", params={"state": state}))


async def test_a_code_keycloak_refuses_creates_no_session(site: Site) -> None:
    state = await site.start_login()
    site.keycloak.token_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    assert_refused(await site.callback(state))
    assert await site.session_count() == 0


async def test_tokens_that_fail_verification_create_no_session(site: Site) -> None:
    state = await site.start_login()
    site.answer_with_tokens(nonce="another-login")

    assert_refused(await site.callback(state))
    assert await site.session_count() == 0


async def test_the_reason_is_logged_without_the_code_or_state(site: Site) -> None:
    state = await site.start_login()
    site.keycloak.token_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    with capture_logs() as logs:
        await site.callback(state)

    assert any("invalid_grant" in str(line.get("reason")) for line in logs)
    assert "c0de-value" not in str(logs)
    assert state not in str(logs)


# --- The audit log ---------------------------------------------------------------------------


async def test_a_sign_in_is_recorded_with_the_roles_it_brought(site: Site) -> None:
    await site.callback(await site.start_login())

    assert site.audit.entries == [
        ("auth.signed_in", "user-1", {"roles": ["responder"], "teams": ["storefront"]})
    ]


async def test_a_refused_sign_in_is_not_recorded(site: Site) -> None:
    # Anyone can cause one, so it would let strangers fill the log. The normal log has it.
    state = await site.start_login()
    site.keycloak.token_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    await site.callback(state)

    assert site.audit.entries == []


async def test_no_sign_in_without_an_audit_entry(site: Site) -> None:
    site.audit.down = True
    state = await site.start_login()

    with capture_logs() as logs:
        response = await site.callback(state)

    assert_refused(response, status=503)
    assert await site.session_count() == 0
    assert any(line["log_level"] == "error" and "audit" in line["event"] for line in logs)
