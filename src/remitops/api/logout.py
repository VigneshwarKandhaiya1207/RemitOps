"""Signing out, started by the user (/auth/logout) or by Keycloak (/auth/backchannel-logout).

/auth/logout deletes the session here first, and that alone signs the user out of RemitOps. Ending
the Keycloak session as well means the next sign-in asks for the password again. The route does
not use signed_in: that would refresh an expiring token first, and answer 503 when Keycloak is
down. Signing out has to work then too.

/auth/backchannel-logout is called by Keycloak when a session ends there, for example because an
admin signed the user out. It has no cookie and no CSRF token: the signed logout token is what
proves the caller. The edge does not serve it.
"""

from urllib.parse import parse_qs

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from remitops.api.audit_trail import try_record
from remitops.api.auth import NO_STORE, Auth
from remitops.api.session import refuse_forged_change
from remitops.identity.cookie import clear_session_cookie
from remitops.identity.oidc import OidcError
from remitops.identity.tokens import TokenError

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
            keycloak_session_ended = False
        else:
            log.info("signed out", subject=session.subject)
            keycloak_session_ended = True
        await try_record(
            request,
            "auth.signed_out",
            session.subject,
            keycloak_session_ended=keycloak_session_ended,
        )
    response = Response(status_code=204, headers=NO_STORE)
    clear_session_cookie(response, auth.cookie_name)
    return response


@router.post("/backchannel-logout")
async def backchannel_logout(request: Request) -> Response:
    auth: Auth = request.app.state.auth
    try:
        ended = await auth.oidc.verify_logout(await _logout_token(request))
    except TokenError as error:
        log.warning("logout token refused", reason=error.reason)
        return JSONResponse({"error": "invalid_request"}, status_code=400, headers=NO_STORE)
    except OidcError as error:
        log.error("logout token could not be checked", reason=error.reason)
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503, headers=NO_STORE)
    if ended.keycloak_session is None:
        count = await auth.sessions.delete_all_for_subject(ended.subject)
    else:
        count = await auth.sessions.delete_by_keycloak_session(
            ended.subject, ended.keycloak_session
        )
    log.info("signed out by Keycloak", subject=ended.subject, sessions_ended=count)
    await try_record(request, "auth.signed_out_by_keycloak", ended.subject, sessions_ended=count)
    return Response(status_code=200, headers=NO_STORE)


async def _logout_token(request: Request) -> str:
    """The form's one field. Keycloak sends exactly one."""
    form = parse_qs((await request.body()).decode("ascii", errors="replace"))
    tokens = form.get("logout_token", [])
    if len(tokens) != 1:
        raise TokenError("expected exactly one logout token")
    return tokens[0]
