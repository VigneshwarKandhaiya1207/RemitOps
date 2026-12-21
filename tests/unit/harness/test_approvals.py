"""Who may approve an action: the right role, for this risk, on this service, and never your own.

The expected answers are written out in full, as in test_decisions.py.
"""

from typing import Any, get_args

import pytest

from remitops.harness.decisions import Grant, Proposal, can_approve, effective
from remitops.harness.policy import Risk
from remitops.identity.principal import Principal
from tests.unit.harness.test_decisions import CAPABILITIES, POLICY

OWN, OTHER = "storefront", "payments"  # the teams that own the services


def grant(*roles: str, agent: Any = None, teams: frozenset[str] = frozenset({OWN})) -> Grant:
    person = Principal(subject="approver", roles=frozenset(roles), teams=teams, session_id="s")
    return effective(person, agent, POLICY)


def proposal(risk: Any = "low", owner_team: str = OWN, proposed_by: str = "someone") -> Proposal:
    return Proposal(risk=risk, owner_team=owner_team, proposed_by=proposed_by)


# --- The table -------------------------------------------------------------------------------

MAY_APPROVE = {
    "viewer": set(),
    "responder": set(),
    "service_owner": {("low", OWN), ("medium", OWN)},
    "change_approver": {
        ("low", OWN),
        ("medium", OWN),
        ("high", OWN),
        ("low", OTHER),
        ("medium", OTHER),
        ("high", OTHER),
    },
    "auditor": set(),
    "admin": set(),
}


@pytest.mark.parametrize("owner_team", [OWN, OTHER], ids=["own-service", "other-service"])
@pytest.mark.parametrize("risk", get_args(Risk))
@pytest.mark.parametrize("role", CAPABILITIES)
def test_every_role_against_every_risk(role: str, risk: Risk, owner_team: str) -> None:
    decision = can_approve(grant(role), proposal(risk, owner_team))

    assert decision.allowed is ((risk, owner_team) in MAY_APPROVE[role])


# --- Separation of duties --------------------------------------------------------------------


@pytest.mark.parametrize("risk", get_args(Risk))
def test_nobody_approves_their_own_proposal(risk: Risk) -> None:
    # Whatever their roles: together these two may propose and approve every risk.
    both = grant("service_owner", "change_approver")

    decision = can_approve(both, proposal(risk, proposed_by="approver"))

    assert (decision.allowed, decision.reason) == (False, "own_proposal")


def test_a_proposal_made_through_an_agent_is_the_persons_own() -> None:
    # Otherwise someone could let the agent propose, and then approve it themselves.
    through_agent = grant("service_owner", agent="workflow")

    decision = can_approve(grant("service_owner"), proposal(proposed_by=through_agent.subject))

    assert decision.reason == "own_proposal"


def test_the_own_proposal_check_comes_before_the_policy() -> None:
    assert can_approve(grant("viewer"), proposal(proposed_by="approver")).reason == "own_proposal"


def test_a_proposal_without_a_proposer_cannot_be_approved() -> None:
    # Nobody could tell whether the approver proposed it.
    decision = can_approve(grant("change_approver"), proposal(proposed_by=""))

    assert (decision.allowed, decision.reason) == (False, "unknown_proposer")


# --- Agents and admins -----------------------------------------------------------------------


@pytest.mark.parametrize("agent", ["chat", "workflow"])
@pytest.mark.parametrize("role", ["service_owner", "change_approver"])
def test_no_approval_goes_through_an_agent(role: str, agent: str) -> None:
    assert not can_approve(grant(role, agent=agent), proposal())


def test_an_admin_who_is_also_an_approver_approves_nothing() -> None:
    assert not can_approve(grant("admin", "change_approver"), proposal())


# --- Unclear cases are refused ---------------------------------------------------------------


def test_a_service_without_an_owner_belongs_to_nobody() -> None:
    # Also if the person's token carries an empty team name.
    nameless = grant("service_owner", teams=frozenset({""}))

    assert not can_approve(nameless, proposal(owner_team=""))


def test_an_unknown_risk_cannot_be_approved() -> None:
    assert not can_approve(grant("change_approver"), proposal("critical"))


# --- The answer ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "risk", "owner_team", "reason"),
    [
        ("change_approver", "high", OTHER, "granted"),
        ("viewer", "low", OWN, "not_granted"),
        ("service_owner", "high", OWN, "not_granted"),
        ("service_owner", "low", OTHER, "not_your_service"),
    ],
)
def test_the_answer_says_why(role: str, risk: Risk, owner_team: str, reason: str) -> None:
    decision = can_approve(grant(role), proposal(risk, owner_team))

    assert decision.reason == reason
    assert decision.policy_version == POLICY.version
