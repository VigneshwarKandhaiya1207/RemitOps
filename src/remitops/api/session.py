"""From the session cookie to a Principal, and from a refresh to the browser's new cookie.

    signed_in                 the dependency: loads the session, refreshes it if due, and answers
                              401 (nobody signed in), 503 (Keycloak down, token expired) or 403
                              (a change that may be forged). It is the only way to a Principal,
                              so no route can act for a user without passing the CSRF check.
    SessionCookieMiddleware   adds the new cookie to the answer when the session has a new ID

The cookie is added by a middleware because FastAPI drops cookies set in a dependency when the
route raises an error or returns a response of its own.
"""

from typing import Annotated

import structlog
from fastapi import Depends, HTTPException, Request
from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from remitops.api.auth import Auth
from remitops.identity.cookie import set_session_cookie
from remitops.identity.csrf import CSRF_HEADER, FETCH_SITE_HEADER, CsrfError, check_csrf
from remitops.identity.principal import Principal
from remitops.identity.refresh import IdentityUnavailableError
from remitops.identity.session import Session

RETRY_AFTER_SECONDS = 5

log = structlog.get_logger(__name__)


def refuse_forged_change(request: Request, session: Session) -> None:
    """Answer 403 unless the request only reads or proves that it comes from our own page."""
    try:
        check_csrf(
            request.method,
            sent=request.headers.get(CSRF_HEADER),
            expected=session.csrf_token,
            fetch_site=request.headers.get(FETCH_SITE_HEADER),
        )
    except CsrfError as error:
        log.warning("change refused", subject=session.subject, reason=error.reason)
        raise HTTPException(403, "Request refused") from None


async def signed_in(request: Request) -> Principal:
    auth: Auth = request.app.state.auth
    request.state.new_session_id = None  # tells the middleware that a session was asked for
    sent = request.cookies.get(auth.cookie_name)
    try:
        session = await auth.refresher.current(sent) if sent else None
    except IdentityUnavailableError:
        raise HTTPException(
            503, "Sign-in service unavailable", headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
        ) from None
    if session is None:
        raise HTTPException(401, "Not signed in")
    if session.session_id != sent:
        request.state.new_session_id = session.session_id
    refuse_forged_change(request, session)
    request.state.csrf_token = session.csrf_token
    return Principal(
        subject=session.subject,
        roles=session.roles,
        teams=session.teams,
        session_id=session.session_id,
    )


SignedIn = Annotated[Principal, Depends(signed_in)]


async def csrf_token(request: Request, _user: SignedIn) -> str:
    """The session's CSRF token, for /api/v1/me only. Kept off the Principal: it is a secret."""
    token: str = request.state.csrf_token
    return token


class SessionCookieMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        state = scope.setdefault("state", {})  # what routes see as request.state

        async def send_with_cookie(message: Message) -> None:
            if message["type"] == "http.response.start" and "new_session_id" in state:
                headers = MutableHeaders(scope=message)
                headers.setdefault("Cache-Control", "no-store")  # an answer for one user only
                if state["new_session_id"]:
                    auth: Auth = scope["app"].state.auth
                    _add_cookie(headers, auth.cookie_name, state["new_session_id"])
            await send(message)

        await self._app(scope, receive, send_with_cookie)


def _add_cookie(headers: MutableHeaders, name: str, session_id: str) -> None:
    if any(value.startswith(f"{name}=") for value in headers.getlist("set-cookie")):
        return  # the route set or cleared the cookie itself, for example when signing out
    carrier = Response()
    set_session_cookie(carrier, name, session_id)
    headers.append("set-cookie", carrier.headers["set-cookie"])
