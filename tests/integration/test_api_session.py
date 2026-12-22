"""Requests with a session, through the real app and a real Redis: /me, the cookie, CSRF, logout.

What a refresh does is tested in test_refresh.py, and the CSRF rule in tests/unit. Here: who gets
in, what they are told, that the browser always receives its new cookie, and that no route runs
for a request that may be forged. Every request uses a client of its own, so each test decides
exactly which cookie and headers are sent.
"""

import asyncio
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.routing import APIRoute
from redis.asyncio import Redis
from structlog.testing import capture_logs

from remitops.api import v1
from remitops.api.app import create_app
from remitops.api.audit_trail import report_ended_sessions
from remitops.api.auth import Auth
from remitops.api.session import SignedIn
from remitops.core.settings import Settings
from remitops.identity.cookie import clear_session_cookie
from remitops.identity.crypto import TokenCipher
from remitops.identity.login import LoginStateStore
from remitops.identity.oidc import OidcClient
from remitops.identity.refresh import SessionRefresher
from remitops.identity.session import Session, SessionStore, Tokens
from remitops.identity.tokens import LOGOUT_EVENT
from tests.integration.test_refresh import RefreshingKeycloak, session_expiring_in
from tests.unit.audit.recorder import Recorder
from tests.unit.identity.test_oidc import CLIENT, NEW_KEY, OLD_KEY, signed
from tests.unit.identity.test_oidc import settings as oidc_settings

pytestmark = pytest.mark.integration

COOKIE = "__Host-remitops_session"


@dataclass
class Site:
    app: FastAPI
    keycloak: RefreshingKeycloak
    sessions: SessionStore
    audit: Recorder

    async def get(
        self, path: str, session_id: str | None = None, **headers: str
    ) -> httpx2.Response:
        return await self._send("GET", path, session_id, headers)

    async def post(
        self, path: str, session_id: str | None = None, **headers: str
    ) -> httpx2.Response:
        return await self._send("POST", path, session_id, headers)

    async def _send(
        self, method: str, path: str, session_id: str | None, headers: dict[str, str]
    ) -> httpx2.Response:
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        if session_id:
            sent["cookie"] = f"{COOKIE}={session_id}"
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="https://remitops.localhost"
        ) as browser:
            return await browser.request(method, path, headers=sent)

    async def post_from_keycloak(self, form: dict[str, str]) -> httpx2.Response:
        """As Keycloak calls us: on the internal address, with no cookie."""
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://api:8000") as keycloak:
            return await keycloak.post("/auth/backchannel-logout", data=form)

    async def csrf_token(self, session_id: str) -> str:
        """The token as our own page gets it."""
        token: str = (await self.get("/api/v1/me", session_id)).json()["csrf_token"]
        return token

    async def session_expiring_in(self, seconds: int) -> str:
        return (await session_expiring_in(self.sessions, seconds)).session_id


@pytest.fixture
async def site(settings: Settings, redis_client: Redis) -> AsyncIterator[Site]:
    keycloak = RefreshingKeycloak()
    sessions = SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=1800,
        absolute_timeout_seconds=28800,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(keycloak.answer)) as http:
        oidc = OidcClient(oidc_settings(), http)
        audit = Recorder()
        auth = Auth(
            oidc=oidc,
            logins=LoginStateStore(redis_client),
            sessions=sessions,
            refresher=SessionRefresher(oidc, sessions, on_ended=report_ended_sessions(audit)),
            cookie_name=COOKIE,
        )
        app = create_app(settings, checks={}, auth=auth, audit=audit)
        yield Site(app, keycloak, sessions, audit)


def new_session_id(response: httpx2.Response) -> str | None:
    """The session ID in the cookie the response sets, if it sets one."""
    return response.cookies.get(COOKIE)


# --- Who gets in -----------------------------------------------------------------------------


def test_every_api_route_requires_a_session() -> None:
    # The requirement sits on the router, so a new route cannot forget it.
    routes = [route for route in v1.router.routes if isinstance(route, APIRoute)]

    assert routes
    for route in routes:
        required = [dependency.call for dependency in route.dependant.dependencies]
        assert v1.signed_in in required, route.path


@pytest.mark.parametrize("session_id", [None, "x" * 43, "not-a-session-id"])
async def test_without_a_live_session_the_answer_is_401(site: Site, session_id: str | None) -> None:
    response = await site.get("/api/v1/me", session_id)

    assert response.status_code == 401
    assert response.json() == {"detail": "Not signed in"}
    assert new_session_id(response) is None


