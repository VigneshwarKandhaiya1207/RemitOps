"""Signing out: /auth/logout ends the session here and at Keycloak.

The session here is deleted first, and that alone signs the user out of RemitOps. Ending the
Keycloak session as well means the next sign-in asks for the password again.

This route does not use signed_in: that would refresh an expiring token first, and answer 503 when
Keycloak is down. Signing out has to work then too.
"""

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import Response

from remitops.api.auth import NO_STORE, Auth
from remitops.api.session import refuse_forged_change
from remitops.identity.cookie import clear_session_cookie
from remitops.identity.oidc import OidcError

router = APIRouter(prefix="/auth")
log = structlog.get_logger(__name__)


@router.post("/logout")
async def logout(request: Request) -> Response:
    auth: Auth = request.app.state.auth
    sent = request.cookies.get(auth.cookie_name)
    session = await auth.sessions.load(sent) if sent else None
    if session is not None:
        refuse_forged_change(request, session)
        await auth.sessions.delete(session.session_id)
        try:
            await auth.oidc.end_session(session.tokens.refresh_token)
        except OidcError as error:
            log.warning(
                "signed out here, but not at Keycloak",
                subject=session.subject,
                reason=error.reason,
            )
        else:
            log.info("signed out", subject=session.subject)
    response = Response(status_code=204, headers=NO_STORE)
    clear_session_cookie(response, auth.cookie_name)
    return response
