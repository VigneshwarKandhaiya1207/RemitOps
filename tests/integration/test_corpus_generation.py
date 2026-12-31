"""The corpus generation, moved by the database on every change a search can depend on (S2-10).

ADR-0006: the retrieval cache will key each result by this number, so after any change to what a
search reads (documents, their access entries, chunks, the model registry or a vectors table)
every older key is unreachable at once. ADR-0005, decision 8: a statement that changes no row
does not move it, so an ingestion run that finds nothing new leaves the cache warm.

The number is a row in a table, raised inside the writer's own transaction, so a reader sees it
and the data it describes in one snapshot. Statement-level triggers count the rows each statement
changed through its transition tables, and raise it by one for any statement that changed some.
"""

from collections.abc import Iterator
from dataclasses import dataclass

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db_bootstrap import APP_ROLE, INGEST_ROLE, BootstrapSettings
from remitops.knowledge.switch_model import SwitchError
from remitops.knowledge.vector_tables import counted, create
from tests.integration.conftest import APP_PASSWORD, INGEST_PASSWORD
from tests.integration.test_embed_write import Provider, embed
from tests.integration.test_ingest_write import CHECKOUT, Conn, checkout, engine, registered, run
from tests.integration.test_switch_model import (
    SMALL_TABLE,
    filled,
    ingest_conn,
    migrator,
    switch,
)

pytestmark = pytest.mark.integration

__all__ = ["engine", "ingest_conn", "migrator", "registered"]  # fixtures, used by name

LARGE_TABLE = "embeddings_text_embedding_3_large_1536"
FIXED_TABLES = ("documents", "document_acl", "chunks", "embedding_models")
EVENTS = ("INSERT", "UPDATE", "DELETE")
BUMP = "EXECUTE FUNCTION remitops.corpus_generation_bump()"

# A chunk of our own, on every document, with no vector yet: written by hand, as no write path
# makes one with this ordinal.
EXTRA_CHUNK = (
    "INSERT INTO remitops.chunks"
    " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
    " SELECT id, 1000, '{}', '', 'an extra chunk', repeat('a', 64) FROM remitops.documents"
    " WHERE true"
)
EXTRA_CHUNK_IDS = "SELECT id FROM remitops.chunks WHERE ordinal = 1000"


def generation(admin: Conn) -> int:
    row = admin.execute("SELECT generation FROM remitops.corpus_state").fetchone()
    assert row is not None
    return int(row[0])


def changed(admin: Conn, statement: str) -> int:
    """Run the statement; the number of rows it changed."""
    return admin.execute(statement).rowcount


def vectors(table: str) -> tuple[str, str, str]:
    """Insert, update and delete a vector of the extra chunk in one vectors table."""
    return (
        f"INSERT INTO remitops.{table} (chunk_id, document_id, embedding)"  # noqa: S608
        " SELECT id, document_id, array_fill(0.1::real, ARRAY[1536])::extensions.vector"
        " FROM remitops.chunks WHERE ordinal = 1000",
        f"UPDATE remitops.{table} SET embedded_at = now()"  # noqa: S608
        f" WHERE chunk_id IN ({EXTRA_CHUNK_IDS})",
        f"DELETE FROM remitops.{table} WHERE chunk_id IN ({EXTRA_CHUNK_IDS})",  # noqa: S608
    )


@dataclass(frozen=True)
class Table:
    """Writes to one table, each ending in a WHERE clause, so that `AND false` matches no row."""

    name: str
    insert: str
    update: str
    delete: str
    prepare: tuple[str, ...] = ()  # rows the writes need, made before the count starts


TABLES = [
    Table(
        "documents",
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT id, 'extra.md', 'Extra', 'internal', 'storefront', repeat('b', 64)"
        " FROM remitops.sources WHERE true",
        "UPDATE remitops.documents SET title = 'Extra, renamed' WHERE path = 'extra.md'",
        # It has no chunk and no access entry: the cascades it starts change no row.
        "DELETE FROM remitops.documents WHERE path = 'extra.md'",
    ),
    Table(
        "document_acl",
        "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
        " SELECT id, 'team', 'extra-team' FROM remitops.documents WHERE true",
        "UPDATE remitops.document_acl SET grantee = 'extra-team-2' WHERE grantee = 'extra-team'",
        "DELETE FROM remitops.document_acl WHERE grantee = 'extra-team-2'",
    ),
    Table(
        "chunks",
        EXTRA_CHUNK,
        "UPDATE remitops.chunks SET content = 'an extra chunk, edited' WHERE ordinal = 1000",
        "DELETE FROM remitops.chunks WHERE ordinal = 1000",  # no vector: its cascade changes none
    ),
    Table(
        "embedding_models",
        "INSERT INTO remitops.embedding_models (provider, model, dimensions, table_name)"
        " SELECT 'tei', 'extra-model', 8, 'embeddings_extra_model' WHERE true",
        "UPDATE remitops.embedding_models SET revision = 'r2' WHERE model = 'extra-model'",
        "DELETE FROM remitops.embedding_models WHERE model = 'extra-model'",
    ),
    Table(SMALL_TABLE, *vectors(SMALL_TABLE), prepare=(EXTRA_CHUNK,)),
    Table(LARGE_TABLE, *vectors(LARGE_TABLE), prepare=(EXTRA_CHUNK,)),
]
IDS = [table.name for table in TABLES]


