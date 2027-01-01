"""The policy: what each role and agent may do, which actions exist and how risky they are.

This is the schema of policy/policy.yaml. It is read by code and never by a model. Nothing in the
file is guessed or ignored: an unknown name, an unknown field or a missing part refuses the whole
policy. What is not written is not granted.

Some rules hold whatever the file says, and a policy that breaks one does not load:

    admin manages, never operates      it holds no permission on incidents, and only it manages
    agents never approve               an agent has no "approve" field at all
    only low risk runs unattended      autonomy is "none" or "low"
    separation of duties               cannot be switched off
"""

from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from remitops.identity.tokens import ROLES

Capability = Literal[
    "incident.read",
    "runbook.read",
    "chat.use",
    "telemetry.read",
    "audit.read",
    "admin.users",
    "admin.policy",
    "admin.workers",  # watching the background workers in Flower, read-only
    "admin.metrics",  # reading the dashboards in Grafana, as a Viewer
]
Risk = Literal["low", "medium", "high"]
Scope = Literal["any_service", "owned_services"]
AgentKind = Literal["chat", "workflow"]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]

ADMIN = "admin"
MANAGING: frozenset[Capability] = frozenset(
    {"admin.users", "admin.policy", "admin.workers", "admin.metrics"}
)
ADMIN_MAY: frozenset[Capability] = MANAGING | {"audit.read"}


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Propose(_Rule):
    max_risk: Risk
    scope: Scope


class Approve(_Rule):
    risks: Annotated[frozenset[Risk], Field(min_length=1)]
    scope: Scope


class Role(_Rule):
    capabilities: frozenset[Capability]
    propose: Propose | None = None
    approve: Approve | None = None


class AgentPropose(_Rule):
    """No scope: an agent acts for a user, within that user's scope."""

    max_risk: Risk


class Agent(_Rule):
    """An agent's ceiling. It never adds to what the user may do; it only limits it."""

    capabilities: frozenset[Capability]
    propose: AgentPropose | None = None


class Tool(_Rule):
    requires: Capability | Literal["propose"]


class Limits(_Rule):
    """The allowed range of an action's parameter, both ends included."""

    min: StrictInt | None = None
    max: StrictInt | None = None

    @model_validator(mode="after")
    def _is_a_range(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("a limit needs min, max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is greater than max")
        return self


class Action(_Rule):
    risk: Risk
    params: dict[Name, Limits] = Field(default_factory=dict)


class Autonomy(_Rule):
    """The highest risk that may run without a person, per environment."""

    dev: Literal["none", "low"]
    staging: Literal["none", "low"]
    prod: Literal["none", "low"]


class Invariants(_Rule):
    """Enforced in code whatever is written here. Listed so that readers of the file see them."""

    separation_of_duties: Literal[True]
    admin_never_operates: Literal[True]


class Policy(_Rule):
    version: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}\.\d+$")]  # a date and a counter
    roles: dict[str, Role]
    agents: dict[AgentKind, Agent]
    tools: dict[Name, Tool]
    actions: dict[Name, Action]
    autonomy: Autonomy
    invariants: Invariants

    @model_validator(mode="after")
    def _names_every_role_and_agent(self) -> Self:
        _exactly("roles", set(self.roles), ROLES)
        _exactly("agents", set(self.agents), frozenset(get_args(AgentKind)))
        return self

    @model_validator(mode="after")
    def _only_admin_manages_and_admin_never_operates(self) -> Self:
        admin = self.roles[ADMIN]
        if admin.propose or admin.approve or not admin.capabilities <= ADMIN_MAY:
            raise ValueError("roles.admin: admin manages and never operates")
        others = {f"roles.{n}": r.capabilities for n, r in self.roles.items() if n != ADMIN}
        others |= {f"agents.{kind}": agent.capabilities for kind, agent in self.agents.items()}
        for name, capabilities in others.items():
            if capabilities & MANAGING:
                raise ValueError(f"{name}: only admin manages users and policy")
        return self


def _exactly(section: str, found: set[str], expected: frozenset[str]) -> None:
    if unknown := found - expected:
        raise ValueError(f"{section}: unknown {sorted(unknown)}")
    if missing := expected - found:
        raise ValueError(f"{section}: missing {sorted(missing)}")
