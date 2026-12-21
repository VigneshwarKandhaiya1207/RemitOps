"""The BFF's OpenID Connect client: discovery, keys, code exchange, refresh, sign-out, verification.

Trust starts from one configured value, the issuer. Everything Keycloak's discovery document
says is checked against it before use: the browser is sent only to the issuer, and the client
secret, authorization codes and refresh tokens go only to the issuer or the configured internal
URL.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import httpx2
import jwt

from remitops.core.settings import OidcSettings
from remitops.identity.login import LoginState
from remitops.identity.session import Tokens
from remitops.identity.tokens import (
    EndedAtKeycloak,
    SignedInUser,
    TokenValidator,
    UnknownKeyError,
)

SCOPE = "openid"  # the realm's default client scopes add profile, email and roles
SIGNING_ALGORITHM = "RS256"
# At most one forced key refresh per minute, however many tokens name unknown keys.
KEY_REFRESH_SECONDS = 60.0


class OidcError(Exception):
    """Keycloak could not be reached or gave an answer that is not trusted.

    The message is fixed; ``reason`` is for the logs only.
    """

    def __init__(self, reason: str) -> None:
        super().__init__("identity provider request failed")
        self.reason = reason


class RefreshRefusedError(OidcError):
    """Keycloak no longer accepts this refresh token: the user has to sign in again.

    Only for the OAuth error invalid_grant. An outage or a mistake in our own configuration is a
    plain OidcError, so that neither signs users out.
    """


@dataclass(frozen=True)
class ProviderMetadata:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str


class OidcClient:
    def __init__(
        self,
        settings: OidcSettings,
        http: httpx2.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._http = http
        self._clock = clock
        self._validator = TokenValidator(issuer=settings.issuer, client_id=settings.client_id)
        self._metadata: ProviderMetadata | None = None
        self._keys: Mapping[str, jwt.PyJWK] | None = None
        self._keys_requested_at = 0.0
        self._keys_lock = asyncio.Lock()

    async def metadata(self) -> ProviderMetadata:
        """Keycloak's endpoints, from its discovery document. Fetched once, then cached."""
        if self._metadata is None:
            document = await self._get_json(self._settings.discovery_url())
            self._metadata = self._trusted(document)
        return self._metadata

    async def authorization_url(self, login: LoginState) -> str:
        """Where to send the browser to sign in."""
        metadata = await self.metadata()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._settings.client_id,
                "redirect_uri": self._settings.redirect_uri,
                "scope": SCOPE,
                "state": login.state,
                "nonce": login.nonce,
                "code_challenge": login.challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{metadata.authorization_endpoint}?{query}"

    async def exchange_code(self, code: str, verifier: str) -> Tokens:
        """Exchange an authorization code for tokens. The tokens are not verified yet."""
        response = await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.redirect_uri,
                "code_verifier": verifier,
            }
        )
        if response.status_code != 200:
            raise OidcError(f"code exchange failed: {_status_and_error(response)}")
        return _tokens(_json_object(response))

    async def refresh(self, refresh_token: str) -> Tokens:
        """Exchange a refresh token, which works once, for new tokens. Not verified yet."""
        response = await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
        if response.status_code != 200:
            reason = f"refresh failed: {_status_and_error(response)}"
            if response.status_code == 400 and _oauth_error(response) == "invalid_grant":
                raise RefreshRefusedError(reason)
            raise OidcError(reason)
        return _tokens(_json_object(response))

    async def end_session(self, refresh_token: str) -> None:
        """End the user's Keycloak session, so the next sign-in asks for the password again.

        Sent from here rather than by redirecting the browser, which would put the ID token in a
        URL. A session that is already over counts as success.
        """
        metadata = await self.metadata()
        response = await self._post(metadata.end_session_endpoint, {"refresh_token": refresh_token})
        already_over = response.status_code == 400 and _oauth_error(response) == "invalid_grant"
        if response.status_code not in (200, 204) and not already_over:
            raise OidcError(f"sign-out failed: {_status_and_error(response)}")

    async def keys(self, *, refresh: bool = False) -> Mapping[str, jwt.PyJWK]:
        """Keycloak's RSA signing keys by key ID, cached. A forced refresh is rate-limited."""
        async with self._keys_lock:
            recent = self._clock() - self._keys_requested_at < KEY_REFRESH_SECONDS
            if self._keys is not None and (recent or not refresh):
                return self._keys
            metadata = await self.metadata()
            self._keys_requested_at = self._clock()  # counts a failed attempt as well
            document = await self._get_json(metadata.jwks_uri)
            keys = _signing_keys(document.get("keys"))
            if not keys:
                raise OidcError("Keycloak published no usable signing key")
            self._keys = keys
            return keys

    async def verify(self, tokens: Tokens, *, nonce: str) -> SignedInUser:
        """Verify a login's ID and access tokens and return the user they describe."""
        return await self._verify(
            tokens, lambda keys: self._validator.id_token(tokens.id_token, keys, nonce=nonce)
        )

    async def verify_refreshed(self, tokens: Tokens, *, subject: str) -> SignedInUser:
        """Verify a refresh's tokens: the same user, with the roles and teams of now."""
        return await self._verify(
            tokens,
            lambda keys: self._validator.refreshed_id_token(tokens.id_token, keys, subject=subject),
        )

    async def _verify(
        self, tokens: Tokens, id_claims: Callable[[Mapping[str, jwt.PyJWK]], dict[str, Any]]
    ) -> SignedInUser:
        def check(keys: Mapping[str, jwt.PyJWK]) -> SignedInUser:
            access_claims = self._validator.access_token(tokens.access_token, keys)
            return self._validator.signed_in_user(id_claims(keys), access_claims)

        return await self._with_keys(check)

    async def verify_logout(self, token: str) -> EndedAtKeycloak:
        """Verify a logout token from Keycloak and return what it says is over."""
        return await self._with_keys(lambda keys: self._validator.logout_token(token, keys))

    async def _with_keys[T](self, check: Callable[[Mapping[str, jwt.PyJWK]], T]) -> T:
        try:
            return check(await self.keys())
        except UnknownKeyError:
            # The realm may have rotated its signing key since we last asked: ask once more.
            return check(await self.keys(refresh=True))

    def _trusted(self, document: Mapping[str, Any]) -> ProviderMetadata:
        issuer = self._settings.issuer
        if document.get("issuer") != issuer:
            raise OidcError(f"discovery names another issuer: {document.get('issuer')!r}")
        endpoints = [
            document.get(name)
            for name in (
                "authorization_endpoint",
                "token_endpoint",
                "jwks_uri",
                "end_session_endpoint",
            )
        ]
        if not all(isinstance(endpoint, str) for endpoint in endpoints):
            raise OidcError("discovery document is incomplete")
        authorization, token, jwks, end_session = (str(endpoint) for endpoint in endpoints)
        if not authorization.startswith(f"{issuer}/"):
            raise OidcError(f"login page is not the issuer's: {authorization!r}")
        internal = self._settings.internal_url
        trusted = tuple(f"{base}/" for base in (issuer, internal) if base)
        for endpoint in (token, jwks, end_session):
            if not endpoint.startswith(trusted):
                raise OidcError(f"endpoint outside the issuer: {endpoint!r}")
        if internal and end_session.startswith(f"{issuer}/"):
            # Keycloak publishes the browser's address for this one, even on the internal URL.
            end_session = internal + end_session.removeprefix(issuer)
        return ProviderMetadata(
            authorization_endpoint=authorization,
            token_endpoint=token,
            jwks_uri=jwks,
            end_session_endpoint=end_session,
        )

    async def _token_request(self, form: Mapping[str, str]) -> httpx2.Response:
        metadata = await self.metadata()
        return await self._post(metadata.token_endpoint, form)

    async def _post(self, url: str, form: Mapping[str, str]) -> httpx2.Response:
        """Post a form, authenticated as this client."""
        # client_secret_basic: the secret goes in a header, never in the body (RFC 6749, 2.3.1,
        # which also has both values form-encoded first).
        auth = httpx2.BasicAuth(
            quote(self._settings.client_id, safe=""),
            quote(self._settings.client_secret.get_secret_value(), safe=""),
        )
        return await self._request("POST", url, data=dict(form), auth=auth)

    async def _get_json(self, url: str) -> dict[str, Any]:
        response = await self._request("GET", url)
        if response.status_code != 200:
            raise OidcError(f"GET {url} returned {response.status_code}")
        return _json_object(response)

    async def _request(self, method: str, url: str, **options: Any) -> httpx2.Response:
        try:
            return await self._http.request(
                method,
                url,
                timeout=self._settings.http_timeout_seconds,
                follow_redirects=False,
                **options,
            )
        except httpx2.HTTPError as error:
            raise OidcError(f"{type(error).__name__} calling {url}") from None