@pytest.fixture
async def ingested(admin: Conn, engine: AsyncEngine) -> None:
    """One source ingested: documents, their access entries and chunks, and no vector."""
    await run(engine, checkout())


# --- The number itself ---------------------------------------------------------------------------


def test_after_migrating_there_is_one_generation_and_it_is_zero(
    admin: Conn, registered: BootstrapSettings
) -> None:
    rows = admin.execute("SELECT id, generation FROM remitops.corpus_state").fetchall()

    assert rows == [(1, 0)]


@pytest.mark.parametrize(
    ("row_id", "refused"),
    [(1, psycopg.errors.UniqueViolation), (2, psycopg.errors.CheckViolation)],
    ids=["same-id", "another-id"],
)
def test_there_is_never_a_second_generation(
    admin: Conn, registered: BootstrapSettings, row_id: int, refused: type[Exception]
) -> None:
    with pytest.raises(refused):
        admin.execute(
            "INSERT INTO remitops.corpus_state (id, generation) VALUES (%s, 0)", (row_id,)
        )


# --- Every change moves it once, and no change does not move it ----------------------------------


@pytest.mark.parametrize("table", TABLES, ids=IDS)
async def test_each_insert_update_and_delete_moves_it_by_one(
    admin: Conn, ingested: None, table: Table
) -> None:
    for statement in table.prepare:
        admin.execute(statement)
    start = generation(admin)

    for step, statement in enumerate((table.insert, table.update, table.delete), start=1):
        assert changed(admin, statement) > 0, statement
        assert generation(admin) == start + step, statement


@pytest.mark.parametrize("table", TABLES, ids=IDS)
async def test_a_statement_that_changes_no_row_does_not_move_it(
    admin: Conn, ingested: None, table: Table
) -> None:
    for statement in table.prepare:
        admin.execute(statement)
    admin.execute(table.insert)  # a row for the update and the delete to miss
    start = generation(admin)

    for statement in (table.insert, table.update, table.delete):
        assert changed(admin, f"{statement} AND false") == 0, statement

    assert generation(admin) == start


async def test_one_statement_changing_many_rows_moves_it_once(admin: Conn, ingested: None) -> None:
    start = generation(admin)

    rows = changed(admin, "UPDATE remitops.document_acl SET grantee = grantee WHERE true")

    assert rows > 1
    assert generation(admin) == start + 1


async def test_a_write_rolled_back_leaves_it_where_it_was(admin: Conn, ingested: None) -> None:
    start = generation(admin)

    with admin.transaction(force_rollback=True):
        admin.execute(TABLES[0].insert)
        assert generation(admin) == start + 1  # the writer sees its own change

    assert generation(admin) == start


async def test_a_reader_sees_the_new_number_only_with_the_change_it_describes(
    admin: Conn, ingested: None, registered: BootstrapSettings
) -> None:
    start = generation(admin)
    with (
        psycopg.connect(registered.conninfo()) as writer,
        psycopg.connect(
            registered.conninfo(), user=APP_ROLE, password=APP_PASSWORD, autocommit=True
        ) as reader,
    ):
        writer.execute(TABLES[0].insert)
        assert generation(reader) == start  # not committed: neither the change nor the number

        writer.commit()
        assert generation(reader) == start + 1


# --- What the real writers do -------------------------------------------------------------------


async def test_an_ingestion_moves_it_and_a_run_that_finds_nothing_new_does_not(
    admin: Conn, engine: AsyncEngine, registered: BootstrapSettings
) -> None:
    start = generation(admin)

    await run(engine, checkout())
    after_first = generation(admin)
    await run(engine, checkout())
    after_second = generation(admin)
    await run(engine, checkout(CHECKOUT + b"\n## Rollback\n\nRoll the release back.\n"))

    assert after_first > start
    assert after_second == after_first  # ADR-0005, decision 8
    assert generation(admin) > after_second


async def test_embedding_moves_it_and_a_run_with_nothing_to_embed_does_not(
    admin: Conn, engine: AsyncEngine, ingested: None
) -> None:
    start = generation(admin)

    await embed(engine, Provider(admin))
    after_first = generation(admin)
    await embed(engine, Provider(admin))

    assert after_first > start
    assert generation(admin) == after_first


async def test_a_model_switch_moves_it(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine
) -> None:
    await filled(admin, engine)
    start = generation(admin)

    await switch(migrator, engine, "text-embedding-3-large")

    assert generation(admin) == start + 2  # one statement clears the active flag, one sets it