async def test_me_says_who_is_signed_in_and_nothing_else(site: Site) -> None:
    session = await session_expiring_in(site.sessions, 300)

    response = await site.get("/api/v1/me", session.session_id)

    assert response.status_code == 200
    assert response.json() == {  # no OAuth token, no session ID
        "subject": "user-1",
        "roles": ["responder"],
        "teams": ["storefront"],
        "capabilities": ["chat.use", "incident.read", "runbook.read", "telemetry.read"],
        "policy_version": site.app.state.policy.policy.version,
        "csrf_token": session.csrf_token,
    }
    assert response.headers["cache-control"] == "no-store"
    assert new_session_id(response) is None  # nothing changed, so no new cookie


# --- Who may do what -------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "status"), [("admin", 200), ("responder", 403)])
async def test_the_role_in_the_session_decides(site: Site, role: str, status: int) -> None:
    session = await session_expiring_in(site.sessions, 300, role)

    response = await site.get("/api/v1/admin/policy", session.session_id)

    assert response.status_code == status


async def test_a_role_that_a_refresh_took_away_no_longer_counts(site: Site) -> None:
    # Keycloak now says viewer. The very request that finds this out is already refused.
    session = await session_expiring_in(site.sessions, 30, "admin")

    response = await site.get("/api/v1/admin/policy", session.session_id)

    assert response.status_code == 403
    assert response.json() == {"detail": "Not allowed for your role"}
    assert new_session_id(response)  # refused, but still signed in


# --- The new cookie after a refresh ----------------------------------------------------------


async def test_a_refresh_sends_the_new_cookie_with_the_answer(site: Site) -> None:
    old = await site.session_expiring_in(30)

    response = await site.get("/api/v1/me", old)

    assert response.status_code == 200
    assert response.json()["roles"] == ["viewer"]  # already the roles of now
    new = new_session_id(response)
    assert new
    assert new != old
    [header] = response.headers.get_list("set-cookie")
    attributes = {part.strip().lower() for part in header.split(";")[1:]}
    assert attributes == {"httponly", "secure", "samesite=strict", "path=/"}
    assert (await site.get("/api/v1/me", new)).status_code == 200


async def test_the_new_cookie_is_sent_even_when_the_request_is_refused(site: Site) -> None:
    @site.app.get("/test/forbidden")
    async def forbidden(user: SignedIn) -> None:
        raise HTTPException(403)

    response = await site.get("/test/forbidden", await site.session_expiring_in(30))

    assert response.status_code == 403
    assert new_session_id(response)


async def test_a_browser_that_missed_the_new_cookie_gets_it_again(site: Site) -> None:
    old = await site.session_expiring_in(30)
    first = await site.get("/api/v1/me", old)

    second = await site.get("/api/v1/me", old)

    assert second.status_code == 200
    assert new_session_id(second) == new_session_id(first)
    assert site.keycloak.refreshes == 1


async def test_simultaneous_requests_all_succeed_with_one_refresh(site: Site) -> None:
    old = await site.session_expiring_in(-30)

    responses = await asyncio.gather(*(site.get("/api/v1/me", old) for _ in range(10)))

    assert {response.status_code for response in responses} == {200}
    assert len({new_session_id(response) for response in responses}) == 1
    assert site.keycloak.refreshes == 1


async def test_a_route_that_ends_the_session_is_not_overruled(site: Site) -> None:
    # Signing out just when a refresh was due must not hand the browser a session again.
    @site.app.get("/test/sign-out")
    async def sign_out(user: SignedIn, response: Response) -> None:
        clear_session_cookie(response, COOKIE)

    response = await site.get("/test/sign-out", await site.session_expiring_in(30))

    [header] = response.headers.get_list("set-cookie")
    assert header.startswith(f'{COOKIE}="";')


# --- When the refresh fails ------------------------------------------------------------------


async def test_a_refused_refresh_is_a_401(site: Site) -> None:
    session_id = await site.session_expiring_in(30)
    site.keycloak.used.add("refresh-token-1")

    assert (await site.get("/api/v1/me", session_id)).status_code == 401


async def test_an_outage_is_a_503_and_the_user_stays_signed_in(site: Site) -> None:
    session_id = await site.session_expiring_in(-30)
    site.keycloak.token_outage = True

    response = await site.get("/api/v1/me", session_id)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    site.keycloak.token_outage = False
    assert (await site.get("/api/v1/me", session_id)).status_code == 200


