"""The rules that must never break, attacked with random policies and people.

The policies are built without the schema's cross-checks, so many should not exist: an admin who
approves, a viewer who manages users. No rule here may depend on the policy being sensible.
Hypothesis looks for a counterexample and, if it finds one, reduces it to the smallest.
"""

from typing import get_args

from hypothesis import HealthCheck, find, given, settings
from hypothesis import strategies as st

from remitops.harness.decisions import Proposal, can_approve, effective
from remitops.harness.policy import (
    Agent,
    AgentKind,
    AgentPropose,
    Approve,
    Capability,
    Policy,
    Propose,
    Risk,
    Role,
    Scope,
)
from remitops.identity.principal import Principal
from remitops.identity.tokens import ROLES

# No time limit per case: a busy computer is not a counterexample.
thorough = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])

capabilities = st.frozensets(st.sampled_from(get_args(Capability)))
risks = st.sampled_from(get_args(Risk))
scopes = st.sampled_from(get_args(Scope))
roles = st.builds(
    Role,
    capabilities=capabilities,
    propose=st.none() | st.builds(Propose, max_risk=risks, scope=scopes),
    approve=st.none() | st.builds(Approve, risks=st.frozensets(risks, min_size=1), scope=scopes),
)
agent_limits = st.builds(
    Agent,
    capabilities=capabilities,
    propose=st.none() | st.builds(AgentPropose, max_risk=risks),
)
policies = st.builds(
    lambda by_role, by_agent: Policy.model_construct(
        version="random", roles=by_role, agents=by_agent
    ),
    st.fixed_dictionaries({name: roles for name in sorted(ROLES)}),
    st.fixed_dictionaries({kind: agent_limits for kind in get_args(AgentKind)}),
)

PEOPLE, TEAMS = ["ann", "ben"], ["payments", "storefront"]
people = st.builds(
    Principal,
    subject=st.sampled_from(PEOPLE),
    roles=st.frozensets(st.sampled_from([*sorted(ROLES), "superuser"])),
    teams=st.frozensets(st.sampled_from(TEAMS)),
    session_id=st.just("s"),
)
agents = st.none() | st.sampled_from(get_args(AgentKind))
proposals = st.builds(
    Proposal,
    risk=risks,
    owner_team=st.sampled_from([*TEAMS, ""]),
    proposed_by=st.sampled_from([*PEOPLE, ""]),
)


def with_roles(person: Principal, names: frozenset[str]) -> Principal:
    return Principal(person.subject, names, person.teams, person.session_id)


def test_the_random_policies_include_ones_that_should_not_exist() -> None:
    # Otherwise the tests below would prove little.
    find(policies, lambda policy: policy.roles["admin"].approve is not None)
    find(policies, lambda policy: "admin.users" in policy.roles["viewer"].capabilities)


# --- INV-1: nobody approves their own proposal -----------------------------------------------


@thorough
@given(people, agents, policies, proposals)
def test_nobody_ever_approves_their_own_proposal(
    person: Principal, agent: AgentKind | None, policy: Policy, proposal: Proposal
) -> None:
    decision = can_approve(effective(person, agent, policy), proposal)

    if decision:
        assert proposal.proposed_by not in (person.subject, "")


# --- INV-2: admin manages, never operates ----------------------------------------------------


@thorough
@given(people, agents, policies, proposals)
def test_an_admin_never_operates(
    person: Principal, agent: AgentKind | None, policy: Policy, proposal: Proposal
) -> None:
    grant = effective(with_roles(person, person.roles | {"admin"}), agent, policy)

    assert grant.capabilities <= {
        "audit.read",
        "admin.users",
        "admin.policy",
        "admin.workers",
        "admin.metrics",
    }
    assert not grant.propose
    assert not can_approve(grant, proposal)


@thorough
@given(people, agents, policies)
def test_nobody_else_ever_manages(
    person: Principal, agent: AgentKind | None, policy: Policy
) -> None:
    grant = effective(with_roles(person, person.roles - {"admin"}), agent, policy)

    assert not grant.capabilities & {
        "admin.users",
        "admin.policy",
        "admin.workers",
        "admin.metrics",
    }


# --- Agents only take away -------------------------------------------------------------------


@thorough
@given(people, st.sampled_from(get_args(AgentKind)), policies)
def test_an_agent_never_adds_anything(person: Principal, agent: AgentKind, policy: Policy) -> None:
    alone, through_agent = effective(person, None, policy), effective(person, agent, policy)

    assert through_agent.capabilities <= alone.capabilities
    assert through_agent.propose <= alone.propose
    assert not through_agent.approve


# --- Roles add up, and nothing more ----------------------------------------------------------


@thorough
@given(people, policies, proposals)
def test_several_roles_allow_exactly_what_one_of_them_allows(
    person: Principal, policy: Policy, proposal: Proposal
) -> None:
    person = with_roles(person, person.roles - {"admin"})
    together = effective(person, None, policy)
    alone = [effective(with_roles(person, frozenset({n})), None, policy) for n in person.roles]

    assert together.capabilities == frozenset().union(*(g.capabilities for g in alone))
    assert together.propose == frozenset().union(*(g.propose for g in alone))
    assert bool(can_approve(together, proposal)) == any(can_approve(g, proposal) for g in alone)


@thorough
@given(people, agents, policies)
def test_an_unknown_role_changes_nothing(
    person: Principal, agent: AgentKind | None, policy: Policy
) -> None:
    known = with_roles(person, person.roles - {"superuser"})
    unknown = with_roles(person, person.roles | {"superuser"})

    assert effective(unknown, agent, policy) == effective(known, agent, policy)
