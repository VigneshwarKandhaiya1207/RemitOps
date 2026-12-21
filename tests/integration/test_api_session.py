"""Requests with a session, through the real app and a real Redis: /api/v1/me and the cookie.

What a refresh does is tested in test_refresh.py. Here: who gets in, what they are told, and that
the browser always receives its new cookie. Every request uses a client of its own, so each test
decides exactly which cookie is sent.
"""

import asyncio
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx2
import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.routing import APIRoute
from redis.asyncio import Redis

from remitops.api import v1
from remitops.api.app import create_app
from remitops.api.auth import Auth
from remitops.api.session import SignedIn
from remitops.core.settings import Settings
from remitops.identity.cookie import clear_session_cookie
from remitops.identity.crypto import TokenCipher
from remitops.identity.login import LoginStateStore
from remitops.identity.oidc import OidcClient
from remitops.identity.refresh import SessionRefresher
from remitops.identity.session import SessionStore
from tests.integration.test_refresh import RefreshingKeycloak, session_expiring_in
from tests.unit.identity.test_oidc import settings as oidc_settings

pytestmark = pytest.mark.integration

COOKIE = "__Host-remitops_session"


@dataclass
class Site:
    app: FastAPI
    keycloak: RefreshingKeycloak
    sessions: SessionStore

    async def get(self, path: str, session_id: str | None = None) -> httpx2.Response:
        headers = {"cookie": f"{COOKIE}={session_id}"} if session_id else {}
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="https://remitops.localhost"
        ) as browser:
            return await browser.get(path, headers=headers)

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
        auth = Auth(
            oidc=oidc,
            logins=LoginStateStore(redis_client),
            sessions=sessions,
            refresher=SessionRefresher(oidc, sessions),
            cookie_name=COOKIE,
        )
        yield Site(create_app(settings, checks={}, auth=auth), keycloak, sessions)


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
    session_id = await site.session_expiring_in(300)

    response = await site.get("/api/v1/me", session_id)

    assert response.status_code == 200
    assert response.json() == {  # no token, no session ID
        "subject": "user-1",
        "roles": ["responder"],
        "teams": ["storefront"],
    }
    assert response.headers["cache-control"] == "no-store"
    assert new_session_id(response) is None  # nothing changed, so no new cookie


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