# --- Requests that change something (CSRF) ---------------------------------------------------


@pytest.fixture
def changes(site: Site) -> list[str]:
    """Adds a route that changes something, and records for whom it ran."""
    ran: list[str] = []

    @site.app.post("/test/change")
    async def change(user: SignedIn) -> None:
        ran.append(user.subject)

    return ran


async def test_our_own_page_can_change_something(site: Site, changes: list[str]) -> None:
    session_id = await site.session_expiring_in(300)
    token = await site.csrf_token(session_id)

    response = await site.post(
        "/test/change", session_id, x_csrf_token=token, sec_fetch_site="same-origin"
    )

    assert response.status_code == 200
    assert changes == ["user-1"]


async def test_the_session_cookie_alone_changes_nothing(site: Site, changes: list[str]) -> None:
    # What a forged request looks like: the browser adds the cookie, the attacker has no token.
    response = await site.post("/test/change", await site.session_expiring_in(300))

    assert response.status_code == 403
    assert response.json() == {"detail": "Request refused"}
    assert changes == []


async def test_a_token_from_another_session_is_refused(site: Site, changes: list[str]) -> None:
    # The attacker has an account, and so a valid token of their own.
    attackers_token = await site.csrf_token(await site.session_expiring_in(300))

    response = await site.post(
        "/test/change", await site.session_expiring_in(300), x_csrf_token=attackers_token
    )

    assert response.status_code == 403
    assert changes == []


async def test_a_change_sent_by_a_neighbouring_subdomain_is_refused(
    site: Site, changes: list[str]
) -> None:
    session_id = await site.session_expiring_in(300)
    token = await site.csrf_token(session_id)

    response = await site.post(
        "/test/change", session_id, x_csrf_token=token, sec_fetch_site="same-site"
    )

    assert response.status_code == 403
    assert changes == []


async def test_without_a_session_a_change_is_a_401(site: Site, changes: list[str]) -> None:
    # The page then knows to send the user to sign in.
    assert (await site.post("/test/change")).status_code == 401
    assert changes == []


async def test_an_open_page_keeps_working_across_a_refresh(site: Site, changes: list[str]) -> None:
    session = await session_expiring_in(site.sessions, 30)

    response = await site.post("/test/change", session.session_id, x_csrf_token=session.csrf_token)

    assert response.status_code == 200
    new = new_session_id(response)
    assert new
    assert await site.csrf_token(new) == session.csrf_token


async def test_a_refused_change_still_delivers_the_new_cookie(
    site: Site, changes: list[str]
) -> None:
    response = await site.post("/test/change", await site.session_expiring_in(30))

    assert response.status_code == 403
    assert new_session_id(response)


async def test_another_origin_is_never_allowed_to_read_an_answer(site: Site) -> None:
    # The token is only a secret because browsers keep this answer from other origins. That ends
    # the day someone adds a permissive CORS header.
    response = await site.get(
        "/api/v1/me", await site.session_expiring_in(300), origin="https://evil.example"
    )

    assert not [name for name in response.headers if name.startswith("access-control-")]


async def test_a_refused_change_is_logged_without_the_token(site: Site, changes: list[str]) -> None:
    with capture_logs() as logs:
        await site.post("/test/change", await site.session_expiring_in(300), x_csrf_token="w" * 43)

    assert any("CSRF" in str(line.get("reason")) for line in logs)
    assert "w" * 43 not in str(logs)


# --- Signing out -----------------------------------------------------------------------------


async def test_signing_out_ends_the_session_here_and_at_keycloak(site: Site) -> None:
    session = await session_expiring_in(site.sessions, 300)

    response = await site.post("/auth/logout", session.session_id, x_csrf_token=session.csrf_token)

    assert response.status_code == 204
    assert response.headers["cache-control"] == "no-store"
    [header] = response.headers.get_list("set-cookie")
    assert header.startswith(f'{COOKIE}="";')  # the browser drops the cookie
    assert (await site.get("/api/v1/me", session.session_id)).status_code == 401
    request = site.keycloak.requests[-1]
    assert request.url.path.endswith("/logout")
    assert parse_qs(request.content.decode()) == {"refresh_token": ["refresh-token-1"]}


async def test_signing_out_works_while_keycloak_is_down(site: Site) -> None:
    # Even with an expired token, when every other request gets a 503.
    session = await session_expiring_in(site.sessions, -30)
    site.keycloak.token_outage = True
    site.keycloak.logout_reply = httpx2.Response(503)

    response = await site.post("/auth/logout", session.session_id, x_csrf_token=session.csrf_token)

    assert response.status_code == 204
    assert await site.sessions.load(session.session_id) is None


