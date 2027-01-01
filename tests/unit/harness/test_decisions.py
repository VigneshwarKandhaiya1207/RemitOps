"""What a person may do, alone and through an agent, with the real policy.

The expected answers are written out in full instead of being read from the policy: a test that
calculates its expectation the way the code does would repeat the code's mistakes.
"""

from pathlib import Path
from typing import Any, get_args

import pytest

from remitops.harness.decisions import Grant, can, effective
from remitops.harness.policy import Capability, Policy
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal

POLICY = load_policy(Path(__file__).resolve().parents[3] / "policy" / "policy.yaml").policy

LOOK = {"incident.read", "runbook.read"}
INVESTIGATE = LOOK | {"telemetry.read"}
CAPABILITIES = {
    "viewer": LOOK | {"chat.use"},
    "responder": INVESTIGATE | {"chat.use"},
    "service_owner": INVESTIGATE | {"chat.use"},
    "change_approver": INVESTIGATE | {"chat.use"},
    "auditor": INVESTIGATE | {"chat.use", "audit.read"},
    "admin": {"audit.read", "admin.users", "admin.policy", "admin.workers", "admin.metrics"},
}
ANY, OWNED = "any_service", "owned_services"


def person(*roles: str) -> Principal:
    return Principal(
        subject="user-1", roles=frozenset(roles), teams=frozenset({"storefront"}), session_id="s"
    )


def grant(*roles: str, agent: Any = None, policy: Policy = POLICY) -> Grant:
    return effective(person(*roles), agent, policy)


# --- A person, without an agent --------------------------------------------------------------


@pytest.mark.parametrize("capability", get_args(Capability))
@pytest.mark.parametrize("role", CAPABILITIES)
def test_every_role_against_every_capability(role: str, capability: Capability) -> None:
    decision = can(grant(role), capability)

    assert decision.allowed is (capability in CAPABILITIES[role])


@pytest.mark.parametrize(
    ("role", "propose", "approve"),
    [
        ("viewer", set(), set()),
        ("responder", {("low", ANY), ("medium", ANY)}, set()),
        (
            "service_owner",
            {("low", OWNED), ("medium", OWNED), ("high", OWNED)},
            {("low", OWNED), ("medium", OWNED)},
        ),
        ("change_approver", set(), {("low", ANY), ("medium", ANY), ("high", ANY)}),
        ("auditor", set(), set()),
        ("admin", set(), set()),
    ],
)
def test_what_each_role_may_propose_and_approve(
    role: str, propose: set[tuple[str, str]], approve: set[tuple[str, str]]
) -> None:
    assert grant(role).propose == propose
    assert grant(role).approve == approve


# --- Several roles ---------------------------------------------------------------------------


def test_roles_add_up() -> None:
    assert grant("viewer", "auditor").capabilities == CAPABILITIES["auditor"]


def test_risk_and_scope_stay_together_when_roles_add_up() -> None:
    # The highest risk with the widest scope would allow high risk on any service, which
    # neither role allows.
    both = grant("responder", "service_owner")

    assert ("medium", ANY) in both.propose
    assert ("high", OWNED) in both.propose
    assert ("high", ANY) not in both.propose


@pytest.mark.parametrize("other", sorted(CAPABILITIES.keys() - {"admin"}))
def test_an_admin_with_another_role_still_never_operates(other: str) -> None:
    both = grant("admin", other)

    assert both.capabilities == CAPABILITIES["admin"]
    assert both.propose == set()
    assert both.approve == set()


@pytest.mark.parametrize("roles", [(), ("superuser",)], ids=["no-role", "unknown-role"])
def test_without_a_known_role_nothing_is_allowed(roles: tuple[str, ...]) -> None:
    nothing = grant(*roles)

    assert nothing.capabilities == set()
    assert nothing.propose == set()
    assert nothing.approve == set()


# --- A person using an agent -----------------------------------------------------------------


@pytest.mark.parametrize("agent", ["chat", "workflow"])
@pytest.mark.parametrize(
    ("role", "capabilities", "workflow_proposes"),
    [
        ("viewer", LOOK, set()),
        ("responder", INVESTIGATE, {("low", ANY), ("medium", ANY)}),
        ("service_owner", INVESTIGATE, {("low", OWNED), ("medium", OWNED), ("high", OWNED)}),
        ("change_approver", INVESTIGATE, set()),
        ("auditor", INVESTIGATE, set()),
        ("admin", set(), set()),
    ],
)
def test_an_agent_gets_only_what_both_may_do(
    agent: str, role: str, capabilities: set[str], workflow_proposes: set[tuple[str, str]]
) -> None:
    together = grant(role, agent=agent)

    assert together.capabilities == capabilities
    assert together.propose == (workflow_proposes if agent == "workflow" else set())
    assert together.approve == set()  # whoever it works for


def test_an_agents_risk_limit_applies_to_its_user() -> None:
    workflow = POLICY.agents["workflow"]
    assert workflow.propose is not None
    careful = workflow.model_copy(
        update={"propose": workflow.propose.model_copy(update={"max_risk": "low"})}
    )
    policy = POLICY.model_copy(update={"agents": POLICY.agents | {"workflow": careful}})

    assert grant("service_owner", agent="workflow", policy=policy).propose == {("low", OWNED)}


# --- Rules that hold even with a policy that should not exist --------------------------------
#
# The schema refuses these policies. The decisions do not rely on that: model_copy skips the
# schema here, as a bug in it would.


def with_role(name: str, **changes: Any) -> Policy:
    role = POLICY.roles[name].model_copy(update=changes)
    return POLICY.model_copy(update={"roles": POLICY.roles | {name: role}})


def test_admin_never_operates_even_if_the_policy_says_so() -> None:
    owner = POLICY.roles["service_owner"]
    policy = with_role(
        "admin",
        capabilities=frozenset({"incident.read", "admin.users"}),
        propose=owner.propose,
        approve=owner.approve,
    )

    admin = grant("admin", policy=policy)

    assert admin.capabilities == {"admin.users"}
    assert admin.propose == set()
    assert admin.approve == set()


def test_only_admin_manages_even_if_the_policy_says_otherwise() -> None:
    policy = with_role("responder", capabilities=frozenset({"incident.read", "admin.users"}))

    assert grant("responder", policy=policy).capabilities == {"incident.read"}


def test_an_agent_never_manages_even_if_the_policy_says_so() -> None:
    chat = POLICY.agents["chat"].model_copy(
        update={"capabilities": frozenset({"admin.users", "audit.read"})}
    )
    policy = POLICY.model_copy(update={"agents": POLICY.agents | {"chat": chat}})

    assert grant("admin", agent="chat", policy=policy).capabilities == {"audit.read"}


# --- The decision itself ---------------------------------------------------------------------


def test_a_decision_says_why_and_by_which_policy_version() -> None:
    yes, no = can(grant("viewer"), "incident.read"), can(grant("viewer"), "telemetry.read")

    assert (yes.allowed, yes.reason) == (True, "granted")
    assert (no.allowed, no.reason) == (False, "not_granted")
    assert yes.policy_version == no.policy_version == POLICY.version


def test_a_refusal_counts_as_false() -> None:
    # An object is true in Python unless it says otherwise: "if can(...)" would always pass.
    assert can(grant("viewer"), "incident.read")
    assert not can(grant("viewer"), "telemetry.read")


def test_a_capability_nobody_defined_is_refused() -> None:
    assert not can(grant("admin"), "incident.delete")  # type: ignore[arg-type]
