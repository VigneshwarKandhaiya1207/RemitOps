"""The audit log against a real Postgres: it only grows, and its entries form a chain.

Each entry's hash covers its own content and the hash of the entry before it. The database fills
in the number, the time and both hashes, so whoever adds an entry cannot choose them.
"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from typing import Any

import psycopg
import pytest
from psycopg.rows import DictRow, TupleRow, dict_row

from remitops.core.db_bootstrap import APP_ROLE, MIGRATOR_ROLE, BootstrapSettings
from tests.integration.conftest import APP_PASSWORD, MIGRATOR_PASSWORD

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

ADD = "INSERT INTO remitops.audit_log (event, subject, details) VALUES (%s, %s, %s)"
BEFORE_THE_FIRST = "0" * 64


def login(settings: BootstrapSettings, role: str = APP_ROLE) -> Conn:
    password = {APP_ROLE: APP_PASSWORD, MIGRATOR_ROLE: MIGRATOR_PASSWORD}[role]
    return psycopg.connect(settings.conninfo(), user=role, password=password, autocommit=True)


def add(connection: Conn, event: str = "auth.signed_in", details: Any = "{}") -> None:
    connection.execute(ADD, (event, "user-1", details))


def entries(settings: BootstrapSettings) -> list[DictRow]:
    with login(settings) as app, app.cursor(row_factory=dict_row) as cursor:
        return cursor.execute("SELECT * FROM remitops.audit_log ORDER BY id").fetchall()


def expected_hash(entry: DictRow) -> str:
    """Written out here on purpose, so that the format cannot change unnoticed.

    Every field comes with its length in bytes. Without it, "ab" + "c" and "a" + "bc" would give
    the same hash, and text could be moved from one field to the next.
    """
    time = entry["occurred_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    fields = [
        entry["prev_hash"],
        str(entry["id"]),
        time,
        entry["event"],
        entry["subject"] or "",
        entry["details"],
    ]
    text = "".join(f"{len(field.encode())}:{field}" for field in fields)
    return hashlib.sha256(text.encode()).hexdigest()


# --- The chain -------------------------------------------------------------------------------


def test_every_entry_contains_the_hash_of_the_one_before(migrated: BootstrapSettings) -> None:
    before = datetime.now(UTC)
    details = json.dumps({"city": "Chennai, சென்னை", "note": 'a "quote"\n'}, ensure_ascii=False)
    with login(migrated) as app:
        app.execute(ADD, ("auth.signed_in", "user-1", details))
        app.execute(ADD, ("auth.logout_refused", None, "{}"))  # nobody is known

    first, second = entries(migrated)

    assert (first["id"], second["id"]) == (1, 2)
    assert first["prev_hash"] == BEFORE_THE_FIRST
    assert second["prev_hash"] == first["hash"]
    assert first["hash"] == expected_hash(first)
    assert second["hash"] == expected_hash(second)
    assert first["details"] == details  # exactly as written
    assert abs((first["occurred_at"] - before).total_seconds()) < 60


def test_simultaneous_entries_still_form_one_chain(migrated: BootstrapSettings) -> None:
    # Two entries that both follow the same one would split the chain.
    together = Barrier(4)

    def write_five(_: int) -> None:
        with login(migrated) as app:
            together.wait(timeout=30)
            for _attempt in range(5):
                add(app)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write_five, range(4)))

    log = entries(migrated)
    assert [entry["id"] for entry in log] == list(range(1, 21))
    assert [entry["prev_hash"] for entry in log[1:]] == [entry["hash"] for entry in log[:-1]]


def test_an_entry_that_was_rolled_back_leaves_no_gap(migrated: BootstrapSettings) -> None:
    # A gap must always mean that an entry was removed.
    with login(migrated) as app:
        with app.transaction(force_rollback=True):
            add(app)
        add(app)

    assert [entry["id"] for entry in entries(migrated)] == [1]


# --- What the application may do -------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "value"),
    [("id", 99), ("occurred_at", "2020-01-01"), ("prev_hash", "x"), ("hash", "x")],
)
def test_the_application_cannot_choose_what_the_database_fills_in(
    migrated: BootstrapSettings, column: str, value: object
) -> None:
    statement = (
        f"INSERT INTO remitops.audit_log (event, details, {column})"  # noqa: S608
        " VALUES ('auth.signed_in', '{}', %s)"
    )
    with login(migrated) as app, pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute(statement, (value,))


def test_the_application_cannot_record_ingestion(migrated: BootstrapSettings) -> None:
    # knowledge.* entries are the ingest role's alone (migration 0008), so the API cannot claim
    # that a source was ingested, or refused.
    with login(migrated) as app, pytest.raises(psycopg.errors.InsufficientPrivilege):
        add(app, event="knowledge.ingested")


def test_the_application_cannot_change_or_remove_entries(migrated: BootstrapSettings) -> None:
    with login(migrated) as app:
        add(app)
        for statement in (
            "UPDATE remitops.audit_log SET subject = 'user-2'",
            "DELETE FROM remitops.audit_log",
            "TRUNCATE remitops.audit_log",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(statement)

    assert len(entries(migrated)) == 1


# --- What even the owner of the table cannot do ----------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE remitops.audit_log SET subject = 'user-2'",
        "DELETE FROM remitops.audit_log",
        "TRUNCATE remitops.audit_log",
    ],
    ids=["update", "delete", "truncate"],
)
def test_a_trigger_stops_the_owner_as_well(migrated: BootstrapSettings, statement: str) -> None:
    # The owner could remove the trigger first. This stops mistakes; the chain reveals the rest.
    with login(migrated, MIGRATOR_ROLE) as owner:
        add(owner)
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            owner.execute(statement)

    assert len(entries(migrated)) == 1


def test_values_the_owner_chooses_are_replaced(migrated: BootstrapSettings) -> None:
    with login(migrated, MIGRATOR_ROLE) as owner:
        owner.execute(
            "INSERT INTO remitops.audit_log (id, occurred_at, event, details, prev_hash, hash)"
            " VALUES (99, '2020-01-01', 'auth.signed_in', '{}', 'x', 'x')"
        )

    [entry] = entries(migrated)
    assert entry["id"] == 1
    assert entry["occurred_at"].year > 2020
    assert entry["prev_hash"] == BEFORE_THE_FIRST
    assert entry["hash"] == expected_hash(entry)


# --- What an entry must look like ------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "subject", "details"),
    [
        ("", "user-1", "{}"),
        ("Signed in!", "user-1", "{}"),
        ("auth.signed_in", "", "{}"),
        ("auth.signed_in", "user-1", "[]"),
        ("auth.signed_in", "user-1", "not json"),
    ],
    ids=["no-event", "free-text-event", "empty-subject", "details-not-an-object", "not-json"],
)
def test_a_malformed_entry_is_refused(
    migrated: BootstrapSettings, event: str, subject: str, details: str
) -> None:
    with login(migrated) as app, pytest.raises((psycopg.DataError, psycopg.IntegrityError)):
        app.execute(ADD, (event, subject, details))
