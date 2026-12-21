"""Decides what a person may do, alone or through an agent.

Pure functions of who is asking and the policy: no database, no network, no model. Every check in
RemitOps (routes, tools, approvals) asks here, so they cannot disagree.

Three rules hold whatever the policy says, even one that its schema should have refused:

    admin manages, never operates    also when the same person has another role
    an agent only ever takes away    it never approves, never manages, and adds nothing
    nobody approves their own        also when an agent made the proposal for them
"""

from dataclasses import dataclass
from typing import Literal

from remitops.harness.policy import (
    ADMIN,
    ADMIN_MAY,
    MANAGING,
    AgentKind,
    Capability,
    Policy,
    Risk,
    Scope,
)
from remitops.identity.principal import Principal

RISKS: tuple[Risk, ...] = ("low", "medium", "high")  # in rising order

# A risk and the services it applies to. The two stay together: with several roles, the highest
# risk and the widest scope may come from different ones.
type Allowance = tuple[Risk, Scope]

type Reason = Literal[
    "granted", "not_granted", "not_your_service", "own_proposal", "unknown_proposer"
]


@dataclass(frozen=True)
class Grant:
    """Everything a person may do under one policy version, alone or through one agent."""

    subject: str
    teams: frozenset[str]
    capabilities: frozenset[Capability]
    propose: frozenset[Allowance]
    approve: frozenset[Allowance]
    policy_version: str


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: Reason
    policy_version: str

    def __bool__(self) -> bool:
        """So that ``if can(...)`` means what it says; any other object would always be true."""
        return self.allowed


@dataclass(frozen=True)
class Proposal:
    """What an approval depends on. The caller takes these from the database, never a model."""

    risk: Risk
    owner_team: str  # the team that owns the service
    proposed_by: str  # a person's subject, also when an agent made the proposal for them


def effective(principal: Principal, agent: AgentKind | None, policy: Policy) -> Grant:
    """What this person may do; with an agent, only what the agent may do as well."""
    roles = [policy.roles[name] for name in principal.roles if name in policy.roles]
    capabilities = frozenset(c for role in roles for c in role.capabilities)
    propose = frozenset(
        (risk, role.propose.scope)
        for role in roles
        if role.propose
        for risk in _up_to(role.propose.max_risk)
    )
    approve = frozenset(
        (risk, role.approve.scope) for role in roles if role.approve for risk in role.approve.risks
    )

    if ADMIN in principal.roles:
        capabilities &= ADMIN_MAY
        propose = approve = frozenset()
    else:
        capabilities -= MANAGING

    if agent is not None:
        ceiling = policy.agents[agent]
        capabilities &= ceiling.capabilities - MANAGING
        risks = _up_to(ceiling.propose.max_risk) if ceiling.propose else ()
        propose = frozenset((risk, scope) for risk, scope in propose if risk in risks)
        approve = frozenset()

    return Grant(
        subject=principal.subject,
        teams=principal.teams,
        capabilities=capabilities,
        propose=propose,
        approve=approve,
        policy_version=policy.version,
    )


def can(grant: Grant, capability: Capability) -> Decision:
    allowed = capability in grant.capabilities
    return Decision(allowed, "granted" if allowed else "not_granted", grant.policy_version)


def can_approve(grant: Grant, proposal: Proposal) -> Decision:
    """May this person approve this proposal? Separation of duties comes before the policy."""
    reason = _approval(grant, proposal)
    return Decision(reason == "granted", reason, grant.policy_version)


def _approval(grant: Grant, proposal: Proposal) -> Reason:
    if not proposal.proposed_by:
        return "unknown_proposer"
    if proposal.proposed_by == grant.subject:
        return "own_proposal"
    if (proposal.risk, "any_service") in grant.approve:
        return "granted"
    if (proposal.risk, "owned_services") in grant.approve:
        return "granted" if _owns(grant, proposal.owner_team) else "not_your_service"
    return "not_granted"


def _owns(grant: Grant, team: str) -> bool:
    return bool(team) and team in grant.teams


def _up_to(highest: Risk) -> tuple[Risk, ...]:
    return RISKS[: RISKS.index(highest) + 1]
