"""Smoke tests against the running Keycloak: the realm's security settings, live.

The unit tests (tests/unit/infra/test_realm.py) check the realm file. These check what Keycloak
does with it: who can get a token, by which flow, and what the token says.

Skipped unless REMITOPS_KEYCLOAK_URL is set (for example http://localhost:8080). The client
secrets and the demo password come from the variables Compose passes to Keycloak; export only
those from .env first:  export $(grep -E '^REMITOPS_KEYCLOAK_[A-Z_]+=' .env | xargs)
"""

import base64
import hashlib
import html
import http.cookiejar
import json
import os
import re
import secrets
import urllib.error
import urllib.request
from email.message import Message
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

pytestmark = pytest.mark.platform

REALM = "remitops"
ROLES = {"viewer", "responder", "service_owner", "change_approver", "auditor", "admin"}
BFF = "remitops-bff"
SIMULATOR = "remitops-simulator"
REDIRECT_URI = "http://localhost:8001/auth/callback"
ACCESS_TOKEN_SECONDS = 300
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"set {name} to run the Keycloak smoke tests")
    return value


@pytest.fixture(scope="module")
def keycloak_url() -> str:
    url = _env("REMITOPS_KEYCLOAK_URL").rstrip("/")
    if urlsplit(url).scheme not in {"http", "https"}:
        pytest.fail("REMITOPS_KEYCLOAK_URL must be an http(s) URL")
    return url


@pytest.fixture(scope="module")
def realm_url(keycloak_url: str) -> str:
    return f"{keycloak_url}/realms/{REALM}"


@pytest.fixture(scope="module")
def token_url(realm_url: str) -> str:
    return f"{realm_url}/protocol/openid-connect/token"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report redirects instead of following them: where Keycloak sends the browser is the test."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _BrowserCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    """Send Secure cookies to http://localhost, as browsers do: localhost is a secure context.

    Keycloak marks its login-session cookies Secure even over HTTP. Python's default policy sends
    them only over https, so without this the login form would arrive without its session.
    """

    def return_ok_secure(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        local = urlsplit(request.get_full_url()).hostname in LOCAL_HOSTS
        return local or bool(super().return_ok_secure(cookie, request))


def _opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar(policy=_BrowserCookiePolicy())
    cookies = urllib.request.HTTPCookieProcessor(jar)
    return urllib.request.build_opener(cookies, _NoRedirect())


def _send(
    url: str,
    form: dict[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> tuple[int, Message, bytes]:
    """GET, or POST a form; return status, headers and body, for errors and redirects too."""
    data = urlencode(form).encode() if form is not None else None
    request = urllib.request.Request(url, data=data)  # noqa: S310 - scheme checked by the fixture
    try:
        with (opener or _opener()).open(request, timeout=10) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def _claims(jwt: str) -> dict[str, Any]:
    """A JWT's payload. Not verified: signature checks are the BFF's job (S1-3), not this test's."""
    payload = jwt.split(".")[1]
    padded = payload + "=" * (-len(payload) % 4)
    claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded))
    return claims


def _assert_lifetime(tokens: dict[str, Any]) -> None:
    """Access tokens live exactly ACCESS_TOKEN_SECONDS; expires_in is rounded down to the second."""
    claims = _claims(tokens["access_token"])
    assert claims["exp"] - claims["iat"] == ACCESS_TOKEN_SECONDS
    assert 0 < tokens["expires_in"] <= ACCESS_TOKEN_SECONDS


def _auth_query(**overrides: str) -> str:
    params = {
        "client_id": BFF,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": "openid",
        "state": secrets.token_urlsafe(16),
        "nonce": secrets.token_urlsafe(16),
    }
    return urlencode(params | overrides)


def _log_in(realm_url: str, token_url: str, username: str) -> dict[str, Any]:
    """The browser's half of the authorization code flow with PKCE, then the BFF's exchange."""
    browser = _opener()
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    query = _auth_query(state=state, code_challenge=challenge, code_challenge_method="S256")

    status, _, page = _send(f"{realm_url}/protocol/openid-connect/auth?{query}", opener=browser)
    assert status == 200, "the login page did not load"
    form = re.search(r'<form\b[^>]*\bid="kc-form-login"[^>]*>', page.decode())
    assert form, "no login form on the page"
    action = re.search(r'\baction="([^"]+)"', form.group(0))
    assert action, "the login form has no action"

    credentials = {"username": username, "password": _env("REMITOPS_KEYCLOAK_DEMO_PASSWORD")}
    status, headers, _ = _send(html.unescape(action.group(1)), credentials, opener=browser)
    assert status == 302, f"login as {username} was not accepted"
    callback = urlsplit(headers["Location"])
    params = parse_qs(callback.query)
    assert f"{callback.scheme}://{callback.netloc}{callback.path}" == REDIRECT_URI
    assert params["state"] == [state]

    status, _, body = _send(
        token_url,
        {
            "grant_type": "authorization_code",
            "code": params["code"][0],
            "redirect_uri": REDIRECT_URI,
            "client_id": BFF,
            "client_secret": _env("REMITOPS_KEYCLOAK_BFF_SECRET"),
            "code_verifier": verifier,
        },
    )
    assert status == 200, f"code exchange failed: {body[:200]!r}"
    tokens: dict[str, Any] = json.loads(body)
    return tokens


