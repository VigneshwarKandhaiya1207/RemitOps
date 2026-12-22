"""Audit entries for what happens at the API: refuse what gives access, never block what removes it.

must_record   a sign-in: no entry, no session. Raises AuditUnavailableError.
try_record    a sign-out or a refusal: it happens anyway; a lost entry is logged as an error.

report_ended_sessions   what the session refresher calls when Keycloak ends a session
"""

from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request

from remitops.audit.log import AuditTrail, AuditUnavailableError, Event

log = structlog.get_logger(__name__)


async def must_record(
    request: Request, event: Event, subject: str | None, **details: object
) -> None:
    trail: AuditTrail | None = request.app.state.audit
    if trail is None:
        raise AuditUnavailableError("no audit trail configured")
    await trail.record(event, subject, **details)


async def try_record(
    request: Request, event: Event, subject: str | None, **details: object
) -> None:
    await _try(request.app.state.audit, event, subject, **details)


def report_ended_sessions(trail: AuditTrail) -> Callable[[str, str], Awaitable[None]]:
    """For SessionRefresher(on_ended=...): the session has ended either way."""

    async def report(subject: str, reason: str) -> None:
        await _try(trail, "auth.refresh_failed", subject, reason=reason)

    return report


async def _try(
    trail: AuditTrail | None, event: Event, subject: str | None, **details: object
) -> None:
    try:
        if trail is None:
            raise AuditUnavailableError("no audit trail configured")
        await trail.record(event, subject, **details)
    except AuditUnavailableError as error:
        log.error("audit entry not written", audit_event=event, subject=subject, reason=str(error))
