"""The OIDC client's own logic: what it trusts from Keycloak's answers, and what it refuses.

The real exchanges with Keycloak are tested in tests/platform/test_oidc_client.py. Here httpx2's
MockTransport plays Keycloak only to produce answers a real Keycloak will not give on demand: a
timeout, a 500, a wrong issuer, a rotated key. Signatures are still real RSA signatures.
"""

import json
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr

from remitops.core.settings import OidcSettings
from remitops.identity.login import LoginState
from remitops.identity.oidc import OidcClient, OidcError, RefreshRefusedError
from remitops.identity.session import Tokens
from remitops.identity.tokens import LOGOUT_EVENT, TokenError

ISSUER = "https://auth.remitops.localhost/realms/remitops"
INTERNAL = "http://keycloak:8080/realms/remitops"
CLIENT = "remitops-bff"
SECRET = "bff-secret-local-only"  # gitleaks:allow (test value)
REDIRECT = "https://remitops.localhost/auth/callback"
NONCE = "n" * 43

OLD_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
NEW_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

Handler = Callable[[httpx2.Request], httpx2.Response]


def jwk(key: rsa.RSAPrivateKey, kid: str, **extra: str) -> dict[str, Any]:
    public: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    return public | {"kid": kid, "alg": "RS256", "use": "sig"} | extra


def discovery(**changes: str) -> dict[str, str]:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
        "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
        "jwks_uri": f"{ISSUER}/protocol/openid-connect/certs",
        "end_session_endpoint": f"{ISSUER}/protocol/openid-connect/logout",
    } | changes


def signed(key: rsa.RSAPrivateKey, kid: str, **claims: Any) -> str:
    now = int(time.time())
    base = {"iss": ISSUER, "sub": "user-1", "azp": CLIENT, "iat": now, "exp": now + 300}
    return jwt.encode(base | claims, key, algorithm="RS256", headers={"kid": kid})


def tokens_signed_by(key: rsa.RSAPrivateKey, kid: str) -> Tokens:
    return Tokens(
        access_token=signed(
            key, kid, aud="account", typ="Bearer", realm_access={"roles": ["responder"]}
        ),
        refresh_token="refresh",
        id_token=signed(key, kid, aud=CLIENT, typ="ID", nonce=NONCE),
        expires_at=int(time.time()) + 300,
    )


class Keycloak:
    """Answers like Keycloak would, and records what it was asked."""

    def __init__(self, metadata: dict[str, str] | None = None) -> None:
        self.metadata = metadata or discovery()
        self.jwks: list[dict[str, Any]] = [jwk(OLD_KEY, "old")]
        self.token_reply = httpx2.Response(
            200,
            json={
                "access_token": "a",
                "refresh_token": "r",
                "id_token": "i",
                "token_type": "Bearer",
                "expires_in": 300,
            },
        )
        self.logout_reply = httpx2.Response(204)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx2.Response(200, json=self.metadata)
        if path.endswith("/certs"):
            return httpx2.Response(200, json={"keys": self.jwks})
        if path.endswith("/token"):
            return self.token_reply
        if path.endswith("/logout"):
            return self.logout_reply
        return httpx2.Response(404)

    def count(self, suffix: str) -> int:
        return sum(request.url.path.endswith(suffix) for request in self.requests)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def settings(**changes: Any) -> OidcSettings:
    values: dict[str, Any] = {
        "issuer": ISSUER,
        "client_secret": SecretStr(SECRET),
        "redirect_uri": REDIRECT,
    }
    return OidcSettings(**(values | changes))


def client(handler: Handler, clock: Clock | None = None, **setting_changes: Any) -> OidcClient:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OidcClient(settings(**setting_changes), http, clock=clock or Clock())


def login() -> LoginState:
    return LoginState(state="s" * 43, nonce=NONCE, verifier="v" * 43, return_path="/")


# --- Discovery -------------------------------------------------------------------------------


