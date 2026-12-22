"""Signing in: /auth/login and /auth/callback, the browser's side of the OpenID Connect flow.

    /auth/login      remembers the login in Redis, ties it to this browser with a cookie, and
                     sends the browser to Keycloak.
    /auth/callback   takes the browser back, exchanges the code for tokens, verifies them and
                     creates the session. The browser gets a session cookie, never a token.

Every refusal gives the same page. The reason goes to the log, without the code or the state.
"""

from dataclasses import dataclass
from typing import Annotated, Self

import httpx2
import structlog
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from redis.asyncio import Redis

from remitops.api.audit_trail import must_record, report_ended_sessions
from remitops.audit.log import AuditTrail, AuditUnavailableError
from remitops.core.settings import Settings
from remitops.identity.cookie import (
    LOGIN_COOKIE,
    clear_login_cookie,
    login_cookie_matches,
    set_login_cookie,
    set_session_cookie,
)
from remitops.identity.crypto import TokenCipher
from remitops.identity.login import LoginStateStore
from remitops.identity.oidc import OidcClient, OidcError
from remitops.identity.refresh import SessionRefresher
from remitops.identity.session import SessionStore
from remitops.identity.tokens import TokenError

NO_STORE = {"Cache-Control": "no-store"}
FAILED_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign-in did not complete</title></head>
<body>
<h1>Sign-in did not complete</h1>
<p>You are not signed in. <a href="/auth/login">Try again</a></p>
</body>
</html>
"""

router = APIRouter(prefix="/auth")
log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Auth:
    """What signing in and staying signed in need. The app keeps one on app.state.auth."""

    oidc: OidcClient
    logins: LoginStateStore
    sessions: SessionStore
    refresher: SessionRefresher
    cookie_name: str

    @classmethod
    def open(
        cls, settings: Settings, redis: Redis, http: httpx2.AsyncClient, audit: AuditTrail
    ) -> Self:
        """Build it from the settings. Connects to nothing; the caller closes both clients."""
        session = settings.require_session()
        oidc = OidcClient(settings.require_oidc(), http)
        sessions = SessionStore(
            redis,
            TokenCipher(session.key_bytes()),
            idle_timeout_seconds=session.idle_timeout_seconds,
            absolute_timeout_seconds=session.absolute_timeout_seconds,
        )
        return cls(
            oidc=oidc,
            logins=LoginStateStore(redis),
            sessions=sessions,
            refresher=SessionRefresher(oidc, sessions, on_ended=report_ended_sessions(audit)),
            cookie_name=session.cookie_name,
        )


@router.get("/login")
async def login(
    request: Request, return_path: Annotated[str | None, Query(alias="next")] = None
) -> Response:
    auth: Auth = request.app.state.auth
    try:
        await auth.oidc.metadata()  # before anything is stored for this login
    except OidcError as error:
        return _refuse(error.reason, status=503)
    attempt = await auth.logins.begin(return_path)
    response = RedirectResponse(
        await auth.oidc.authorization_url(attempt), status_code=303, headers=NO_STORE
    )
    set_login_cookie(response, attempt.state)
    return response


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = "") -> Response:
    auth: Auth = request.app.state.auth
    # First, and before the state is used up: did this browser start this login? If not, its own
    # login may still be in progress, so neither that cookie nor the state is touched.
    if not login_cookie_matches(request.cookies.get(LOGIN_COOKIE), state):
        return _refuse("callback does not belong to a login this browser started")

    attempt = await auth.logins.consume(state)
    if attempt is None:
        return _login_over(_refuse("login expired or already used"))
    if error or not code:
        return _login_over(_refuse(f"Keycloak returned no code: {error[:50]!r}"))
    try:
        tokens = await auth.oidc.exchange_code(code, attempt.verifier)
        user = await auth.oidc.verify(tokens, nonce=attempt.nonce)
    except (OidcError, TokenError) as failure:
        return _login_over(_refuse(failure.reason))
    # Before the session exists: a sign-in that is not in the audit log does not happen.
    try:
        await must_record(
            request,
            "auth.signed_in",
            user.subject,
            roles=sorted(user.roles),
            teams=sorted(user.teams),
        )
    except AuditUnavailableError as error:
        log.error("sign-in refused: audit log unavailable", subject=user.subject, reason=str(error))
        page = HTMLResponse(FAILED_PAGE, status_code=503, headers=NO_STORE)
        return _login_over(page)

    previous = request.cookies.get(auth.cookie_name)
    if previous:
        await auth.sessions.delete(previous)
    session = await auth.sessions.create(
        subject=user.subject,
        roles=user.roles,
        teams=user.teams,
        tokens=tokens,
        keycloak_session=user.keycloak_session,
    )
    log.info("signed in", subject=user.subject)
    response = RedirectResponse(attempt.return_path, status_code=303, headers=NO_STORE)
    set_session_cookie(response, auth.cookie_name, session.session_id)
    return _login_over(response)


def _refuse(reason: str, *, status: int = 400) -> Response:
    log.warning("sign-in refused", reason=reason)
    return HTMLResponse(FAILED_PAGE, status_code=status, headers=NO_STORE)


def _login_over(response: Response) -> Response:
    """This login is finished, whatever the outcome: its cookie has no further use."""
    clear_login_cookie(response)
    return response
