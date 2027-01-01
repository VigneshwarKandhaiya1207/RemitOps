"""The policy's schema: what may be written in policy.yaml, and what stops it from loading.

The policy decides what people and agents may do, so nothing in it is guessed or ignored. A typo
must not quietly grant less than intended, or more. Each test starts from a valid policy and
changes one thing.
"""

from typing import Any

import pytest
from pydantic import ValidationError

from remitops.harness.policy import Policy

READ = ["incident.read", "runbook.read", "telemetry.read"]


def valid() -> dict[str, Any]:
    """A complete, valid policy, as the YAML parser would return it."""
    return {
        "version": "2026-12-20.1",
        "roles": {
            "viewer": {"capabilities": ["incident.read", "runbook.read", "chat.use"]},
            "responder": {
                "capabilities": [*READ, "chat.use"],
                "propose": {"max_risk": "medium", "scope": "any_service"},
            },
            "service_owner": {
                "capabilities": [*READ, "chat.use"],
                "propose": {"max_risk": "high", "scope": "owned_services"},
                "approve": {"risks": ["low", "medium"], "scope": "owned_services"},
            },
            "change_approver": {
                "capabilities": [*READ, "chat.use"],
                "approve": {"risks": ["low", "medium", "high"], "scope": "any_service"},
            },
            "auditor": {"capabilities": [*READ, "chat.use", "audit.read"]},
            "admin": {"capabilities": ["audit.read", "admin.users", "admin.policy"]},
        },
        "agents": {
            "chat": {"capabilities": READ},
            "workflow": {"capabilities": READ, "propose": {"max_risk": "high"}},
        },
        "tools": {
            "search_logs": {"requires": "telemetry.read"},
            "propose_action": {"requires": "propose"},
        },
        "actions": {
            "restart_service": {"risk": "low", "params": {"replicas_affected": {"max": 1}}},
            "scale_service": {"risk": "medium", "params": {"delta": {"min": -2, "max": 3}}},
            "rollback_deployment": {"risk": "high"},
        },
        "autonomy": {"dev": "low", "staging": "low", "prod": "none"},
        "invariants": {"separation_of_duties": True, "admin_never_operates": True},
    }


def parent_of(policy: dict[str, Any], path: str) -> tuple[dict[str, Any], str]:
    *parents, last = path.split("/")
    for name in parents:
        policy = policy[name]
    return policy, last


def changed(path: str, value: object) -> dict[str, Any]:
    policy = valid()
    parent, name = parent_of(policy, path)
    parent[name] = value
    return policy


def without(path: str) -> dict[str, Any]:
    policy = valid()
    parent, name = parent_of(policy, path)
    del parent[name]
    return policy


# --- Accepted --------------------------------------------------------------------------------


def test_a_valid_policy_is_accepted() -> None:
    policy = Policy.model_validate(valid())

    assert policy.version == "2026-12-20.1"
    viewer, owner = policy.roles["viewer"], policy.roles["service_owner"]
    assert viewer.capabilities == {"incident.read", "runbook.read", "chat.use"}
    assert viewer.propose is None  # not written, so not granted
    assert viewer.approve is None
    assert owner.approve is not None
    assert owner.approve.risks == {"low", "medium"}
    assert owner.approve.scope == "owned_services"
    assert policy.actions["scale_service"].params["delta"].min == -2
    assert policy.autonomy.prod == "none"


def test_a_loaded_policy_cannot_be_changed() -> None:
    policy = Policy.model_validate(valid())

    with pytest.raises(ValidationError):
        policy.roles["viewer"].capabilities = frozenset({"admin.policy"})  # type: ignore[misc]


# --- Refused: unknown or wrong values --------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param("rules", {}, id="unknown-section"),
        pytest.param("version", 2026.1, id="version-is-a-number"),
        pytest.param("version", "", id="empty-version"),
        pytest.param("roles/superuser", {"capabilities": []}, id="unknown-role"),
        pytest.param("roles/viewer/aprove", {}, id="misspelled-field"),
        pytest.param("roles/viewer/capabilities", ["incident.reed"], id="misspelled-capability"),
        pytest.param("roles/viewer/capabilities", ["*"], id="wildcard"),
        pytest.param("roles/responder/propose/max_risk", "extreme", id="unknown-risk"),
        pytest.param("roles/responder/propose/scope", "everything", id="unknown-scope"),
        pytest.param("roles/change_approver/approve/risks", [], id="approves-nothing"),
        pytest.param("agents/helper", {"capabilities": []}, id="unknown-agent"),
        pytest.param("tools/search_logs/requires", "telemetry", id="tool-needs-unknown"),
        pytest.param("actions/restart_service/risk", "none", id="action-without-risk"),
        pytest.param(
            "actions/scale_service/params/delta", {"min": 3, "max": -2}, id="limits-reversed"
        ),
        pytest.param("actions/scale_service/params/delta", {}, id="limits-missing"),
        pytest.param("actions/scale_service/params/delta", {"max": "3"}, id="limit-is-text"),
        pytest.param("actions/scale_service/params/delta", {"max": True}, id="limit-is-true"),
        pytest.param("autonomy/qa", "low", id="unknown-environment"),
    ],
)
def test_unknown_or_wrong_values_are_refused(path: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Policy.model_validate(changed(path, value))


# --- Refused: rules no policy may break ------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "value"),
    [
        pytest.param("roles/admin/capabilities", ["incident.read"], id="admin-reads-incidents"),
        pytest.param(
            "roles/admin/propose", {"max_risk": "low", "scope": "any_service"}, id="admin-proposes"
        ),
        pytest.param(
            "roles/admin/approve", {"risks": ["low"], "scope": "any_service"}, id="admin-approves"
        ),
        pytest.param("roles/auditor/capabilities", ["admin.users"], id="another-role-administers"),
        pytest.param(
            "roles/responder/capabilities", ["admin.workers"], id="another-role-watches-workers"
        ),
        pytest.param(
            "roles/auditor/capabilities", ["admin.metrics"], id="another-role-watches-metrics"
        ),
        pytest.param("agents/chat/capabilities", ["admin.metrics"], id="agent-watches-metrics"),
        pytest.param("agents/chat/capabilities", ["admin.policy"], id="agent-administers"),
        pytest.param("agents/workflow/approve", {"risks": ["low"]}, id="agent-approves"),
        pytest.param("autonomy/dev", "medium", id="medium-risk-runs-alone"),
        pytest.param("invariants/separation_of_duties", False, id="own-approval-allowed"),
        pytest.param("invariants/admin_never_operates", False, id="admin-operates"),
    ],
)
def test_rules_no_policy_may_break(path: str, value: object) -> None:
    with pytest.raises(ValidationError):
        Policy.model_validate(changed(path, value))


# --- Refused: something is missing -----------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "version",
        "roles/viewer",
        "roles/viewer/capabilities",
        "roles/service_owner/propose/scope",  # never assumed: the wide scope must be written out
        "agents/chat",
        "tools",
        "actions",
        "actions/restart_service/risk",
        "autonomy/prod",
        "invariants",
    ],
)
def test_nothing_is_assumed_when_it_is_missing(path: str) -> None:
    with pytest.raises(ValidationError):
        Policy.model_validate(without(path))


def test_the_error_says_where_the_mistake_is() -> None:
    with pytest.raises(ValidationError) as raised:
        Policy.model_validate(changed("roles/viewer/capabilities", ["incident.reed"]))

    assert "roles.viewer.capabilities" in str(raised.value)
