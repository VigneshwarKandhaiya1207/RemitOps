"""Signing in, end to end: a browser, the HTTPS edge, the API, Redis and the real Keycloak.

Nothing is replaced here. Skipped unless REMITOPS_APP_URL, REMITOPS_PLATFORM_REDIS_URL,
REMITOPS_TLS_CA and REMITOPS_KEYCLOAK_DEMO_PASSWORD are set. Redis is only ever read, so these
tests can run against the stack you are using; the sessions they create expire on their own. The
tests where Keycloak signs a user out use a temporary user, and need KEYCLOAK_ADMIN_PASSWORD and
REMITOPS_KEYCLOAK_URL as well.
"""

import json
import re
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from redis import Redis

from remitops.identity.session import session_key
from tests.platform._admin import TemporaryUser, temporary_user
from tests.platform._browser import Browser, env

pytestmark = pytest.mark.platform

SESSION_COOKIE = "__Host-remitops_session"
LOGIN_COOKIE = "__Host-remitops_login"
JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]*")


@pytest.fixture
def app_url() -> str:
    return env("REMITOPS_APP_URL").rstrip("/")


@pytest.fixture
def redis() -> Iterator[Redis]:
    url = env("REMITOPS_PLATFORM_REDIS_URL")
    with Redis.from_url(url, socket_timeout=5, decode_responses=True) as client:
        yield client


def start(browser: Browser, app_url: str, path: str = "/auth/login") -> str:
    """Open the login route; return the Keycloak address it sends the browser to."""
    response = browser.get(f"{app_url}{path}")
    assert response.status_code == 303
    return response.headers["location"]


def sign_in(browser: Browser, app_url: str, username: str, path: str = "/auth/login") -> str:
    """Sign in through Keycloak's page; return the callback address, not opened yet."""
    callback = browser.sign_in(start(browser, app_url, path), username)
    assert callback.startswith(f"{app_url}/auth/callback?")
    return callback


def test_signing_in_creates_a_session_with_the_users_role_and_team(
    app_url: str, redis: Redis
) -> None:
    browser = Browser()

    landed = browser.get(sign_in(browser, app_url, "sam.responder", "/auth/login?next=/incidents"))

    assert landed.status_code == 303
    assert landed.headers["location"] == "/incidents"
    session_id = browser.cookie(SESSION_COOKIE)
    assert session_id
    # Only these fields: the record also holds the encrypted tokens, which are not text.
    roles, teams = redis.hmget(session_key(session_id), "roles", "teams")
    assert json.loads(roles) == ["responder"]
    assert json.loads(teams) == ["storefront"]
    assert browser.cookie(LOGIN_COOKIE) is None


def test_the_session_cookie_keeps_its_protections_through_the_edge(app_url: str) -> None:
    browser = Browser()

    landed = browser.get(sign_in(browser, app_url, "vera.viewer"))

    [header] = [
        value
        for value in landed.headers.get_list("set-cookie")
        if value.startswith(f"{SESSION_COOKIE}=")
    ]
    attributes = {part.strip().lower() for part in header.split(";")[1:]}
    assert attributes == {"httponly", "secure", "samesite=strict", "path=/"}


def test_no_token_ever_reaches_the_browser(app_url: str) -> None:
    browser = Browser()

    callback = sign_in(browser, app_url, "vera.viewer")
    browser.get(callback)

    # Keycloak hands the browser a one-time code and nothing it could use as a token.
    assert "code" in parse_qs(urlsplit(callback).query)
    assert not JWT.search(callback)
    app_host = urlsplit(app_url).hostname
    from_the_app = [reply for reply in browser.received if reply.url.host == app_host]
    assert len(from_the_app) == 2  # the login redirect and the callback
    for reply in from_the_app:
        assert not JWT.search(f"{reply.headers} {reply.text}")


def test_a_callback_works_only_once(app_url: str) -> None:
    browser = Browser()
    callback = sign_in(browser, app_url, "vera.viewer")
    assert browser.get(callback).status_code == 303

    assert browser.get(callback).status_code == 400


def test_a_callback_link_sent_to_someone_else_does_not_sign_them_in(app_url: str) -> None:
    # Login CSRF: the attacker signs in as themselves and sends the victim the callback link.
    link = sign_in(Browser(), app_url, "vera.viewer")
    victim = Browser()

    response = victim.get(link)

    assert response.status_code == 400
    assert victim.cookie(SESSION_COOKIE) is None


def test_signing_in_again_replaces_the_session(app_url: str, redis: Redis) -> None:
    browser = Browser()
    browser.get(sign_in(browser, app_url, "vera.viewer"))
    first = browser.cookie(SESSION_COOKIE)
    assert first

    # Single sign-on: Keycloak still knows this browser and redirects back without asking.
    again = browser.get(start(browser, app_url))
    assert again.status_code == 302
    browser.get(again.headers["location"])

    second = browser.cookie(SESSION_COOKIE)
    assert second and second != first
    assert redis.exists(session_key(first)) == 0
    assert redis.exists(session_key(second)) == 1


