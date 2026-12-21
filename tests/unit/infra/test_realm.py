"""The Keycloak realm file, checked as data: every security setting the requirements fix.

Keycloak imports infra/keycloak/realm-remitops.json at start-up, so this file is the identity
provider's configuration. These tests make weakening it (a new login flow, a longer token, a
committed secret) a failing build rather than a quiet change.
"""

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest

REALM_FILE = Path(__file__).resolve().parents[3] / "infra" / "keycloak" / "realm-remitops.json"

ROLES = {"viewer", "responder", "service_owner", "change_approver", "auditor", "admin"}
TEAMS = {"payments", "storefront", "platform"}
BFF = "remitops-bff"
SERVICE_CLIENTS = ("remitops-simulator", "remitops-worker")
APP_ORIGIN = "https://remitops.localhost"
# A Keycloak import placeholder, filled from an environment variable: ${REMITOPS_...}
PLACEHOLDER = re.compile(r"^\$\{REMITOPS_[A-Z0-9_]+\}$")


@cache
def realm() -> dict[str, Any]:
    with REALM_FILE.open(encoding="utf-8") as file:
        data: dict[str, Any] = json.load(file)
    return data


def client(client_id: str) -> dict[str, Any]:
    matches = [c for c in realm()["clients"] if c["clientId"] == client_id]
    assert len(matches) == 1, f"expected exactly one client {client_id!r}"
    return matches[0]


def demo_users() -> list[dict[str, Any]]:
    return [u for u in realm()["users"] if "serviceAccountClientId" not in u]


# --- Realm -----------------------------------------------------------------------------------


def test_realm_is_named_and_enabled() -> None:
    assert realm()["realm"] == "remitops"
    assert realm()["enabled"] is True


def test_self_registration_is_off() -> None:
    assert realm().get("registrationAllowed", False) is False


def test_tls_is_never_switched_off() -> None:
    # "external": TLS required except from localhost and private networks; "none" is refused.
    assert realm()["sslRequired"] in {"external", "all"}


# --- Token and session lifetimes (AUTH-5, AUTH-6) -----------------------------------------


def test_access_tokens_live_five_minutes() -> None:
    assert realm()["accessTokenLifespan"] == 300


def test_sessions_end_after_30_idle_minutes_and_8_hours() -> None:
    assert realm()["ssoSessionIdleTimeout"] == 30 * 60
    assert realm()["ssoSessionMaxLifespan"] == 8 * 60 * 60


def test_refresh_tokens_rotate_and_cannot_be_reused() -> None:
    assert realm()["revokeRefreshToken"] is True
    assert realm()["refreshTokenMaxReuse"] == 0


# --- Local accounts: password policy and brute-force protection ---------------------------


def test_password_policy_requires_length_history_and_no_username() -> None:
    rules = dict(
        re.fullmatch(r"(\w+)(?:\((.*)\))?", rule.strip()).groups()
        for rule in realm()["passwordPolicy"].split(" and ")
    )
    assert int(rules["length"]) >= 12
    assert int(rules["passwordHistory"]) >= 3
    assert "notUsername" in rules
    assert "notEmail" in rules


def test_brute_force_protection_locks_out_repeated_failures() -> None:
    assert realm()["bruteForceProtected"] is True
    assert realm()["failureFactor"] <= 5
    # Temporary lockouts: a permanent one would let anyone lock a known username out for good.
    assert realm()["permanentLockout"] is False


# --- Roles and teams -----------------------------------------------------------------------


def test_realm_defines_exactly_the_six_roles() -> None:
    assert {role["name"] for role in realm()["roles"]["realm"]} == ROLES


def test_no_role_is_granted_by_default() -> None:
    default_role = realm().get("defaultRole", {})
    composites = set(default_role.get("composites", {}).get("realm", []))
    assert composites.isdisjoint(ROLES)


def test_teams_are_groups() -> None:
    assert {group["name"] for group in realm()["groups"]} == TEAMS


