"""Silent refresh: every request gets a session whose access token is still good.

Shortly before the access token expires, one request exchanges the refresh token for new tokens
and moves the session to a new ID, with the user's roles and teams as they are now (INV-4).

    Keycloak refuses             the session ends; the user signs in again
    Keycloak cannot be reached   the session is kept: a token that is still valid keeps working,
                                 an expired one is never used

A refresh token works once. Two requests using the same one would sign the user out, so a refresh
happens only under the session's lock, and only after reading the session again.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog

from remitops.identity.oidc import OidcClient, OidcError, RefreshRefusedError
from remitops.identity.session import LOCK_SECONDS, Session, SessionStore
from remitops.identity.tokens import TokenError

REFRESH_BEFORE_SECONDS = 60  # AUTH-5: refresh when the access token has less than this left
# Below LOCK_SECONDS, so the lock never expires while its holder still waits for Keycloak.
REFRESH_TIMEOUT_SECONDS = 8.0
POLL_SECONDS = 0.1

log = structlog.get_logger(__name__)


class IdentityUnavailableError(Exception):
    """The access token has expired and Keycloak cannot renew it now. The session is kept."""


class SessionRefresher:
    def __init__(
        self,
        oidc: OidcClient,
        sessions: SessionStore,
        *,
        refresh_before_seconds: int = REFRESH_BEFORE_SECONDS,
        on_ended: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        """on_ended(subject, reason) is called after Keycloak's refusal has ended a session."""
        self._oidc = oidc
        self._sessions = sessions
        self._refresh_before = refresh_before_seconds
        self._on_ended = on_ended

    async def current(self, session_id: str) -> Session | None:
        """The session to serve a request with, refreshed if due. None: nobody is signed in.

        Its ``session_id`` may differ from the one asked for; the browser then needs a new cookie.
        """
        give_up_at = time.monotonic() + LOCK_SECONDS
        while True:
            session = await self._sessions.load(session_id)
            if session is None or not self._due(session):
                return session
            owner = await self._sessions.lock(session.session_id)
            if owner is not None:
                try:
                    return await self._refresh_once(session.session_id)
                finally:
                    await self._sessions.unlock(session.session_id, owner)
            # Another request is refreshing. Only an expired token is worth waiting for.
            if not _expired(session):
                return session
            if time.monotonic() >= give_up_at:
                raise IdentityUnavailableError
            await asyncio.sleep(POLL_SECONDS)

    async def _refresh_once(self, session_id: str) -> Session | None:
        # Read again now that the lock is ours: the previous holder may have refreshed between
        # our first read and our lock, and its refresh token must not be used twice.
        session = await self._sessions.load(session_id)
        if session is None or not self._due(session):
            return session
        try:
            async with asyncio.timeout(REFRESH_TIMEOUT_SECONDS):
                await self._oidc.keys()  # first: never spend the token on an unverifiable answer
                tokens = await self._oidc.refresh(session.tokens.refresh_token)
                user = await self._oidc.verify_refreshed(tokens, subject=session.subject)
        except (RefreshRefusedError, TokenError) as error:
            log.warning("session ended by refresh", subject=session.subject, reason=error.reason)
            await self._sessions.delete(session.session_id)
            if self._on_ended is not None:
                await self._on_ended(session.subject, error.reason)
            return None
        except (OidcError, TimeoutError) as error:
            reason = error.reason if isinstance(error, OidcError) else "timed out"
            log.warning("refresh failed, session kept", subject=session.subject, reason=reason)
            if _expired(session):
                raise IdentityUnavailableError from None
            return session
        return await self._sessions.rotate(
            session, roles=user.roles, teams=user.teams, tokens=tokens
        )

    def _due(self, session: Session) -> bool:
        return session.tokens.expires_at - time.time() < self._refresh_before


def _expired(session: Session) -> bool:
    return session.tokens.expires_at <= time.time()