async def test_discovery_is_fetched_once_and_cached() -> None:
    keycloak = Keycloak()
    oidc = client(keycloak)

    first = await oidc.metadata()
    second = await oidc.metadata()

    assert first == second
    assert first.token_endpoint == f"{ISSUER}/protocol/openid-connect/token"
    assert keycloak.count("/openid-configuration") == 1


async def test_discovery_goes_to_the_internal_url_when_set() -> None:
    keycloak = Keycloak(
        discovery(
            token_endpoint=f"{INTERNAL}/protocol/openid-connect/token",
            jwks_uri=f"{INTERNAL}/protocol/openid-connect/certs",
        )
    )
    oidc = client(keycloak, internal_url=INTERNAL)

    metadata = await oidc.metadata()

    assert str(keycloak.requests[0].url) == f"{INTERNAL}/.well-known/openid-configuration"
    assert metadata.token_endpoint.startswith(INTERNAL)


@pytest.mark.parametrize(
    "changes",
    [
        {"issuer": "https://evil.example/realms/remitops"},
        {"issuer": f"{ISSUER}/"},
        {"authorization_endpoint": "https://evil.example/auth"},
        {"authorization_endpoint": f"{INTERNAL}/protocol/openid-connect/auth"},
        {"token_endpoint": "https://evil.example/token"},
        {"jwks_uri": "http://evil.example/certs"},
        {"end_session_endpoint": "https://evil.example/logout"},
    ],
    ids=[
        "wrong-issuer",
        "issuer-with-slash",
        "foreign-login-page",
        "internal-login-page",
        "foreign-token-endpoint",
        "foreign-keys",
        "foreign-logout",
    ],
)
async def test_untrustworthy_discovery_is_refused(changes: dict[str, str]) -> None:
    # The browser must only be sent to the issuer; secrets and codes only to the issuer or the
    # configured internal URL.
    oidc = client(Keycloak(discovery(**changes)), internal_url=INTERNAL)

    with pytest.raises(OidcError):
        await oidc.metadata()


async def test_incomplete_discovery_is_refused() -> None:
    metadata = discovery()
    del metadata["jwks_uri"]

    with pytest.raises(OidcError):
        await client(Keycloak(metadata)).metadata()


@pytest.mark.parametrize(
    "reply",
    [
        lambda request: httpx2.Response(500),
        lambda request: httpx2.Response(200, text="<html>not json</html>"),
        lambda request: httpx2.Response(200, json=["not", "an", "object"]),
    ],
    ids=["server-error", "not-json", "not-an-object"],
)
async def test_failed_discovery_is_an_oidc_error(reply: Handler) -> None:
    with pytest.raises(OidcError):
        await client(reply).metadata()


