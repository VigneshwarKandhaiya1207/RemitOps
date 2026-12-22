"""Checks the audit log's chain, recalculating every hash here, without the database's help.

    uv run python -m remitops.audit.verify

Prints the verdict as JSON, and exits with 1 if the log is broken. Reading is enough, so the
application's database role will do.

What the chain shows: a changed entry, a removed one, or one that no longer follows the entry
before. What it cannot show: a log rewritten from its first entry, or cut short at its end. Both
leave an intact chain with another latest hash, so keep a copy of last_hash elsewhere, such as
in a ticket, and compare.
"""

import asyncio
import hashlib
import json
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from remitops.core.db import create_engine
from remitops.core.settings import Settings, get_settings

BEFORE_THE_FIRST = "0" * 64

type Problem = Literal["missing", "does not follow the entry before", "changed"]

_ALL = text(
    "SELECT id, occurred_at, event, subject, details, prev_hash, hash"
    " FROM remitops.audit_log ORDER BY id"
)


@dataclass(frozen=True)
class Entry:
    id: int
    occurred_at: datetime
    event: str
    subject: str | None
    details: str
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class Verdict:
    intact: bool
    checked: int  # the entries found good, up to the first broken one
    last_hash: str | None  # of the last good entry
    broken_at: int | None  # the number of the first broken entry
    problem: Problem | None


def entry_hash(entry: Entry) -> str:
    """The hash as the database calculates it (migration 0003): each field as "<bytes>:<text>"."""
    time = entry.occurred_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    fields = (
        entry.prev_hash,
        str(entry.id),
        time,
        entry.event,
        entry.subject or "",
        entry.details,
    )
    joined = "".join(f"{len(field.encode())}:{field}" for field in fields)
    return hashlib.sha256(joined.encode()).hexdigest()


def check(entries: Iterable[Entry]) -> Verdict:
    """The verdict on entries in the order of their numbers."""
    chain = _Chain()
    for entry in entries:
        if (verdict := chain.add(entry)) is not None:
            return verdict
    return chain.intact()


async def verify(connection: AsyncConnection) -> Verdict:
    """The verdict on the whole log, read in batches rather than all at once."""
    chain = _Chain()
    rows = await connection.stream(_ALL.execution_options(yield_per=1000))
    async for row in rows:
        if (verdict := chain.add(Entry(*row))) is not None:
            await rows.close()
            return verdict
    return chain.intact()


class _Chain:
    def __init__(self) -> None:
        self._checked = 0
        self._last_hash: str | None = None

    def add(self, entry: Entry) -> Verdict | None:
        """None while the chain holds; the verdict at its first break."""
        if entry.id != self._checked + 1:
            return self._broken(self._checked + 1, "missing")
        if entry.prev_hash != (self._last_hash or BEFORE_THE_FIRST):
            return self._broken(entry.id, "does not follow the entry before")
        if entry.hash != entry_hash(entry):
            return self._broken(entry.id, "changed")
        self._checked, self._last_hash = entry.id, entry.hash
        return None

    def intact(self) -> Verdict:
        return Verdict(True, self._checked, self._last_hash, None, None)

    def _broken(self, number: int, problem: Problem) -> Verdict:
        return Verdict(False, self._checked, self._last_hash, number, problem)


async def _verify_database(settings: Settings) -> Verdict:
    engine = create_engine(settings.db)
    try:
        async with engine.connect() as connection:
            return await verify(connection)
    finally:
        await engine.dispose()


def main() -> None:
    # Async psycopg cannot use the loop Windows starts by default.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    verdict = asyncio.run(_verify_database(get_settings()), loop_factory=loop_factory)
    print(json.dumps(asdict(verdict)))
    if not verdict.intact:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
