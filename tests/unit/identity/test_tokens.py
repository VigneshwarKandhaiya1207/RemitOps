"""Token validation: the checks that decide whether a login's tokens are believed.

Tokens here are really signed, with RSA keys generated for the test, then attacked one check at a
time. Nothing is mocked: PyJWT verifies real signatures exactly as it will against Keycloak's keys.
"""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from remitops.identity.tokens import TokenError, TokenValidator, UnknownKeyError

ISSUER = "https://auth.remitops.localhost/realms/remitops"
CLIENT = "remitops-bff"
NONCE = "n" * 43
KID = "key-1"
LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"

PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_JWK = json.loads(RSAAlgorithm.to_jwk(PRIVATE.public_key())) | {"kid": KID, "alg": "RS256"}
KEYS = {KID: jwt.PyJWK.from_dict(PUBLIC_JWK)}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def id_claims(**changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT,
        "azp": CLIENT,
        "sub": "user-1",
        "typ": "ID",
        "iat": now,
        "exp": now + 300,
        "nonce": NONCE,
        "preferred_username": "sam.responder",
    }
    claims.update(changes)
    return {key: value for key, value in claims.items() if value is not None}


def access_claims(**changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": "account",  # Keycloak's default audience; the BFF is named in azp
        "azp": CLIENT,
        "sub": "user-1",
        "typ": "Bearer",
        "iat": now,
        "exp": now + 300,
        "realm_access": {"roles": ["responder", "default-roles-remitops", "offline_access"]},
        "teams": ["storefront"],
    }
    claims.update(changes)
    return {key: value for key, value in claims.items() if value is not None}


def logout_claims(**changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT,
        "sub": "user-1",
        "sid": "keycloak-session-1",
        "typ": "Logout",
        "iat": now,
        "exp": now + 120,
        "jti": "logout-1",
        "events": {LOGOUT_EVENT: {}},
    }
    claims.update(changes)
    return {key: value for key, value in claims.items() if value is not None}


def sign(claims: dict[str, Any], key: rsa.RSAPrivateKey = PRIVATE, **headers: Any) -> str:
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID, **headers})


@pytest.fixture
def validator() -> TokenValidator:
    return TokenValidator(issuer=ISSUER, client_id=CLIENT)


# --- ID token: accepted ----------------------------------------------------------------------


def test_a_valid_id_token_is_accepted(validator: TokenValidator) -> None:
    claims = validator.id_token(sign(id_claims()), KEYS, nonce=NONCE)

    assert claims["sub"] == "user-1"


# --- ID token: signature and algorithm --------------------------------------------------------


def test_an_unsigned_token_is_refused(validator: TokenValidator) -> None:
    # alg "none": the classic attack where a token claims it needs no signature.
    header = b64(json.dumps({"alg": "none", "kid": KID}).encode())
    payload = b64(json.dumps(id_claims()).encode())

    with pytest.raises(TokenError):
        validator.id_token(f"{header}.{payload}.", KEYS, nonce=NONCE)


def test_an_hmac_token_signed_with_the_public_key_is_refused(validator: TokenValidator) -> None:
    # Key confusion: HS256 "signed" with the public key, which anyone can download.
    public_pem = PRIVATE.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signing_input = (
        b64(json.dumps({"alg": "HS256", "kid": KID}).encode())
        + "."
        + b64(json.dumps(id_claims()).encode())
    )
    signature = b64(hmac.new(public_pem, signing_input.encode(), hashlib.sha256).digest())

    with pytest.raises(TokenError):
        validator.id_token(f"{signing_input}.{signature}", KEYS, nonce=NONCE)


def test_only_rs256_is_accepted(validator: TokenValidator) -> None:
    token = jwt.encode(id_claims(), PRIVATE, algorithm="RS512", headers={"kid": KID})

    with pytest.raises(TokenError):
        validator.id_token(token, KEYS, nonce=NONCE)


def test_a_token_signed_by_another_key_is_refused(validator: TokenValidator) -> None:
    with pytest.raises(TokenError):
        validator.id_token(sign(id_claims(), key=OTHER), KEYS, nonce=NONCE)


def test_a_tampered_payload_is_refused(validator: TokenValidator) -> None:
    header, _, signature = sign(id_claims()).split(".")
    forged = b64(json.dumps(id_claims(sub="admin-user")).encode())

    with pytest.raises(TokenError):
        validator.id_token(f"{header}.{forged}.{signature}", KEYS, nonce=NONCE)


