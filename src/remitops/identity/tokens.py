"""Validation of the tokens Keycloak issues at a login, a refresh or a logout, and what they say.

Every check is its own line, so each can be read, tested and reasoned about on its own:

    algorithm   RS256 only, from an allowlist: no "none", no HMAC with a public key
    key         the token's kid must be one of Keycloak's published signing keys
    signature   verified by PyJWT with that key
    issuer      exactly the configured issuer
    audience    the ID token's aud includes this client (the access token's is Keycloak's own)
    time        exp, iat required; not expired, not issued in the future
    type        Keycloak's typ claim: one kind of token cannot pass as another
    azp         names this client (logout tokens have none)
    nonce       at a login: the ID token belongs to the login this browser started
    subject     at a refresh, which has no nonce: still the user the session belongs to
    event       at a logout: the token says "sign this user out", and carries no nonce

Errors never say which check failed; the reason is kept on the exception for the logs.
"""

import hmac
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import jwt

ALGORITHM = "RS256"
# The realm roles RemitOps understands; any other role in a token (Keycloak's own
# default-roles-remitops, offline_access, ...) grants nothing.
ROLES = frozenset({"viewer", "responder", "service_owner", "change_approver", "auditor", "admin"})
LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
LEEWAY_SECONDS = 30  # tolerated clock difference between Keycloak and this process


class TokenError(Exception):
    """A token that is not believed. The message is fixed; ``reason`` is for the logs only."""

    def __init__(self, reason: str) -> None:
        super().__init__("token validation failed")
        self.reason = reason


class UnknownKeyError(TokenError):
    """The token names a key we do not have: Keycloak may have rotated its signing key."""


@dataclass(frozen=True)
class SignedInUser:
    subject: str
    username: str
    roles: frozenset[str]
    teams: frozenset[str]
    keycloak_session: str | None  # the ID a logout token will name; None if unknown


@dataclass(frozen=True)
class EndedAtKeycloak:
    """What a logout token says is over: one Keycloak session, or all of the user's if None."""

    subject: str
    keycloak_session: str | None


class TokenValidator:
    def __init__(
        self, *, issuer: str, client_id: str, leeway_seconds: int = LEEWAY_SECONDS
    ) -> None:
        self._issuer = issuer
        self._client_id = client_id
        self._leeway = leeway_seconds

    def id_token(self, token: str, keys: Mapping[str, jwt.PyJWK], *, nonce: str) -> dict[str, Any]:
        """The claims of a login's ID token."""
        claims = self._id_claims(token, keys)
        received = claims.get("nonce")
        if not isinstance(received, str) or not hmac.compare_digest(
            received.encode(), nonce.encode()
        ):
            raise TokenError("nonce does not match this login")
        return claims

    def refreshed_id_token(
        self, token: str, keys: Mapping[str, jwt.PyJWK], *, subject: str
    ) -> dict[str, Any]:
        """The claims of a refresh's ID token: no nonce, but the same user (OIDC Core 12.2)."""
        claims = self._id_claims(token, keys)
        if claims["sub"] != subject:
            raise TokenError("refreshed ID token is for another user")
        return claims

    def _id_claims(self, token: str, keys: Mapping[str, jwt.PyJWK]) -> dict[str, Any]:
        """Every ID token check except the one that differs between a login and a refresh."""
        claims = self._decode(token, keys, audience=self._client_id, typ="ID")
        azp = claims.get("azp")
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        if len(audiences) > 1 and azp is None:
            raise TokenError("several audiences and no azp")  # OIDC Core 3.1.3.7
        if azp is not None and azp != self._client_id:
            raise TokenError("azp names another client")
        return claims

    def access_token(self, token: str, keys: Mapping[str, jwt.PyJWK]) -> dict[str, Any]:
        claims = self._decode(token, keys, audience=None, typ="Bearer")
        if claims.get("azp") != self._client_id:
            raise TokenError("access token was issued to another client")
        return claims

    def logout_token(self, token: str, keys: Mapping[str, jwt.PyJWK]) -> EndedAtKeycloak:
        """What Keycloak signed out (OpenID Connect Back-Channel Logout 1.0, 2.6)."""
        claims = self._decode(token, keys, audience=self._client_id, typ="Logout")
        events = claims.get("events")
        if not isinstance(events, dict) or LOGOUT_EVENT not in events:
            raise TokenError("token carries no logout event")
        if "nonce" in claims:
            raise TokenError("logout token carries a nonce")
        session = claims.get("sid")
        if session is not None and (not isinstance(session, str) or not session):
            raise TokenError("malformed session ID in the logout token")
        return EndedAtKeycloak(subject=claims["sub"], keycloak_session=session)

    def signed_in_user(
        self, id_claims: Mapping[str, Any], access_claims: Mapping[str, Any]
    ) -> SignedInUser:
        """The user both validated tokens describe. Roles and teams come from the access token."""
        if id_claims["sub"] != access_claims["sub"]:
            raise TokenError("ID token and access token are for different users")
        username = id_claims.get("preferred_username")
        realm_access = access_claims.get("realm_access")
        roles = realm_access.get("roles") if isinstance(realm_access, dict) else None
        session = id_claims.get("sid")
        return SignedInUser(
            subject=id_claims["sub"],
            username=username if isinstance(username, str) else id_claims["sub"],
            roles=_strings(roles) & ROLES,
            teams=_strings(access_claims.get("teams")),
            keycloak_session=session if isinstance(session, str) and session else None,
        )

    def _decode(
        self,
        token: str,
        keys: Mapping[str, jwt.PyJWK],
        *,
        audience: str | None,
        typ: str,
    ) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenError("not a well-formed token") from None
        # Checked before any key is used: the header is attacker-controlled.
        if header.get("alg") != ALGORITHM:
            raise TokenError(f"algorithm {header.get('alg')!r} is not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenError("token names no signing key")
        key = keys.get(kid)
        if key is None:
            raise UnknownKeyError(f"unknown signing key {kid!r}")
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=[ALGORITHM],
                issuer=self._issuer,
                audience=audience,
                leeway=self._leeway,
                options={
                    "require": ["exp", "iat", "iss", "sub", *(["aud"] if audience else [])],
                    "verify_aud": audience is not None,
                },
            )
        except jwt.PyJWTError as error:
            raise TokenError(f"{type(error).__name__}: {error}") from None
        if not isinstance(claims["iat"], int) or claims["iat"] > time.time() + self._leeway:
            raise TokenError("token was issued in the future")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise TokenError("token has no subject")
        if claims.get("typ") != typ:
            raise TokenError(f"expected a token of type {typ!r}")
        return claims


def _strings(value: object) -> frozenset[str]:
    """The strings in a JSON list; anything that is not a list of strings grants nothing."""
    if not isinstance(value, list):
        return frozenset()
    return frozenset(item for item in value if isinstance(item, str))
