"""infra/compose.yaml, checked as data: which service holds which sign-in secret.

The values that have to agree across files (the issuer, the redirect URI, the client secret) are
compared here, because a mismatch only shows up as a login that fails.
"""

import json
from functools import cache
from pathlib import Path
from typing import Any

import yaml

INFRA_DIR = Path(__file__).resolve().parents[3] / "infra"


@cache
def services() -> dict[str, Any]:
    with (INFRA_DIR / "compose.yaml").open(encoding="utf-8") as file:
        data: dict[str, Any] = yaml.safe_load(file)["services"]
    return data


def environment(service: str) -> dict[str, str]:
    values: dict[str, str] = services()[service].get("environment", {})
    return values


def test_only_the_api_holds_the_sign_in_secrets() -> None:
    holders = {
        service
        for service in services()
        for name in environment(service)
        if name.startswith(("REMITOPS_SESSION__", "REMITOPS_OIDC__"))
    }

    assert holders == {"api"}


def test_the_api_and_keycloak_share_one_client_secret() -> None:
    secret = environment("api")["REMITOPS_OIDC__CLIENT_SECRET"]

    assert secret == environment("keycloak")["REMITOPS_KEYCLOAK_BFF_SECRET"]
    assert secret.startswith("${REMITOPS_KEYCLOAK_BFF_SECRET:?")  # required, never a literal


def test_the_issuer_is_keycloaks_public_address() -> None:
    public = environment("keycloak")["KC_HOSTNAME"]

    assert environment("api")["REMITOPS_OIDC__ISSUER"] == f"{public}/realms/remitops"


def test_the_api_reaches_keycloak_inside_the_docker_network() -> None:
    internal = environment("api")["REMITOPS_OIDC__INTERNAL_URL"]

    assert internal == "http://keycloak:8080/realms/remitops"


def test_the_redirect_uri_is_the_one_keycloak_allows() -> None:
    realm = json.loads((INFRA_DIR / "keycloak" / "realm-remitops.json").read_text("utf-8"))
    bff = next(client for client in realm["clients"] if client["clientId"] == "remitops-bff")

    assert [environment("api")["REMITOPS_OIDC__REDIRECT_URI"]] == bff["redirectUris"]
