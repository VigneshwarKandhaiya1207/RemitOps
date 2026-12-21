"""The BFF's OIDC client against the running Keycloak: real keys, a real sign-in, real refusals.

Unit tests cover what a real Keycloak will not do on demand (tests/unit/identity/test_oidc.py).
Everything here is Keycloak's own behaviour. Skipped unless REMITOPS_KEYCLOAK_URL,
REMITOPS_TLS_CA and the REMITOPS_KEYCLOAK_* secrets are set (see test_keycloak.py). The refresh
tests change a user's account, so they also need KEYCLOAK_ADMIN_PASSWORD and use a temporary user.
"""

from collections.abc import AsyncIterator, Iterator
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from pydantic import SecretStr

from remitops.core.settings import OidcSettings
from remitops.identity.login import LoginState, new_secret
from remitops.identity.oidc import OidcClient, OidcError, RefreshRefusedError
from remitops.identity.session import Tokens
from remitops.identity.tokens import SignedInUser, TokenError
from tests.platform._admin import TemporaryUser, temporary_user
from tests.platform._browser import Browser, env
from tests.platform._tls import tls_context

pytestmark = pytest.mark.platform

REDIRECT_URI = "https://remitops.localhost/auth/callback"


def oidc_settings(client_secret: str | None = None) -> OidcSettings:
    return OidcSettings(
        issuer=f"{env('REMITOPS_KEYCLOAK_URL').rstrip('/')}/realms/remitops",
        client_secret=SecretStr(client_secret or env("REMITOPS_KEYCLOAK_BFF_SECRET")),
        redirect_uri=REDIRECT_URI,
    )


@pytest.fixture
async def http() -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(verify=tls_context()) as client:
        yield client


@pytest.fixture
def oidc(http: httpx2.AsyncClient) -> OidcClient:
    return OidcClient(oidc_settings(), http)


def new_login() -> LoginState:
    return LoginState(
        state=new_secret(), nonce=new_secret(), verifier=new_secret(), return_path="/"
    )


async def sign_in(oidc: OidcClient, login: LoginState, username: str) -> str:
    """The browser's half of the flow. Returns the authorization code Keycloak hands back."""
    callback = Browser().sign_in(await oidc.authorization_url(login), username)
    assert callback.startswith(f"{REDIRECT_URI}?")
    params = parse_qs(urlsplit(callback).query)
    assert params["state"] == [login.state]
    return params["code"][0]


async def test_discovery_is_trusted(oidc: OidcClient) -> None:
    metadata = await oidc.metadata()

    assert metadata.authorization_endpoint.startswith("https://")


async def test_only_keycloaks_signing_keys_are_loaded(oidc: OidcClient) -> None:
    # Keycloak publishes an encryption key (RSA-OAEP) next to its RS256 signing key.
    keys = await oidc.keys()

    assert keys
    assert {key.algorithm_name for key in keys.values()} == {"RS256"}


async def test_a_real_sign_in_is_verified(oidc: OidcClient) -> None:
    login = new_login()
    code = await sign_in(oidc, login, "sam.responder")

    user = await oidc.verify(await oidc.exchange_code(code, login.verifier), nonce=login.nonce)

    assert user.username == "sam.responder"
    assert user.roles == frozenset({"responder"})
    assert user.teams == frozenset({"storefront"})


async def test_tokens_from_another_login_are_refused(oidc: OidcClient) -> None:
    login = new_login()
    code = await sign_in(oidc, login, "vera.viewer")
    tokens = await oidc.exchange_code(code, login.verifier)

    with pytest.raises(TokenError):
        await oidc.verify(tokens, nonce=new_secret())


async def test_a_code_works_only_once(oidc: OidcClient) -> None:
    login = new_login()
    code = await sign_in(oidc, login, "vera.viewer")
    await oidc.exchange_code(code, login.verifier)

    with pytest.raises(OidcError) as raised:
        await oidc.exchange_code(code, login.verifier)
    assert "invalid_grant" in raised.value.reason


async def test_a_code_is_useless_without_its_verifier(oidc: OidcClient) -> None:
    # What PKCE is for: someone who intercepts the code still cannot redeem it.
    code = await sign_in(oidc, new_login(), "vera.viewer")

    with pytest.raises(OidcError) as raised:
        await oidc.exchange_code(code, new_secret())
    assert "invalid_grant" in raised.value.reason


async def test_a_wrong_client_secret_is_refused(http: httpx2.AsyncClient) -> None:
    impostor = OidcClient(oidc_settings(client_secret="not-the-secret"), http)
    login = new_login()
    code = await sign_in(impostor, login, "vera.viewer")

    with pytest.raises(OidcError) as raised:
        await impostor.exchange_code(code, login.verifier)
    assert "401" in raised.value.reason


# --- Refreshing ------------------------------------------------------------------------------


@pytest.fixture
def responder() -> Iterator[TemporaryUser]:
    with temporary_user("responder") as user:
        yield user


async def signed_in(oidc: OidcClient, username: str) -> tuple[SignedInUser, Tokens]:
    login = new_login()
    code = await sign_in(oidc, login, username)
    tokens = await oidc.exchange_code(code, login.verifier)
    return await oidc.verify(tokens, nonce=login.nonce), tokens


async def test_a_refresh_gives_new_tokens_for_the_same_user(
    oidc: OidcClient, responder: TemporaryUser
) -> None:
    user, tokens = await signed_in(oidc, responder.username)

    refreshed = await oidc.refresh(tokens.refresh_token)

    assert refreshed.access_token != tokens.access_token
    assert refreshed.refresh_token != tokens.refresh_token
    assert await oidc.verify_refreshed(refreshed, subject=user.subject) == user


async def test_a_role_removed_in_keycloak_is_gone_after_the_next_refresh(
    oidc: OidcClient, responder: TemporaryUser
) -> None:
    user, tokens = await signed_in(oidc, responder.username)
    assert user.roles == frozenset({"responder"})

    responder.revoke("responder")

    refreshed = await oidc.refresh(tokens.refresh_token)
    now = await oidc.verify_refreshed(refreshed, subject=user.subject)
    assert now.roles == frozenset()
    assert now.teams == frozenset({"storefront"})  # only the role was removed


async def test_a_disabled_user_cannot_refresh(oidc: OidcClient, responder: TemporaryUser) -> None:
    _, tokens = await signed_in(oidc, responder.username)

    responder.disable()

    with pytest.raises(RefreshRefusedError):
        await oidc.refresh(tokens.refresh_token)


async def test_a_refresh_token_works_only_once(oidc: OidcClient, responder: TemporaryUser) -> None:
    # Why RemitOps refreshes under a lock.
    _, tokens = await signed_in(oidc, responder.username)
    await oidc.refresh(tokens.refresh_token)

    with pytest.raises(RefreshRefusedError):
        await oidc.refresh(tokens.refresh_token)