async def test_a_switch_meeting_a_writer_that_holds_the_number_is_refused_as_busy(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine, ingest_conn: Conn
) -> None:
    # The embed job has removed a vector and not yet committed: its transaction holds the
    # generation's row, which the switch's own write must wait for. It gives up within its lock
    # timeout, changes nothing, and is worth retrying.
    await filled(admin, engine)
    start = generation(admin)
    ingest_conn.execute(
        f"DELETE FROM remitops.{SMALL_TABLE}"  # noqa: S608
        f" WHERE chunk_id = (SELECT chunk_id FROM remitops.{SMALL_TABLE} LIMIT 1)"
    )

    with pytest.raises(SwitchError, match="busy") as refused:
        await switch(migrator, engine, "text-embedding-3-large", lock_timeout_ms=200)

    ingest_conn.rollback()
    assert refused.value.temporary is True
    assert generation(admin) == start
    active = admin.execute("SELECT model FROM remitops.embedding_models WHERE is_active")
    assert active.fetchall() == [("text-embedding-3-small",)]


# --- Every table a search reads is counted --------------------------------------------------------


def triggers(admin: Conn, table: str) -> set[tuple[str, str, str, str]]:
    rows = admin.execute(
        "SELECT event_manipulation, action_timing, action_orientation, action_statement"
        " FROM information_schema.triggers"
        " WHERE event_object_schema = 'remitops' AND event_object_table = %s",
        (table,),
    ).fetchall()
    return {(str(e), str(t), str(o), str(s)) for e, t, o, s in rows if "corpus_generation" in s}


EXPECTED = {(event, "AFTER", "STATEMENT", BUMP) for event in EVENTS}


def embeddings_tables(admin: Conn) -> tuple[set[str], set[str]]:
    """The embeddings tables that exist, and those the registry names."""
    existing = admin.execute(
        "SELECT tablename FROM pg_tables"
        " WHERE schemaname = 'remitops' AND tablename LIKE 'embeddings\\_%'"
    ).fetchall()
    named = admin.execute("SELECT table_name FROM remitops.embedding_models").fetchall()
    return {str(t) for (t,) in existing}, {str(t) for (t,) in named}


def test_every_table_a_search_depends_on_has_its_three_triggers(
    admin: Conn, registered: BootstrapSettings
) -> None:
    existing, named = embeddings_tables(admin)

    assert existing == named == {SMALL_TABLE, LARGE_TABLE}
    for table in (*FIXED_TABLES, *sorted(existing)):
        assert triggers(admin, table) == EXPECTED, table


async def test_a_vectors_table_made_for_a_new_model_is_counted_as_well(
    admin: Conn, ingested: None
) -> None:
    # As a migration adding a model makes it: the table, then its triggers.
    table = "embeddings_extra_model_1536"
    for statement in (*create(table, 1536), *counted(table)):
        admin.execute(statement)
    admin.execute(EXTRA_CHUNK)
    start = generation(admin)

    insert, _, delete = vectors(table)
    admin.execute(insert)
    admin.execute(delete)

    assert triggers(admin, table) == EXPECTED
    assert generation(admin) == start + 2


# --- Nobody moves it by hand ------------------------------------------------------------------


@pytest.fixture(
    params=[(APP_ROLE, APP_PASSWORD), (INGEST_ROLE, INGEST_PASSWORD)],
    ids=["application", "ingestion"],
)
def other(request: pytest.FixtureRequest, registered: BootstrapSettings) -> Iterator[Conn]:
    role, password = request.param
    with psycopg.connect(
        registered.conninfo(), user=role, password=password, autocommit=True
    ) as connection:
        yield connection


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE remitops.corpus_state SET generation = 0",
        "UPDATE remitops.corpus_state SET generation = generation + 1",
        "INSERT INTO remitops.corpus_state (id, generation) VALUES (1, 0)",
        "DELETE FROM remitops.corpus_state",
        "SELECT remitops.corpus_generation_bump()",
    ],
    ids=["reset", "raise", "insert", "delete", "call-the-function"],
)
def test_no_role_that_runs_the_app_or_ingestion_may_change_it(
    admin: Conn, other: Conn, statement: str
) -> None:
    start = generation(admin)

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        other.execute(statement)

    assert generation(admin) == start


def test_the_app_may_read_it(admin: Conn, registered: BootstrapSettings) -> None:
    # Its searches will put it in every cache key (S2-11).
    with psycopg.connect(
        registered.conninfo(), user=APP_ROLE, password=APP_PASSWORD, autocommit=True
    ) as app:
        assert generation(app) == generation(admin)


def test_the_ingest_role_may_not_even_read_it(registered: BootstrapSettings) -> None:
    # The triggers move it as their owner, so a writer needs no right on it at all.
    with (
        psycopg.connect(
            registered.conninfo(), user=INGEST_ROLE, password=INGEST_PASSWORD, autocommit=True
        ) as ingest,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        ingest.execute("SELECT generation FROM remitops.corpus_state")
