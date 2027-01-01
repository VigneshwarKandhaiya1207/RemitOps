"""GET /auth/verify: whether the browser behind a request may reach a tool behind the edge.

Traefik's ForwardAuth calls it, inside Compose's network, before every request to Flower
(admin.workers) or Grafana (admin.metrics). It sends
the browser's cookies, and what was asked for in X-Forwarded-Method and X-Forwarded-Uri. A 2xx
lets the request through; any other answer goes back to the browser as it is. The edge never
routes /auth/verify itself, so a browser cannot call it.

- Holds the capability: 204.
- Not signed in: sent to sign in, then back to the page asked for, if it stays on this site.
- Signed in without it: 403, logged and audited like any refused route.
- Asks about a capability that guards nothing behind the edge: 404. This is not a way to find
  out what someone may do.

A refresh gives the session a new ID; the session middleware sets the new cookie on this answer,
and Traefik copies it to the browser (addAuthCookiesToResponse).
"""

from typing import Annotated
from urllib.parse import quote, urlsplit

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse

from remitops.api.audit_trail import try_record
from remitops.api.session import signed_in
from remitops.harness.decisions import can, effective
from remitops.harness.policy import Capability
from remitops.harness.policy_file import LoadedPolicy
from remitops.identity.login import safe_return_path
from remitops.identity.principal import Principal

# What may be asked about: each guards a tool behind the edge.
GUARDS: frozenset[Capability] = frozenset({"admin.workers", "admin.metrics"})
NO_STORE = {"Cache-Control": "no-store"}

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/auth")


async def maybe_signed_in(request: Request) -> Principal | None:
    """The signed-in user, or None when nobody is. Other refusals (503 and so on) stand."""
    try:
        return await signed_in(request)
    except HTTPException as error:
        if error.status_code == 401:
            return None
        raise


@router.get("/verify")
async def verify(
    request: Request,
    user: Annotated[Principal | None, Depends(maybe_signed_in)],
    capability: Annotated[str | None, Query()] = None,
) -> Response:
    guard = next((known for known in GUARDS if known == capability), None)
    if guard is None:
        raise HTTPException(404, "Not Found")
    if user is None:
        back = safe_return_path(request.headers.get("x-forwarded-uri"))
        return RedirectResponse(
            f"/auth/login?next={quote(back, safe='')}", status_code=303, headers=NO_STORE
        )
    loaded: LoadedPolicy = request.app.state.policy
    decision = can(effective(user, None, loaded.policy), guard)
    if not decision:
        details = {
            "capability": guard,
            "reason": decision.reason,
            "policy_version": decision.policy_version,
            "method": request.headers.get("x-forwarded-method", ""),
            "path": urlsplit(request.headers.get("x-forwarded-uri", "")).path,  # no query string
        }
        log.warning("permission refused", subject=user.subject, **details)
        await try_record(request, "authz.refused", user.subject, **details)
        raise HTTPException(403, "Not allowed for your role")
    return Response(status_code=204, headers=NO_STORE)
