"""The check of the audit log's chain, on entries built here: what it finds, and where it stops.

The same check against entries the database wrote: tests/integration/test_audit_verify.py.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from remitops.audit.verify import Entry, Verdict, check, entry_hash

START = datetime(2026, 12, 22, 9, 30, 0, 123456, tzinfo=UTC)
BEFORE_THE_FIRST = "0" * 64


def chain(count: int) -> list[Entry]:
    """Entries as the database would write them."""
    entries, previous = [], BEFORE_THE_FIRST
    for number in range(1, count + 1):
        at = START + timedelta(seconds=number)
        entry = Entry(number, at, "auth.signed_in", "user-1", "{}", previous, "")
        entry = replace(entry, hash=entry_hash(entry))
        entries.append(entry)
        previous = entry.hash
    return entries


def test_the_hash_of_one_known_entry() -> None:
    # Fixed here: if the format changed, every existing log would suddenly look broken.
    entry = Entry(1, START, "auth.signed_in", "user-1", '{"a":1}', BEFORE_THE_FIRST, "")

    assert entry_hash(entry) == "ecdba0e3f2943f19758e91b5352021d4c5448737c012d696d7cf6b775769598f"


def test_the_hash_always_uses_utc() -> None:
    # The log keeps UTC. A connection set to another zone, here India's, reads the same instant
    # as a different clock time; the hash must still use the UTC time the database used.
    entry = Entry(1, START, "auth.signed_in", "user-1", "{}", BEFORE_THE_FIRST, "")
    read_in_india = START.astimezone(timezone(timedelta(hours=5, minutes=30)))

    assert entry_hash(replace(entry, occurred_at=read_in_india)) == entry_hash(entry)


# --- An intact log ---------------------------------------------------------------------------


def test_an_intact_log_reports_its_size_and_latest_hash() -> None:
    entries = chain(3)

    assert check(entries) == Verdict(
        intact=True, checked=3, last_hash=entries[-1].hash, broken_at=None, problem=None
    )


def test_an_empty_log_is_intact() -> None:
    assert check([]) == Verdict(True, 0, None, None, None)


# --- A broken log ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"event": "auth.signed_out"},
        {"subject": "user-2"},
        {"subject": None},
        {"details": '{"reason":"other"}'},
        {"occurred_at": START},
    ],
    ids=["event", "user", "user-removed", "details", "time"],
)
def test_a_changed_entry_is_found(change: dict[str, object]) -> None:
    entries = chain(3)
    entries[1] = replace(entries[1], **change)  # type: ignore[arg-type]

    verdict = check(entries)

    assert (verdict.intact, verdict.broken_at, verdict.problem) == (False, 2, "changed")
    assert (verdict.checked, verdict.last_hash) == (1, entries[0].hash)  # the last good one


def test_a_changed_entry_with_a_new_hash_breaks_the_link_to_the_next() -> None:
    entries = chain(3)
    changed = replace(entries[1], subject="user-2")
    entries[1] = replace(changed, hash=entry_hash(changed))

    verdict = check(entries)

    assert (verdict.broken_at, verdict.problem) == (3, "does not follow the entry before")


@pytest.mark.parametrize(("removed", "broken_at"), [(0, 1), (1, 2)], ids=["first", "middle"])
def test_a_removed_entry_is_found(removed: int, broken_at: int) -> None:
    entries = chain(3)
    del entries[removed]

    verdict = check(entries)

    assert (verdict.broken_at, verdict.problem) == (broken_at, "missing")


def test_only_the_first_break_is_reported() -> None:
    entries = chain(4)
    entries[1] = replace(entries[1], subject="user-2")
    entries[3] = replace(entries[3], subject="user-2")

    assert check(entries).broken_at == 2


def test_what_the_chain_alone_cannot_show() -> None:
    # Whoever rewrites every entry from the first onwards, or removes the newest, leaves an intact
    # chain. Only its latest hash then differs from a copy kept elsewhere.
    original = chain(3)
    rewritten = [replace(entry, subject="user-2") for entry in original]
    for number, entry in enumerate(rewritten):
        previous = rewritten[number - 1].hash if number else BEFORE_THE_FIRST
        rewritten[number] = replace(entry, prev_hash=previous)
        rewritten[number] = replace(rewritten[number], hash=entry_hash(rewritten[number]))

    assert check(rewritten).intact
    assert check(original[:2]).intact
    assert check(rewritten).last_hash != check(original).last_hash
    assert check(original[:2]).last_hash != check(original).last_hash