async def test_a_timeout_is_an_oidc_error() -> None:
    def hang(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    with pytest.raises(OidcError):
        await client(hang).metadata()


async def test_errors_do_not_reveal_details() -> None:
    with pytest.raises(OidcError) as raised:
        await client(lambda request: httpx2.Response(500)).metadata()

    assert str(raised.value) == "identity provider request failed"
    assert raised.value.reason  # for the logs


# --- The authorization URL -------------------------------------------------------------------


async def test_the_authorization_url_carries_exactly_the_login_parameters() -> None:
    attempt = login()

    url = urlsplit(await client(Keycloak()).authorization_url(attempt))
    params = parse_qs(url.query)

    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/protocol/openid-connect/auth"
    assert params == {
        "response_type": ["code"],
        "client_id": [CLIENT],
        "redirect_uri": [REDIRECT],
        "scope": ["openid"],
        "state": [attempt.state],
        "nonce": [attempt.nonce],
        "code_challenge": [attempt.challenge],
        "code_challenge_method": ["S256"],
    }
    assert attempt.verifier not in url.query  # the verifier never leaves the server


# --- Keys ------------------------------------------------------------------------------------


async def test_only_rsa_signing_keys_are_used() -> None:
    keycloak = Keycloak()
    keycloak.jwks = [
        jwk(OLD_KEY, "sig"),
        jwk(OLD_KEY, "enc", use="enc", alg="RSA-OAEP"),  # Keycloak also publishes this one
        {"kid": "hmac", "kty": "oct", "k": "c2VjcmV0", "alg": "HS256"},
    ]

    keys = await client(keycloak).keys()

    assert set(keys) == {"sig"}


async def test_keys_are_cached() -> None:
    keycloak = Keycloak()
    oidc = client(keycloak)

    await oidc.keys()
    await oidc.keys()

    assert keycloak.count("/certs") == 1


async def test_forced_key_refreshes_are_rate_limited() -> None:
    # A stream of tokens with made-up key IDs must not turn into a stream of requests to Keycloak.
    keycloak, clock = Keycloak(), Clock()
    oidc = client(keycloak, clock)
    await oidc.keys()

    await oidc.keys(refresh=True)
    clock.now += 59
    await oidc.keys(refresh=True)
    assert keycloak.count("/certs") == 1

    clock.now += 2
    await oidc.keys(refresh=True)
    assert keycloak.count("/certs") == 2


# --- Verifying a login's tokens --------------------------------------------------------------


async def test_a_login_signed_with_a_rotated_key_is_verified_after_one_refresh() -> None:
    keycloak, clock = Keycloak(), Clock()
    oidc = client(keycloak, clock)
    await oidc.keys()  # cached: only the old key
    clock.now += 120
    keycloak.jwks = [jwk(NEW_KEY, "new")]  # Keycloak rotates its signing key

    user = await oidc.verify(tokens_signed_by(NEW_KEY, "new"), nonce=NONCE)

    assert user.roles == frozenset({"responder"})
    assert keycloak.count("/certs") == 2


async def test_a_token_with_an_unknown_key_is_refused_after_one_refresh() -> None:
    keycloak = Keycloak()
    oidc = client(keycloak)

    with pytest.raises(TokenError):
        await oidc.verify(tokens_signed_by(NEW_KEY, "never-published"), nonce=NONCE)
    assert keycloak.count("/certs") <= 2


# --- The code exchange -----------------------------------------------------------------------


async def test_the_code_exchange_sends_the_code_verifier_and_client_secret() -> None:
    keycloak = Keycloak()

    tokens = await client(keycloak).exchange_code("the-code", "v" * 43)

    request = keycloak.requests[-1]
    assert request.method == "POST"
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["authorization_code"],
        "code": ["the-code"],
        "redirect_uri": [REDIRECT],
        "code_verifier": ["v" * 43],
    }
    # The secret travels in the Authorization header (client_secret_basic), never in the body.
    assert request.headers["authorization"].startswith("Basic ")
    assert SECRET not in request.content.decode()
    assert (tokens.access_token, tokens.refresh_token, tokens.id_token) == ("a", "r", "i")
    assert abs(tokens.expires_at - (time.time() + 300)) <= 2


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(400, json={"error": "invalid_grant", "error_description": "Code used"}),
        httpx2.Response(401, json={"error": "unauthorized_client"}),
        httpx2.Response(500),
        httpx2.Response(200, json={"access_token": "a", "token_type": "Bearer"}),
        httpx2.Response(
            200,
            json={
                "access_token": "a",
                "refresh_token": "r",
                "id_token": "i",
                "token_type": "mac",
                "expires_in": 300,
            },
        ),
        httpx2.Response(
            200,
            json={
                "access_token": "a",
                "refresh_token": "r",
                "id_token": "i",
                "token_type": "Bearer",
                "expires_in": "soon",
            },
        ),
    ],
    ids=[
        "invalid-grant",
        "unauthorized",
        "server-error",
        "missing-tokens",
        "wrong-token-type",
        "bad-expiry",
    ],
)
async def test_a_failed_exchange_is_an_oidc_error(reply: httpx2.Response) -> None:
    keycloak = Keycloak()
    keycloak.token_reply = reply

    with pytest.raises(OidcError):
        await client(keycloak).exchange_code("the-code", "v" * 43)