@pytest.mark.parametrize("from_neighbour", [False, True], ids=["no-token", "same-site"])
async def test_another_page_cannot_sign_the_user_out(site: Site, from_neighbour: bool) -> None:
    session = await session_expiring_in(site.sessions, 300)
    proof = {"x_csrf_token": session.csrf_token, "sec_fetch_site": "same-site"}

    response = await site.post(
        "/auth/logout", session.session_id, **(proof if from_neighbour else {})
    )

    assert response.status_code == 403
    assert "set-cookie" not in response.headers
    assert await site.sessions.load(session.session_id) is not None
    assert site.keycloak.count("/logout") == 0


@pytest.mark.parametrize("session_id", [None, "x" * 43], ids=["no-cookie", "already-over"])
async def test_signing_out_without_a_session_is_fine(site: Site, session_id: str | None) -> None:
    # The user wanted to be signed out, and is: a second click must not show an error.
    response = await site.post("/auth/logout", session_id)

    assert response.status_code == 204
    assert site.keycloak.count("/logout") == 0


async def test_signing_out_leaves_the_users_other_sessions_alone(site: Site) -> None:
    phone = await session_expiring_in(site.sessions, 300)
    laptop = await session_expiring_in(site.sessions, 300)

    response = await site.post("/auth/logout", phone.session_id, x_csrf_token=phone.csrf_token)

    assert response.status_code == 204
    assert await site.sessions.load(phone.session_id) is None
    assert await site.sessions.load(laptop.session_id) is not None


async def test_signing_out_just_after_a_refresh_ends_the_new_session(site: Site) -> None:
    old = await session_expiring_in(site.sessions, 30)
    new = new_session_id(await site.get("/api/v1/me", old.session_id))
    assert new

    # Sent before the browser had the new cookie.
    response = await site.post("/auth/logout", old.session_id, x_csrf_token=old.csrf_token)

    assert response.status_code == 204
    assert await site.sessions.load(new) is None
    # Keycloak is told with the current refresh token; the old one is used up.
    sent = parse_qs(site.keycloak.requests[-1].content.decode())
    assert sent == {"refresh_token": ["refresh-token-2"]}


async def test_a_link_cannot_sign_the_user_out(site: Site) -> None:
    session_id = await site.session_expiring_in(300)

    assert (await site.get("/auth/logout", session_id)).status_code == 405
    assert await site.sessions.load(session_id) is not None


async def test_a_keycloak_session_that_could_not_be_ended_is_logged(site: Site) -> None:
    session = await session_expiring_in(site.sessions, 300)
    site.keycloak.logout_reply = httpx2.Response(503)

    with capture_logs() as logs:
        await site.post("/auth/logout", session.session_id, x_csrf_token=session.csrf_token)

    assert any("503" in str(line.get("reason")) for line in logs)
    for secret in ("refresh-token-1", session.session_id, session.csrf_token):
        assert secret not in str(logs)


# --- Signed out by Keycloak ------------------------------------------------------------------


async def signed_in_from(site: Site, keycloak_session: str) -> Session:
    return await site.sessions.create(
        subject="user-1",
        roles=frozenset({"responder"}),
        teams=frozenset({"storefront"}),
        tokens=Tokens("access-token", "refresh-token", "id-token", int(time.time()) + 300),
        keycloak_session=keycloak_session,
    )


def logout_token(**changes: Any) -> str:
    claims = {"aud": CLIENT, "typ": "Logout", "sid": "kc-phone", "events": {LOGOUT_EVENT: {}}}
    return signed(OLD_KEY, "old", **(claims | changes))


async def test_keycloak_ends_the_session_it_names_at_once(site: Site) -> None:
    phone = await signed_in_from(site, "kc-phone")
    laptop = await signed_in_from(site, "kc-laptop")

    response = await site.post_from_keycloak({"logout_token": logout_token()})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert (await site.get("/api/v1/me", phone.session_id)).status_code == 401
    assert (await site.get("/api/v1/me", laptop.session_id)).status_code == 200


async def test_without_a_session_name_every_session_of_the_user_ends(site: Site) -> None:
    sessions = [await signed_in_from(site, name) for name in ("kc-phone", "kc-laptop")]
    token = signed(OLD_KEY, "old", aud=CLIENT, typ="Logout", events={LOGOUT_EVENT: {}})

    assert (await site.post_from_keycloak({"logout_token": token})).status_code == 200

    for session in sessions:
        assert await site.sessions.load(session.session_id) is None