# --- Clients (AUTH-2, AUTH-8) --------------------------------------------------------------


def test_bff_uses_only_the_authorization_code_flow_with_pkce() -> None:
    bff = client(BFF)
    assert bff["publicClient"] is False
    assert bff["standardFlowEnabled"] is True
    assert bff["attributes"]["pkce.code.challenge.method"] == "S256"
    assert bff["implicitFlowEnabled"] is False
    assert bff["directAccessGrantsEnabled"] is False
    assert bff["serviceAccountsEnabled"] is False


def test_bff_redirects_only_to_its_https_callback() -> None:
    # Exactly one URI, over HTTPS, no wildcard: a code can only ever be sent to the app.
    assert client(BFF)["redirectUris"] == [f"{APP_ORIGIN}/auth/callback"]


def test_bff_logout_returns_only_to_the_app() -> None:
    assert client(BFF)["attributes"]["post.logout.redirect.uris"] == f"{APP_ORIGIN}/"


def test_keycloak_tells_the_api_when_a_session_ends() -> None:
    attributes = client(BFF)["attributes"]
    # Inside Compose's network: the edge does not serve this path.
    assert attributes["backchannel.logout.url"] == "http://api:8000/auth/backchannel-logout"
    # Names the session, so only that one ends and not the user's other devices.
    assert attributes["backchannel.logout.session.required"] == "true"


def test_bff_tokens_carry_the_teams_claim() -> None:
    mappers = [
        m for m in client(BFF)["protocolMappers"] if m["config"].get("claim.name") == "teams"
    ]
    assert len(mappers) == 1
    config = mappers[0]["config"]
    assert mappers[0]["protocolMapper"] == "oidc-group-membership-mapper"
    assert config["full.path"] == "false"
    assert config["access.token.claim"] == "true"
    assert config["id.token.claim"] == "true"


def test_bff_cannot_request_offline_tokens() -> None:
    # An offline token outlives the session, which would bypass the 8-hour absolute timeout.
    bff = client(BFF)
    scopes = set(bff["defaultClientScopes"]) | set(bff["optionalClientScopes"])
    assert "offline_access" not in scopes


@pytest.mark.parametrize("client_id", SERVICE_CLIENTS)
def test_service_clients_use_only_client_credentials(client_id: str) -> None:
    service = client(client_id)
    assert service["publicClient"] is False
    assert service["serviceAccountsEnabled"] is True
    assert service["standardFlowEnabled"] is False
    assert service["implicitFlowEnabled"] is False
    assert service["directAccessGrantsEnabled"] is False


# --- Demo users ------------------------------------------------------------------------------


def test_every_demo_user_has_exactly_one_role() -> None:
    for user in demo_users():
        roles = set(user.get("realmRoles", [])) & ROLES
        assert len(roles) == 1, f"{user['username']} has roles {sorted(roles)}"


def test_every_role_has_a_demo_user() -> None:
    covered = {role for user in demo_users() for role in user.get("realmRoles", [])}
    assert ROLES <= covered


def test_responders_span_at_least_two_teams() -> None:
    teams = {
        group.strip("/")
        for user in demo_users()
        if "responder" in user.get("realmRoles", [])
        for group in user.get("groups", [])
    }
    assert len(teams & TEAMS) >= 2


def test_demo_users_are_enabled_with_verified_email() -> None:
    for user in demo_users():
        assert user["enabled"] is True
        assert user["emailVerified"] is True


# --- Secrets ---------------------------------------------------------------------------------


def test_client_secrets_are_placeholders() -> None:
    for client_id in (BFF, *SERVICE_CLIENTS):
        assert PLACEHOLDER.match(client(client_id)["secret"]), f"{client_id} has a literal secret"


def test_demo_passwords_are_placeholders_and_not_temporary() -> None:
    for user in demo_users():
        (credential,) = user["credentials"]
        assert credential["type"] == "password"
        assert PLACEHOLDER.match(credential["value"]), f"{user['username']} has a literal password"
        assert credential["temporary"] is False
