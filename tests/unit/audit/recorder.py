"""An audit trail for tests: keeps the entries in a list, or fails like an unreachable database."""

from dataclasses import dataclass, field
from typing import Any

from remitops.audit.log import EVENTS, AuditUnavailableError, Event
from remitops.audit.verify import Verdict


@dataclass
class Recorder:
    entries: list[tuple[str, str | None, dict[str, Any]]] = field(default_factory=list)
    down: bool = False  # True: every entry fails, as when Postgres cannot be reached

    async def record(self, event: Event, subject: str | None, **details: object) -> int:
        if event not in EVENTS:
            raise ValueError(f"unknown audit event {event!r}")  # as the real one
        if self.down:
            raise AuditUnavailableError("audit log unavailable")
        self.entries.append((event, subject, details))
        return len(self.entries)

    async def verify(self) -> Verdict:
        raise AuditUnavailableError("the recorder keeps no chain")  # the real check: Postgres