@pytest.mark.parametrize(
    "form",
    [
        {},
        {"logout_token": "not-a-token"},
        {"logout_token": logout_token(typ="ID")},
        {
            "logout_token": signed(
                NEW_KEY, "old", aud=CLIENT, typ="Logout", events={LOGOUT_EVENT: {}}
            )
        },
    ],
    ids=["no-token", "garbage", "id-token", "signed-by-someone-else"],
)
async def test_nobody_else_can_end_a_session(site: Site, form: dict[str, str]) -> None:
    session = await signed_in_from(site, "kc-phone")

    response = await site.post_from_keycloak(form)

    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"
    assert await site.sessions.load(session.session_id) is not None


async def test_a_session_that_is_already_over_is_fine(site: Site) -> None:
    # Always the case when the user signs out here: Keycloak then tells us what we told it.
    response = await site.post_from_keycloak({"logout_token": logout_token()})

    assert response.status_code == 200


async def test_a_token_that_cannot_be_checked_ends_nothing(site: Site) -> None:
    session = await signed_in_from(site, "kc-phone")
    site.keycloak.key_outage = True

    response = await site.post_from_keycloak({"logout_token": logout_token()})

    assert response.status_code == 503
    assert await site.sessions.load(session.session_id) is not None


async def test_a_refused_logout_token_is_logged_without_the_token(site: Site) -> None:
    token = logout_token(typ="ID")

    with capture_logs() as logs:
        await site.post_from_keycloak({"logout_token": token})

    assert any("Logout" in str(line.get("reason")) for line in logs)
    assert token not in str(logs)


# --- The audit log ---------------------------------------------------------------------------


@pytest.mark.parametrize("keycloak_up", [True, False], ids=["keycloak-up", "keycloak-down"])
async def test_signing_out_is_recorded(site: Site, keycloak_up: bool) -> None:
    session = await session_expiring_in(site.sessions, 300)
    if not keycloak_up:
        site.keycloak.logout_reply = httpx2.Response(503)

    await site.post("/auth/logout", session.session_id, x_csrf_token=session.csrf_token)

    assert site.audit.entries == [
        ("auth.signed_out", "user-1", {"keycloak_session_ended": keycloak_up})
    ]


async def test_signing_out_works_without_an_audit_entry(site: Site) -> None:
    # Never keep someone signed in because the log is down.
    session = await session_expiring_in(site.sessions, 300)
    site.audit.down = True

    with capture_logs() as logs:
        response = await site.post(
            "/auth/logout", session.session_id, x_csrf_token=session.csrf_token
        )

    assert response.status_code == 204
    assert await site.sessions.load(session.session_id) is None
    assert any(line["log_level"] == "error" and "audit" in line["event"] for line in logs)


async def test_a_sign_out_by_keycloak_is_recorded(site: Site) -> None:
    await signed_in_from(site, "kc-phone")

    await site.post_from_keycloak({"logout_token": logout_token()})

    assert site.audit.entries == [("auth.signed_out_by_keycloak", "user-1", {"sessions_ended": 1})]


async def test_keycloak_signs_out_even_without_an_audit_entry(site: Site) -> None:
    phone = await signed_in_from(site, "kc-phone")
    site.audit.down = True

    response = await site.post_from_keycloak({"logout_token": logout_token()})

    assert response.status_code == 200
    assert await site.sessions.load(phone.session_id) is None


async def test_a_session_ended_by_a_refresh_is_recorded(site: Site) -> None:
    session_id = await site.session_expiring_in(30)
    site.keycloak.used.add("refresh-token-1")

    await site.get("/api/v1/me", session_id)

    [(event, subject, details)] = site.audit.entries
    assert (event, subject) == ("auth.refresh_failed", "user-1")
    assert "invalid_grant" in str(details["reason"])


async def test_a_session_ended_by_a_refresh_stays_ended_when_the_audit_log_is_down(
    site: Site,
) -> None:
    session_id = await site.session_expiring_in(30)
    site.keycloak.used.add("refresh-token-1")
    site.audit.down = True

    with capture_logs() as logs:
        response = await site.get("/api/v1/me", session_id)

    assert response.status_code == 401
    assert await site.sessions.load(session_id) is None
    assert any(line["log_level"] == "error" and "audit" in line["event"] for line in logs)
