"""/api/v1: everything the web UI calls. No route here can be reached without a session.

Each route also says who may call it (api/permissions.py), or the API does not start.

GET routes skip the CSRF check (identity/csrf.py), so they must never change anything.
"""

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from remitops.api.permissions import any_signed_in_user, requires
from remitops.api.session import SignedIn, csrf_token, signed_in
from remitops.audit.log import AuditTrail, AuditUnavailableError
from remitops.audit.verify import Verdict
from remitops.harness.decisions import effective
from remitops.harness.policy import Capability
from remitops.harness.policy_file import LoadedPolicy

# On the router, not on each route: a route added later cannot forget it.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(signed_in)])


class Me(BaseModel):
    subject: str
    roles: list[str]
    teams: list[str]
    # What the UI may offer. Only a convenience: every route checks again, with the same function.
    capabilities: list[Capability]
    policy_version: str
    csrf_token: str  # the UI keeps it in memory and sends it as X-CSRF-Token with every change


@router.get("/me", dependencies=[any_signed_in_user])
async def me(request: Request, user: SignedIn, token: Annotated[str, Depends(csrf_token)]) -> Me:
    """Who is signed in and what they may do, as of the last refresh and the active policy."""
    loaded: LoadedPolicy = request.app.state.policy
    grant = effective(user, None, loaded.policy)  # the person's own, never an agent's
    return Me(
        subject=user.subject,
        roles=sorted(user.roles),
        teams=sorted(user.teams),
        capabilities=sorted(grant.capabilities),
        policy_version=grant.policy_version,
        csrf_token=token,
    )


class ActivePolicy(BaseModel):
    version: str
    fingerprint: str  # the same as in the version history, so the two can be compared
    rules: dict[str, Any]


@router.get("/admin/policy", dependencies=[requires("admin.policy")])
async def admin_policy(request: Request) -> ActivePolicy:
    """The rules this process decides by. To read only: they change through a pull request."""
    loaded: LoadedPolicy = request.app.state.policy
    return ActivePolicy(
        version=loaded.policy.version,
        fingerprint=loaded.fingerprint,
        rules=json.loads(loaded.content),
    )


@router.get("/audit/verify", dependencies=[requires("audit.read")])
async def audit_verify(request: Request) -> Verdict:
    """The check of the audit log's chain. A broken log is a verdict (200), not an error."""
    trail: AuditTrail | None = request.app.state.audit
    try:
        if trail is None:
            raise AuditUnavailableError("no audit trail configured")
        return await trail.verify()
    except AuditUnavailableError:
        raise HTTPException(503, "Audit log unavailable") from None
