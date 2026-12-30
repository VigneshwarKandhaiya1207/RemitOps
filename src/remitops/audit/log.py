"""Adds entries to the audit log (migration 0003), within the caller's transaction.

    async with engine.begin() as connection:
        await record(connection, "authz.refused", principal.subject, capability="admin.policy")

The caller's transaction, so that a change and its entry are saved together, or neither is. The
database fills in the number, the time and the hashes; this module never could.

Where there is no other change to save with it, such as a sign-in, DatabaseAuditTrail writes the
entry in a short transaction of its own.

append() adds an entry without reading its number back, for a writer that may add entries but
not read the log: ingestion, as remitops_ingest (migration 0008). Each role records only its own
events; the database refuses the others.
"""

import asyncio
import json
from typing import Literal, Protocol, get_args

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from remitops.audit.verify import Verdict, verify

type Event = Literal[
    "auth.signed_in",
    "auth.signed_out",
    "auth.signed_out_by_keycloak",
    "auth.refresh_failed",
    "authz.refused",
    "knowledge.ingested",
    "knowledge.refused",
    "knowledge.embedded",
    "knowledge.model_switched",
]
EVENTS: frozenset[str] = frozenset(get_args(Event.__value__))

TIMEOUT_SECONDS = 5  # a sign-in waits at most this long for its entry

_APPEND = text(
    "INSERT INTO remitops.audit_log (event, subject, details) VALUES (:event, :subject, :details)"
)
# RETURNING reads the entry's number back, which needs the right to read the log.
_ADD = text(
    "INSERT INTO remitops.audit_log (event, subject, details)"
    " VALUES (:event, :subject, :details) RETURNING id"
)


def _entry(event: Event, subject: str | None, details: dict[str, object]) -> dict[str, object]:
    if event not in EVENTS:
        raise ValueError(f"unknown audit event {event!r}")
    # Sorted and compact: the same details always become the same text, and so the same hash.
    content = json.dumps(
        details, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return {"event": event, "subject": subject, "details": content}


async def record(
    connection: AsyncConnection, event: Event, subject: str | None, **details: object
) -> int:
    """Add an entry; return its number. Raises before writing if the entry is wrong.

    The details must be JSON: text, numbers, true or false, null, lists and objects of them.
    Never a token, a password or a session ID.
    """
    added = await connection.execute(_ADD, _entry(event, subject, details))
    number: int = added.scalar_one()
    return number


async def append(
    connection: AsyncConnection, event: Event, subject: str | None, **details: object
) -> None:
    """Add an entry, as record() does, without reading its number back."""
    await connection.execute(_APPEND, _entry(event, subject, details))


class AuditUnavailableError(Exception):
    """The entry could not be written. The caller decides what that means for its request."""


class AuditTrail(Protocol):
    async def record(self, event: Event, subject: str | None, **details: object) -> int: ...

    async def verify(self) -> Verdict: ...


class DatabaseAuditTrail:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def record(self, event: Event, subject: str | None, **details: object) -> int:
        """Write one entry in a transaction of its own. A wrong entry raises as record() does."""
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS), self._engine.begin() as connection:
                return await record(connection, event, subject, **details)
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            raise AuditUnavailableError(type(error).__name__) from error

    async def verify(self) -> Verdict:
        """The check of remitops.audit.verify. No time limit: it reads the whole log."""
        try:
            async with self._engine.connect() as connection:
                return await verify(connection)
        except (SQLAlchemyError, OSError) as error:
            raise AuditUnavailableError(type(error).__name__) from error
