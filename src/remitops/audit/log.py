"""Adds entries to the audit log (migration 0003), within the caller's transaction.

    async with engine.begin() as connection:
        await record(connection, "authz.refused", principal.subject, capability="admin.policy")

The caller's transaction, so that a change and its entry are saved together, or neither is. The
database fills in the number, the time and the hashes; this module never could.
"""

import json
from typing import Literal, get_args

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

type Event = Literal[
    "auth.signed_in",
    "auth.signed_out",
    "auth.signed_out_by_keycloak",
    "auth.refresh_failed",
    "authz.refused",
]
EVENTS: frozenset[str] = frozenset(get_args(Event.__value__))

_ADD = text(
    "INSERT INTO remitops.audit_log (event, subject, details)"
    " VALUES (:event, :subject, :details) RETURNING id"
)


async def record(
    connection: AsyncConnection, event: Event, subject: str | None, **details: object
) -> int:
    """Add an entry; return its number. Raises before writing if the entry is wrong.

    The details must be JSON: text, numbers, true or false, null, lists and objects of them.
    Never a token, a password or a session ID.
    """
    if event not in EVENTS:
        raise ValueError(f"unknown audit event {event!r}")
    # Sorted and compact: the same details always become the same text, and so the same hash.
    content = json.dumps(
        details, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    added = await connection.execute(_ADD, {"event": event, "subject": subject, "details": content})
    number: int = added.scalar_one()
    return number
