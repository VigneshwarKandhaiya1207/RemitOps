"""The permission a route needs, checked before the route runs.

    @router.get("/audit/events", dependencies=[requires("audit.read")])

The policy decides (harness/decisions.py); this module asks it and turns a "no" into a 403.

Every route under /api names a permission, or says ``any_signed_in_user``. If one says neither,
the API does not start: a forgotten check must never go live.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import Depends, HTTPException, Request
from fastapi.routing import iter_route_contexts
from starlette.routing import BaseRoute

from remitops.api.audit_trail import try_record
from remitops.api.session import SignedIn
from remitops.harness.decisions import can, effective
from remitops.harness.policy import Capability
from remitops.harness.policy_file import LoadedPolicy

log = structlog.get_logger(__name__)


class UndeclaredPermissionError(RuntimeError):
    """A route under /api does not say who may call it."""


@dataclass(frozen=True)
class Requires:
    """A class and not a function, so that the capability can be read from the route."""

    capability: Capability

    async def __call__(self, request: Request, user: SignedIn) -> None:
        loaded: LoadedPolicy = request.app.state.policy
        decision = can(effective(user, None, loaded.policy), self.capability)
        if not decision:
            details = {
                "capability": self.capability,
                "reason": decision.reason,
                "policy_version": decision.policy_version,
                "method": request.method,
                "path": request.url.path,
            }
            log.warning("permission refused", subject=user.subject, **details)
            await try_record(request, "authz.refused", user.subject, **details)
            # The details are for us: the caller learns only that their role does not allow it.
            raise HTTPException(403, "Not allowed for your role")


def requires(capability: Capability) -> Any:
    """For a route's ``dependencies``. Any, because FastAPI's own Depends() returns Any."""
    return Depends(Requires(capability))


async def _any_signed_in_user(_user: SignedIn) -> None:
    """Nothing to check beyond the session, which SignedIn already did."""


any_signed_in_user: Any = Depends(_any_signed_in_user)


def permissions_by_route(routes: Sequence[BaseRoute]) -> dict[str, list[str]]:
    """Every route under /api, with what it asks of its caller."""
    return dict(_declarations(routes))


def check_declared(routes: Sequence[BaseRoute]) -> None:
    forgotten = [name for name, declared in _declarations(routes) if not declared]
    if forgotten:
        raise UndeclaredPermissionError(
            f"No permission named for {', '.join(forgotten)}. "
            "Add requires(...) or any_signed_in_user to its dependencies."
        )


def _declarations(routes: Sequence[BaseRoute]) -> Iterator[tuple[str, list[str]]]:
    """Each route's name and what it declares; nothing, if it does not say.

    Covers every kind of route. A mounted app, for one, has no dependencies and so says nothing.
    """
    for route in iter_route_contexts(routes):
        path = route.path or ""
        if not f"{path}/".startswith("/api/"):
            continue
        dependant = getattr(route, "dependant", None)
        calls = [dependency.call for dependency in dependant.dependencies] if dependant else []
        declared: set[str] = {call.capability for call in calls if isinstance(call, Requires)}
        if _any_signed_in_user in calls:
            declared.add("any signed-in user")
        yield " ".join([*sorted(route.methods or ()), path]), sorted(declared)