def test_an_unknown_key_id_is_reported_separately(validator: TokenValidator) -> None:
    # The caller may fetch Keycloak's keys again once: the realm may have rotated its key.
    with pytest.raises(UnknownKeyError):
        validator.id_token(sign(id_claims(), kid="key-2"), KEYS, nonce=NONCE)


def test_a_token_without_a_key_id_is_refused(validator: TokenValidator) -> None:
    token = jwt.encode(id_claims(), PRIVATE, algorithm="RS256")

    with pytest.raises(TokenError):
        validator.id_token(token, KEYS, nonce=NONCE)


@pytest.mark.parametrize("token", ["", "not-a-token", "a.b", "a.b.c.d"])
def test_garbage_is_refused(validator: TokenValidator, token: str) -> None:
    with pytest.raises(TokenError):
        validator.id_token(token, KEYS, nonce=NONCE)


# --- ID token: claims ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://evil.example/realms/remitops"},
        {"iss": f"{ISSUER}/"},
        {"aud": "another-client"},
        {"exp": int(time.time()) - 120},
        {"iat": int(time.time()) + 3600},
        {"exp": None},
        {"iat": None},
        {"sub": None},
        {"nonce": "x" * 43},
        {"nonce": None},
        {"azp": "another-client"},
        {"aud": [CLIENT, "another-client"], "azp": None},
        {"typ": "Bearer"},
    ],
    ids=[
        "wrong-issuer",
        "issuer-with-slash",
        "wrong-audience",
        "expired",
        "issued-in-the-future",
        "no-expiry",
        "no-issued-at",
        "no-subject",
        "wrong-nonce",
        "no-nonce",
        "wrong-azp",
        "two-audiences-without-azp",
        "access-token-as-id-token",
    ],
)
def test_id_token_claims_are_checked(validator: TokenValidator, changes: dict[str, Any]) -> None:
    with pytest.raises(TokenError):
        validator.id_token(sign(id_claims(**changes)), KEYS, nonce=NONCE)


def test_errors_do_not_say_which_check_failed(validator: TokenValidator) -> None:
    with pytest.raises(TokenError) as raised:
        validator.id_token(sign(id_claims(nonce="x" * 43)), KEYS, nonce=NONCE)

    assert str(raised.value) == "token validation failed"
    assert raised.value.reason  # kept for the logs, never sent to the browser


# --- ID token from a refresh ------------------------------------------------------------------


def test_a_refreshed_id_token_needs_no_nonce(validator: TokenValidator) -> None:
    # There is no login to tie it to (OpenID Connect Core, 12.2): the user must match instead.
    token = sign(id_claims(nonce=None))

    claims = validator.refreshed_id_token(token, KEYS, subject="user-1")

    assert claims["sub"] == "user-1"


@pytest.mark.parametrize(
    "changes",
    [
        {"sub": "user-2"},
        {"iss": "https://evil.example/realms/remitops"},
        {"aud": "another-client"},
        {"azp": "another-client"},
        {"exp": int(time.time()) - 120},
        {"typ": "Bearer"},
    ],
    ids=["another-user", "wrong-issuer", "wrong-audience", "wrong-azp", "expired", "access-token"],
)
def test_every_other_check_still_applies_to_a_refreshed_id_token(
    validator: TokenValidator, changes: dict[str, Any]
) -> None:
    token = sign(id_claims(nonce=None, **changes))

    with pytest.raises(TokenError):
        validator.refreshed_id_token(token, KEYS, subject="user-1")


# --- Access token ----------------------------------------------------------------------------


def test_a_valid_access_token_is_accepted(validator: TokenValidator) -> None:
    claims = validator.access_token(sign(access_claims()), KEYS)

    assert claims["azp"] == CLIENT


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://evil.example/realms/remitops"},
        {"azp": "remitops-simulator"},
        {"azp": None},
        {"exp": int(time.time()) - 120},
        {"typ": "ID"},
    ],
    ids=["wrong-issuer", "another-client", "no-azp", "expired", "id-token-as-access-token"],
)
def test_access_token_claims_are_checked(
    validator: TokenValidator, changes: dict[str, Any]
) -> None:
    with pytest.raises(TokenError):
        validator.access_token(sign(access_claims(**changes)), KEYS)