def _json_object(response: httpx2.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        raise OidcError("answer is not JSON") from None
    if not isinstance(body, dict):
        raise OidcError("answer is not a JSON object")
    return body


def _oauth_error(response: httpx2.Response) -> str | None:
    try:
        error = _json_object(response).get("error")
    except OidcError:
        return None
    return error if isinstance(error, str) else None


def _status_and_error(response: httpx2.Response) -> str:
    """For the logs. Never the error's description, which can quote what was sent."""
    error = _oauth_error(response)
    return f"{response.status_code} {error!r}" if error else str(response.status_code)


def _tokens(body: Mapping[str, Any]) -> Tokens:
    access, refresh, id_token = (
        body.get(name) for name in ("access_token", "refresh_token", "id_token")
    )
    expires_in = body.get("expires_in")
    if not (isinstance(access, str) and isinstance(refresh, str) and isinstance(id_token, str)):
        raise OidcError("token answer is missing a token")
    if str(body.get("token_type")).lower() != "bearer":
        raise OidcError(f"unexpected token type {body.get('token_type')!r}")
    if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
        raise OidcError("token answer has no usable expiry")
    return Tokens(
        access_token=access,
        refresh_token=refresh,
        id_token=id_token,
        expires_at=int(time.time()) + expires_in,
    )


def _signing_keys(entries: object) -> dict[str, jwt.PyJWK]:
    """The RS256 signature keys of a JWKS. Encryption keys and anything unusable are skipped."""
    keys: dict[str, jwt.PyJWK] = {}
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("kid"), str)
            and entry.get("kty") == "RSA"
            and entry.get("use", "sig") == "sig"
            and entry.get("alg", SIGNING_ALGORITHM) == SIGNING_ALGORITHM
        ):
            try:
                keys[entry["kid"]] = jwt.PyJWK.from_dict(entry, algorithm=SIGNING_ALGORITHM)
            except jwt.PyJWTError:
                continue
    return keys