async def test_keycloak_error_codes_are_kept_for_the_logs() -> None:
    keycloak = Keycloak()
    keycloak.token_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    with pytest.raises(OidcError) as raised:
        await client(keycloak).exchange_code("the-code", "v" * 43)

    assert "invalid_grant" in raised.value.reason


# --- Refreshing ------------------------------------------------------------------------------


def refreshed_tokens(key: rsa.RSAPrivateKey = OLD_KEY, kid: str = "old", **changes: Any) -> Tokens:
    """What Keycloak answers to a refresh: an ID token without a nonce, and the roles of now."""
    subject = changes.get("subject", "user-1")
    return Tokens(
        access_token=signed(
            key,
            kid,
            sub=changes.get("access_subject", subject),
            aud="account",
            typ="Bearer",
            realm_access={"roles": ["viewer"]},
            teams=["payments"],
        ),
        refresh_token="next-refresh",
        id_token=signed(key, kid, sub=subject, aud=CLIENT, typ="ID"),
        expires_at=int(time.time()) + 300,
    )


async def test_a_refresh_sends_the_refresh_token_and_the_client_secret() -> None:
    keycloak = Keycloak()

    tokens = await client(keycloak).refresh("the-refresh-token")

    request = keycloak.requests[-1]
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["the-refresh-token"],
    }
    assert request.headers["authorization"].startswith("Basic ")
    # Refresh tokens rotate: the answer's token replaces the one just used.
    assert (tokens.access_token, tokens.refresh_token, tokens.id_token) == ("a", "r", "i")


async def test_a_refused_refresh_token_is_reported_as_the_end_of_the_session() -> None:
    # Keycloak answers this for a disabled user, an ended session, or a token already used.
    keycloak = Keycloak()
    keycloak.token_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    with pytest.raises(RefreshRefusedError) as raised:
        await client(keycloak).refresh("the-refresh-token")

    assert "invalid_grant" in raised.value.reason
    assert "the-refresh-token" not in raised.value.reason


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(401, json={"error": "invalid_client"}),
        httpx2.Response(400, json={"error": "invalid_request"}),
        httpx2.Response(400, text="<html>a proxy's error page</html>"),
        httpx2.Response(503),
        httpx2.Response(200, json={"access_token": "a", "token_type": "Bearer"}),
    ],
    ids=["wrong-client-secret", "invalid-request", "not-json", "unavailable", "missing-tokens"],
)
async def test_other_failures_do_not_say_the_session_is_over(reply: httpx2.Response) -> None:
    # Our own misconfiguration or an outage must not sign every user out.
    keycloak = Keycloak()
    keycloak.token_reply = reply

    with pytest.raises(OidcError) as raised:
        await client(keycloak).refresh("the-refresh-token")

    assert not isinstance(raised.value, RefreshRefusedError)


