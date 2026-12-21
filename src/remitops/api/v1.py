"""/api/v1: everything the web UI calls. No route here can be reached without a session.

GET routes skip the CSRF check (identity/csrf.py), so they must never change anything.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from remitops.api.session import SignedIn, csrf_token, signed_in

# On the router, not on each route: a route added later cannot forget it.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(signed_in)])


class Me(BaseModel):
    subject: str
    roles: list[str]
    teams: list[str]
    csrf_token: str  # the UI keeps it in memory and sends it as X-CSRF-Token with every change


@router.get("/me")
async def me(user: SignedIn, token: Annotated[str, Depends(csrf_token)]) -> Me:
    """Who is signed in, with the roles and teams as of the last refresh."""
    return Me(
        subject=user.subject,
        roles=sorted(user.roles),
        teams=sorted(user.teams),
        csrf_token=token,
    )