def test_the_api_knows_who_is_signed_in(app_url: str) -> None:
    browser = Browser()
    assert browser.get(f"{app_url}/api/v1/me").status_code == 401
    browser.get(sign_in(browser, app_url, "sam.responder"))

    response = browser.get(f"{app_url}/api/v1/me")

    assert response.status_code == 200
    user = response.json()
    assert user.keys() == {
        "subject",
        "roles",
        "teams",
        "capabilities",
        "policy_version",
        "csrf_token",
    }
    assert (user["roles"], user["teams"]) == (["responder"], ["storefront"])
    assert user["capabilities"] == ["chat.use", "incident.read", "runbook.read", "telemetry.read"]
    assert response.headers["cache-control"] == "no-store"


def test_no_other_origin_may_read_the_csrf_token(app_url: str) -> None:
    # Neither the API nor the edge may add a CORS header: browsers would then hand the token over.
    browser = Browser()
    browser.get(sign_in(browser, app_url, "vera.viewer"))

    response = browser.get(f"{app_url}/api/v1/me", origin="https://evil.example")

    assert response.status_code == 200
    assert response.json()["csrf_token"]
    assert not [name for name in response.headers if name.startswith("access-control-")]


@pytest.mark.parametrize(("username", "status"), [("adam.admin", 200), ("vera.viewer", 403)])
def test_only_an_admin_may_read_the_policy(app_url: str, username: str, status: int) -> None:
    browser = Browser()
    assert browser.get(f"{app_url}/api/v1/admin/policy").status_code == 401
    browser.get(sign_in(browser, app_url, username))

    assert browser.get(f"{app_url}/api/v1/admin/policy").status_code == status


@pytest.mark.parametrize(("username", "status"), [("aria.auditor", 200), ("vera.viewer", 403)])
def test_an_auditor_can_check_the_audit_log(app_url: str, username: str, status: int) -> None:
    browser = Browser()
    assert browser.get(f"{app_url}/api/v1/audit/verify").status_code == 401
    browser.get(sign_in(browser, app_url, username))

    response = browser.get(f"{app_url}/api/v1/audit/verify")

    assert response.status_code == status
    if status == 200:  # the sign-in just now is in the chain, so it is not empty
        assert response.json()["intact"] is True
        assert response.json()["checked"] >= 1


def test_signing_out_ends_the_session_here_and_at_keycloak(app_url: str) -> None:
    browser = Browser()
    browser.get(sign_in(browser, app_url, "vera.viewer"))
    token = browser.get(f"{app_url}/api/v1/me").json()["csrf_token"]
    assert browser.post(f"{app_url}/auth/logout", {}).status_code == 403  # no CSRF token

    response = browser.post(f"{app_url}/auth/logout", {}, x_csrf_token=token)

    assert response.status_code == 204
    assert browser.cookie(SESSION_COOKIE) is None
    assert browser.get(f"{app_url}/api/v1/me").status_code == 401
    # Keycloak asks for the password again. Were its session still alive, it would redirect
    # straight back (302), as it does in test_signing_in_again_replaces_the_session.
    login_page = browser.get(start(browser, app_url))
    assert login_page.status_code == 200
    assert "kc-form-login" in login_page.text


# --- Signed out by Keycloak ------------------------------------------------------------------


@pytest.fixture
def responder() -> Iterator[TemporaryUser]:
    with temporary_user("responder") as user:
        yield user


def test_disabling_and_signing_out_a_user_ends_their_access_at_once(
    app_url: str, responder: TemporaryUser
) -> None:
    browser = Browser()
    browser.get(sign_in(browser, app_url, responder.username))

    # Disabling alone notifies nobody: access would end at the next refresh, within 5 minutes.
    responder.disable()
    assert browser.get(f"{app_url}/api/v1/me").status_code == 200

    responder.sign_out()
    assert browser.get(f"{app_url}/api/v1/me").status_code == 401


def test_ending_one_keycloak_session_leaves_the_users_other_browser_alone(
    app_url: str, redis: Redis, responder: TemporaryUser
) -> None:
    phone, laptop = Browser(), Browser()
    for browser in (phone, laptop):
        browser.get(sign_in(browser, app_url, responder.username))
    session_id = phone.cookie(SESSION_COOKIE)
    assert session_id
    keycloak_session = redis.hget(session_key(session_id), "keycloak_session")
    assert keycloak_session

    responder.end_session(keycloak_session)

    assert phone.get(f"{app_url}/api/v1/me").status_code == 401
    assert laptop.get(f"{app_url}/api/v1/me").status_code == 200