async def test_a_timeout_during_a_refresh_does_not_say_the_session_is_over() -> None:
    keycloak = Keycloak()

    def hang_on_tokens(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/token"):
            raise httpx2.ReadTimeout("timed out", request=request)
        return keycloak(request)

    with pytest.raises(OidcError) as raised:
        await client(hang_on_tokens).refresh("the-refresh-token")

    assert not isinstance(raised.value, RefreshRefusedError)


async def test_refreshed_tokens_carry_the_users_current_roles_and_teams() -> None:
    user = await client(Keycloak()).verify_refreshed(refreshed_tokens(), subject="user-1")

    assert user.subject == "user-1"
    assert user.roles == frozenset({"viewer"})
    assert user.teams == frozenset({"payments"})


@pytest.mark.parametrize(
    "tokens",
    [
        refreshed_tokens(subject="user-2"),
        refreshed_tokens(access_subject="user-2"),
        refreshed_tokens(key=NEW_KEY),  # claims to be signed by the old key
    ],
    ids=["another-user", "another-users-access-token", "forged-signature"],
)
async def test_refreshed_tokens_that_cannot_be_trusted_are_refused(tokens: Tokens) -> None:
    with pytest.raises(TokenError):
        await client(Keycloak()).verify_refreshed(tokens, subject="user-1")


async def test_a_refresh_signed_with_a_rotated_key_is_verified() -> None:
    keycloak, clock = Keycloak(), Clock()
    oidc = client(keycloak, clock)
    await oidc.keys()  # cached: only the old key
    clock.now += 120
    keycloak.jwks = [jwk(NEW_KEY, "new")]

    user = await oidc.verify_refreshed(refreshed_tokens(NEW_KEY, "new"), subject="user-1")

    assert user.subject == "user-1"


# --- Ending the Keycloak session -------------------------------------------------------------


async def test_signing_out_sends_the_refresh_token_and_the_client_secret() -> None:
    keycloak = Keycloak()

    await client(keycloak).end_session("the-refresh-token")

    request = keycloak.requests[-1]
    assert request.method == "POST"
    assert str(request.url) == f"{ISSUER}/protocol/openid-connect/logout"  # nothing in the URL
    assert parse_qs(request.content.decode()) == {"refresh_token": ["the-refresh-token"]}
    assert request.headers["authorization"].startswith("Basic ")


async def test_signing_out_uses_the_internal_url_when_set() -> None:
    # Keycloak always publishes the browser's address for this endpoint, even when it is asked on
    # the internal one. The API's container cannot reach that address.
    keycloak = Keycloak()

    await client(keycloak, internal_url=INTERNAL).end_session("the-refresh-token")

    assert str(keycloak.requests[-1].url) == f"{INTERNAL}/protocol/openid-connect/logout"


async def test_a_session_that_is_already_over_counts_as_signed_out() -> None:
    keycloak = Keycloak()
    keycloak.logout_reply = httpx2.Response(400, json={"error": "invalid_grant"})

    await client(keycloak).end_session("the-refresh-token")


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(401, json={"error": "invalid_client"}),
        httpx2.Response(400, json={"error": "invalid_request"}),
        httpx2.Response(503),
    ],
    ids=["wrong-client-secret", "invalid-request", "unavailable"],
)
async def test_a_failed_sign_out_is_reported(reply: httpx2.Response) -> None:
    keycloak = Keycloak()
    keycloak.logout_reply = reply

    with pytest.raises(OidcError) as raised:
        await client(keycloak).end_session("the-refresh-token")

    assert "sign-out failed" in raised.value.reason
    assert "the-refresh-token" not in raised.value.reason


async def test_a_timeout_while_signing_out_is_reported() -> None:
    keycloak = Keycloak()

    def hang_on_logout(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/logout"):
            raise httpx2.ReadTimeout("timed out", request=request)
        return keycloak(request)

    with pytest.raises(OidcError):
        await client(hang_on_logout).end_session("the-refresh-token")


# --- Keycloak's logout token -----------------------------------------------------------------


def logout_token(key: rsa.RSAPrivateKey, kid: str) -> str:
    return signed(key, kid, aud=CLIENT, typ="Logout", sid="kc-1", events={LOGOUT_EVENT: {}})


async def test_a_logout_token_signed_with_a_rotated_key_is_verified() -> None:
    keycloak, clock = Keycloak(), Clock()
    oidc = client(keycloak, clock)
    await oidc.keys()  # cached: only the old key
    clock.now += 120
    keycloak.jwks = [jwk(NEW_KEY, "new")]

    ended = await oidc.verify_logout(logout_token(NEW_KEY, "new"))

    assert ended.subject == "user-1"
    assert ended.keycloak_session == "kc-1"


async def test_forged_logout_tokens_cannot_make_us_flood_keycloak() -> None:
    # Anyone who reaches the route can name an unknown key. Keycloak's keys are asked for at most
    # once more, however many such tokens arrive.
    keycloak = Keycloak()
    oidc = client(keycloak)

    for _ in range(20):
        with pytest.raises(TokenError):
            await oidc.verify_logout(logout_token(NEW_KEY, "never-published"))

    assert keycloak.count("/certs") <= 2