# --- The realm -------------------------------------------------------------------------------


def test_discovery_names_the_expected_issuer(realm_url: str) -> None:
    status, _, body = _send(f"{realm_url}/.well-known/openid-configuration")

    assert status == 200
    assert json.loads(body)["issuer"] == realm_url


# --- Service accounts (AUTH-8) ---------------------------------------------------------------


def test_simulator_gets_a_short_lived_token_by_client_credentials(
    realm_url: str, token_url: str
) -> None:
    status, _, body = _send(
        token_url,
        {
            "grant_type": "client_credentials",
            "client_id": SIMULATOR,
            "client_secret": _env("REMITOPS_KEYCLOAK_SIMULATOR_SECRET"),
        },
    )

    assert status == 200
    tokens = json.loads(body)
    _assert_lifetime(tokens)
    assert "refresh_token" not in tokens
    claims = _claims(tokens["access_token"])
    assert claims["iss"] == realm_url
    assert claims["azp"] == SIMULATOR
    # A service account holds no user role: it cannot act as a person.
    assert set(claims.get("realm_access", {}).get("roles", [])).isdisjoint(ROLES)


# --- The BFF: authorization code with PKCE only (AUTH-2) -----------------------------------


def test_bff_refuses_the_password_grant(token_url: str) -> None:
    status, _, body = _send(
        token_url,
        {
            "grant_type": "password",
            "client_id": BFF,
            "client_secret": _env("REMITOPS_KEYCLOAK_BFF_SECRET"),
            "username": "vera.viewer",
            "password": _env("REMITOPS_KEYCLOAK_DEMO_PASSWORD"),
        },
    )

    assert status in {400, 401}
    assert json.loads(body)["error"] == "unauthorized_client"


def test_bff_refuses_client_credentials(token_url: str) -> None:
    status, _, body = _send(
        token_url,
        {
            "grant_type": "client_credentials",
            "client_id": BFF,
            "client_secret": _env("REMITOPS_KEYCLOAK_BFF_SECRET"),
        },
    )

    assert status in {400, 401}
    assert json.loads(body)["error"] == "unauthorized_client"


def test_authorization_without_pkce_is_refused(realm_url: str) -> None:
    status, headers, _ = _send(f"{realm_url}/protocol/openid-connect/auth?{_auth_query()}")

    assert status == 302
    params = parse_qs(urlsplit(headers["Location"]).query)
    assert params["error"] == ["invalid_request"]
    assert "code" not in params


def test_unregistered_redirect_uri_is_refused(realm_url: str) -> None:
    query = _auth_query(redirect_uri="http://localhost:9999/steal")
    status, headers, _ = _send(f"{realm_url}/protocol/openid-connect/auth?{query}")

    # An error page, never a redirect to the unregistered address.
    assert status == 400
    assert "Location" not in headers


# --- What a user's tokens say ----------------------------------------------------------------


def test_user_tokens_carry_one_role_and_the_users_teams(realm_url: str, token_url: str) -> None:
    tokens = _log_in(realm_url, token_url, "sam.responder")

    _assert_lifetime(tokens)
    access = _claims(tokens["access_token"])
    assert access["iss"] == realm_url
    assert access["azp"] == BFF
    assert set(access["realm_access"]["roles"]) & ROLES == {"responder"}
    assert access["teams"] == ["storefront"]
    assert _claims(tokens["id_token"])["teams"] == ["storefront"]


def test_refresh_tokens_are_single_use(realm_url: str, token_url: str) -> None:
    first = _log_in(realm_url, token_url, "vera.viewer")
    refresh = {
        "grant_type": "refresh_token",
        "client_id": BFF,
        "client_secret": _env("REMITOPS_KEYCLOAK_BFF_SECRET"),
    }

    status, _, body = _send(token_url, refresh | {"refresh_token": first["refresh_token"]})
    assert status == 200
    assert json.loads(body)["refresh_token"] != first["refresh_token"]

    # Reusing the old one, as a thief who copied it would, is refused.
    status, _, body = _send(token_url, refresh | {"refresh_token": first["refresh_token"]})
    assert status == 400
    assert json.loads(body)["error"] == "invalid_grant"