def test_an_access_token_signed_by_another_key_is_refused(validator: TokenValidator) -> None:
    with pytest.raises(TokenError):
        validator.access_token(sign(access_claims(), key=OTHER), KEYS)


# --- Logout token ----------------------------------------------------------------------------


def test_a_valid_logout_token_names_the_user_and_the_session(validator: TokenValidator) -> None:
    ended = validator.logout_token(sign(logout_claims(), typ="logout+jwt"), KEYS)

    assert ended.subject == "user-1"
    assert ended.keycloak_session == "keycloak-session-1"


def test_a_logout_token_may_name_only_the_user(validator: TokenValidator) -> None:
    # Then every session of the user is over (Back-Channel Logout 1.0, 2.4).
    ended = validator.logout_token(sign(logout_claims(sid=None)), KEYS)

    assert ended.subject == "user-1"
    assert ended.keycloak_session is None


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://evil.example/realms/remitops"},
        {"aud": "another-client"},
        {"aud": None},
        {"exp": int(time.time()) - 120},
        {"exp": None},
        {"iat": int(time.time()) + 3600},
        {"sub": None},
        {"sid": ""},
        {"sid": 7},
        {"typ": "ID"},
        {"typ": "Bearer"},
        {"nonce": NONCE},
        {"events": None},
        {"events": {"http://schemas.openid.net/event/another": {}}},
        {"events": LOGOUT_EVENT},
    ],
    ids=[
        "wrong-issuer",
        "wrong-audience",
        "no-audience",
        "expired",
        "no-expiry",
        "issued-in-the-future",
        "no-subject",
        "empty-session",
        "session-not-text",
        "id-token",
        "access-token",
        "has-a-nonce",
        "no-event",
        "another-event",
        "malformed-events",
    ],
)
def test_logout_token_claims_are_checked(
    validator: TokenValidator, changes: dict[str, Any]
) -> None:
    with pytest.raises(TokenError):
        validator.logout_token(sign(logout_claims(**changes)), KEYS)


def test_a_logout_token_signed_by_another_key_is_refused(validator: TokenValidator) -> None:
    # The route has no cookie and no CSRF token: this signature is all that protects it.
    with pytest.raises(TokenError):
        validator.logout_token(sign(logout_claims(), key=OTHER), KEYS)


def test_a_logout_token_cannot_be_used_to_sign_in(validator: TokenValidator) -> None:
    with pytest.raises(TokenError):
        validator.id_token(sign(logout_claims(nonce=NONCE)), KEYS, nonce=NONCE)


# --- The signed-in user ----------------------------------------------------------------------


def test_only_remitops_roles_are_kept(validator: TokenValidator) -> None:
    # Keycloak's own roles (default-roles-remitops, offline_access) grant nothing here.
    user = validator.signed_in_user(id_claims(), access_claims())

    assert user.subject == "user-1"
    assert user.username == "sam.responder"
    assert user.roles == frozenset({"responder"})
    assert user.teams == frozenset({"storefront"})


def test_missing_role_and_team_claims_mean_no_roles_and_no_teams(
    validator: TokenValidator,
) -> None:
    user = validator.signed_in_user(id_claims(), access_claims(realm_access=None, teams=None))

    assert user.roles == frozenset()
    assert user.teams == frozenset()


def test_malformed_role_and_team_claims_grant_nothing(validator: TokenValidator) -> None:
    user = validator.signed_in_user(
        id_claims(), access_claims(realm_access={"roles": "admin"}, teams="payments")
    )

    assert user.roles == frozenset()
    assert user.teams == frozenset()


def test_the_keycloak_session_is_kept(validator: TokenValidator) -> None:
    # Keycloak's logout token names this session, so it must be known from the sign-in on.
    user = validator.signed_in_user(id_claims(sid="keycloak-session-1"), access_claims())

    assert user.keycloak_session == "keycloak-session-1"


@pytest.mark.parametrize("sid", [None, "", 7], ids=["missing", "empty", "not-text"])
def test_an_unusable_keycloak_session_is_unknown(validator: TokenValidator, sid: object) -> None:
    user = validator.signed_in_user(id_claims(sid=sid), access_claims())

    assert user.keycloak_session is None


def test_tokens_for_different_users_are_refused(validator: TokenValidator) -> None:
    with pytest.raises(TokenError):
        validator.signed_in_user(id_claims(), access_claims(sub="user-2"))
