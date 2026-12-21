"""The BFF's OpenID Connect client: discovery, signing keys, the code exchange, verification.

Trust starts from one configured value, the issuer. Everything Keycloak's discovery document
says is checked against it before use: the browser is sent only to the issuer, and the client
secret and authorization codes go only to the issuer or the configured internal URL.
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
from remitops.identity.tokens import SignedInUser, TokenValidator, UnknownKeyError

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


@dataclass(frozen=True)
class ProviderMetadata:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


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
        metadata = await self.metadata()
        # client_secret_basic: the secret goes in a header, never in the body (RFC 6749, 2.3.1,
        # which also has both values form-encoded first).
        auth = httpx2.BasicAuth(
            quote(self._settings.client_id, safe=""),
            quote(self._settings.client_secret.get_secret_value(), safe=""),
        )
        response = await self._request(
            "POST",
            metadata.token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.redirect_uri,
                "code_verifier": verifier,
            },
            auth=auth,
        )
        if response.status_code != 200:
            raise OidcError(f"code exchange failed: {_error_code(response)}")
        return _tokens(_json_object(response))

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
        try:
            return self._check(tokens, await self.keys(), nonce)
        except UnknownKeyError:
            # The realm may have rotated its signing key since we last asked: ask once more.
            return self._check(tokens, await self.keys(refresh=True), nonce)

    def _check(self, tokens: Tokens, keys: Mapping[str, jwt.PyJWK], nonce: str) -> SignedInUser:
        id_claims = self._validator.id_token(tokens.id_token, keys, nonce=nonce)
        access_claims = self._validator.access_token(tokens.access_token, keys)
        return self._validator.signed_in_user(id_claims, access_claims)

    def _trusted(self, document: Mapping[str, Any]) -> ProviderMetadata:
        issuer = self._settings.issuer
        if document.get("issuer") != issuer:
            raise OidcError(f"discovery names another issuer: {document.get('issuer')!r}")
        endpoints = [
            document.get(name) for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")
        ]
        if not all(isinstance(endpoint, str) for endpoint in endpoints):
            raise OidcError("discovery document is incomplete")
        authorization, token, jwks = (str(endpoint) for endpoint in endpoints)
        if not authorization.startswith(f"{issuer}/"):
            raise OidcError(f"login page is not the issuer's: {authorization!r}")
        trusted = tuple(f"{base}/" for base in (issuer, self._settings.internal_url) if base)
        for endpoint in (token, jwks):
            if not endpoint.startswith(trusted):
                raise OidcError(f"endpoint outside the issuer: {endpoint!r}")
        return ProviderMetadata(
            authorization_endpoint=authorization, token_endpoint=token, jwks_uri=jwks
        )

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


def _error_code(response: httpx2.Response) -> str:
    """Status and OAuth error code only: error descriptions can quote what was sent."""
    try:
        error = _json_object(response).get("error")
    except OidcError:
        error = None
    if not isinstance(error, str):
        return str(response.status_code)
    return f"{response.status_code} {error!r}"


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
