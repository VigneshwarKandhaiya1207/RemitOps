"""The real policy/policy.yaml, pinned permission by permission.

These tables repeat the file on purpose. Changing a permission then takes two deliberate edits,
and a reviewer sees it as a failing or changed test, not only as one word in a YAML file.
"""

from functools import cache
from pathlib import Path

import pytest

from remitops.harness.policy import AgentPropose, Approve, Limits, Policy, Propose, Role
from remitops.harness.policy_file import load_policy

POLICY = Path(__file__).resolve().parents[3] / "policy" / "policy.yaml"

LOOK = {"incident.read", "runbook.read", "chat.use"}
INVESTIGATE = LOOK | {"telemetry.read"}


@cache
def policy() -> Policy:
    return load_policy(POLICY).policy


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("viewer", Role(capabilities=LOOK)),
        (
            "responder",
            Role(
                capabilities=INVESTIGATE,
                propose=Propose(max_risk="medium", scope="any_service"),
            ),
        ),
        (
            "service_owner",
            Role(
                capabilities=INVESTIGATE,
                propose=Propose(max_risk="high", scope="owned_services"),
                approve=Approve(risks={"low", "medium"}, scope="owned_services"),
            ),
        ),
        (
            "change_approver",
            Role(
                capabilities=INVESTIGATE,
                approve=Approve(risks={"low", "medium", "high"}, scope="any_service"),
            ),
        ),
        ("auditor", Role(capabilities=INVESTIGATE | {"audit.read"})),
        (
            "admin",
            Role(
                capabilities={
                    "audit.read",
                    "admin.users",
                    "admin.policy",
                    "admin.workers",
                    "admin.metrics",
                }
            ),
        ),
    ],
)
def test_what_each_role_may_do(role: str, expected: Role) -> None:
    assert policy().roles[role] == expected


@pytest.mark.parametrize(
    ("agent", "propose"), [("chat", None), ("workflow", AgentPropose(max_risk="high"))]
)
def test_what_each_agent_may_do_at_most(agent: str, propose: AgentPropose | None) -> None:
    ceiling = policy().agents[agent]

    assert ceiling.capabilities == {"incident.read", "runbook.read", "telemetry.read"}
    assert ceiling.propose == propose


def test_what_each_tool_requires() -> None:
    assert {name: tool.requires for name, tool in policy().tools.items()} == {
        "search_runbooks": "runbook.read",
        "get_incident": "incident.read",
        "query_metrics": "telemetry.read",
        "search_logs": "telemetry.read",
        "get_topology": "telemetry.read",
        "list_recent_changes": "telemetry.read",
        "propose_action": "propose",
    }


def test_how_risky_each_action_is_and_its_limits() -> None:
    actions = policy().actions

    assert {name: action.risk for name, action in actions.items()} == {
        "restart_service": "low",
        "scale_service": "medium",
        "toggle_feature_flag": "medium",
        "rollback_deployment": "high",
    }
    assert {name: action.params for name, action in actions.items() if action.params} == {
        "restart_service": {"replicas_affected": Limits(max=1)},
        "scale_service": {"delta": Limits(min=-2, max=3)},
    }


def test_nothing_runs_alone_in_production() -> None:
    autonomy = policy().autonomy

    assert (autonomy.dev, autonomy.staging, autonomy.prod) == ("low", "low", "none")
