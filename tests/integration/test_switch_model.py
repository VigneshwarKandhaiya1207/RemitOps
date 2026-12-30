"""Switching the active embedding model against a real Postgres (S2-7c, ADR-0008).

A new model arrives by a migration, registered inactive with a table of its own made by
vector_tables.create() (0014: text-embedding-3-large shortened to 1,536 dimensions). The embed job
fills it while search keeps reading the active one. The switch then moves the active flag, and
only when every chunk has a vector in the new table.

The migrator writes the registry, but row-level security keeps it from reading any chunk or
vector (S2-1). So the switch holds the migrator's transaction open with chunks and the new table
locked against writes, checks completeness as remitops_ingest in a read-only transaction, then
moves the flag and writes the audit entry in the migrator's transaction. No chunk or vector can
be added or removed between the check and the switch.
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import psycopg
import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db_bootstrap import APP_ROLE, INGEST_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.knowledge.switch_model import Switched, SwitchError, switch_model
from tests.integration.conftest import (
    APP_PASSWORD,
    INGEST_PASSWORD,
    MIGRATOR_PASSWORD,
    url_for,
)
from tests.integration.test_embed_write import LARGE, Provider, chunk_texts, embed, stored
from tests.integration.test_ingest_write import Conn, audit, checkout, engine, registered, run

pytestmark = pytest.mark.integration

__all__ = ["engine", "registered"]  # fixtures, used by name

SMALL_TABLE = "embeddings_text_embedding_3_small"  # migration 0013, written by hand
LARGE_TABLE = "embeddings_text_embedding_3_large_1536"  # migration 0014, by vector_tables


@pytest.fixture
async def migrator(registered: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        url_for(registered, MIGRATOR_ROLE, MIGRATOR_PASSWORD), poolclass=sqlalchemy.NullPool
    )
    yield engine
    await engine.dispose()


@pytest.fixture
def ingest_conn(registered: BootstrapSettings) -> Iterator[Conn]:
    """The ingest role's own connection, in a transaction the test controls."""
    with psycopg.connect(
        registered.conninfo(), user=INGEST_ROLE, password=INGEST_PASSWORD
    ) as connection:
        yield connection


def active(admin: Conn) -> list[tuple[str, int]]:
    return admin.execute(
        "SELECT model, dimensions FROM remitops.embedding_models WHERE is_active"
    ).fetchall()


async def filled(admin: Conn, engine: AsyncEngine) -> None:
    """Chunks ingested, and both models' tables complete."""
    await run(engine, checkout())
    await embed(engine, Provider(admin))
    await embed(engine, Provider(admin, **LARGE))


async def switch(migrator: AsyncEngine, engine: AsyncEngine, model: str, **options: Any) -> Any:
    return await switch_model(migrator, engine, model, options.pop("dimensions", 1536), **options)


# --- The new model's table is made as the first one was ----------------------------------------


def shape(admin: Conn, table: str) -> dict[str, Any]:
    """Everything that makes the table what it is, with its own name written as T."""

    def named(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        return sorted(
            tuple(v.replace(table, "T") if isinstance(v, str) else v for v in row) for row in rows
        )

    where = (f"remitops.{table}",)
    return {
        "columns": named(
            admin.execute(
                "SELECT attname, format_type(atttypid, atttypmod), attnotnull,"
                " pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a"
                " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
                " WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
                where,
            ).fetchall()
        ),
        "constraints": named(
            admin.execute(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conrelid = %s::regclass",
                where,
            ).fetchall()
        ),
        "indexes": named(
            admin.execute(
                "SELECT indexname, indexdef FROM pg_indexes"
                " WHERE schemaname = 'remitops' AND tablename = %s",
                (table,),
            ).fetchall()
        ),
        "policies": named(
            admin.execute(
                "SELECT policyname, cmd, roles::text, qual, with_check FROM pg_policies"
                " WHERE schemaname = 'remitops' AND tablename = %s",
                (table,),
            ).fetchall()
        ),
        "security": admin.execute(
            "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner)"
            " FROM pg_class WHERE oid = %s::regclass",
            where,
        ).fetchall(),
        "grants": named(
            admin.execute(
                "SELECT grantee, string_agg(privilege_type, ',' ORDER BY privilege_type)"
                " FROM information_schema.role_table_grants"
                " WHERE table_schema = 'remitops' AND table_name = %s GROUP BY grantee",
                (table,),
            ).fetchall()
        ),
    }


def test_the_new_models_table_is_the_same_as_the_first_ones(
    admin: Conn, registered: BootstrapSettings
) -> None:
    large = shape(admin, LARGE_TABLE)

    assert large == shape(admin, SMALL_TABLE)
    # Qualified by its schema: the extension lives in `extensions`, as on Supabase, and that is
    # not on the administrator's search path.
    assert ("embedding", "extensions.vector(1536)", True, None) in large["columns"]


# --- Switching --------------------------------------------------------------------------------


async def test_a_complete_model_becomes_the_active_one_and_the_switch_is_audited(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine
) -> None:
    await filled(admin, engine)
    chunks = len(chunk_texts(admin))

    switched = await switch(migrator, engine, "text-embedding-3-large")

    assert switched == Switched(
        from_model="text-embedding-3-small",
        from_dimensions=1536,
        to_model="text-embedding-3-large",
        to_dimensions=1536,
        chunks=chunks,
    )
    assert active(admin) == [("text-embedding-3-large", 1536)]
    assert audit(admin)[-1] == (
        "knowledge.model_switched",
        None,
        {
            "from_model": "text-embedding-3-small",
            "from_dimensions": 1536,
            "to_model": "text-embedding-3-large",
            "to_dimensions": 1536,
            "chunks": chunks,
        },
    )


async def test_the_old_table_is_kept_so_switching_back_is_the_same_command(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine
) -> None:
    await filled(admin, engine)
    small = stored(admin)
    await switch(migrator, engine, "text-embedding-3-large")

    await switch(migrator, engine, "text-embedding-3-small")

    assert active(admin) == [("text-embedding-3-small", 1536)]
    assert stored(admin) == small  # never rewritten


async def test_a_model_missing_one_vector_is_refused_and_nothing_changes(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine
) -> None:
    await filled(admin, engine)
    admin.execute(
        f"DELETE FROM remitops.{LARGE_TABLE}"  # noqa: S608
        f" WHERE chunk_id = (SELECT chunk_id FROM remitops.{LARGE_TABLE} LIMIT 1)"
    )
    entries = len(audit(admin))

    with pytest.raises(SwitchError, match="1 of") as refused:
        await switch(migrator, engine, "text-embedding-3-large")

    assert refused.value.temporary is False
    assert active(admin) == [("text-embedding-3-small", 1536)]
    assert len(audit(admin)) == entries


async def test_an_empty_model_is_refused_before_any_chunk_exists_to_fill_it(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine
) -> None:
    # Nothing ingested yet: a switch would be complete by default, and is refused all the same,
    # so a switch never happens on an empty corpus by accident.
    with pytest.raises(SwitchError, match="no chunks"):
        await switch(migrator, engine, "text-embedding-3-large")

    assert active(admin) == [("text-embedding-3-small", 1536)]


@pytest.mark.parametrize(
    ("model", "dimensions", "problem"),
    [
        ("text-embedding-3-large", 3072, "not registered"),
        ("text-embedding-ada-002", 1536, "not registered"),
        ("text-embedding-3-small", 1536, "already active"),
    ],
    ids=["other-dimensions", "unregistered-model", "already-active"],
)
async def test_a_model_that_cannot_be_switched_to_is_refused(
    admin: Conn,
    engine: AsyncEngine,
    migrator: AsyncEngine,
    model: str,
    dimensions: int,
    problem: str,
) -> None:
    await filled(admin, engine)

    with pytest.raises(SwitchError, match=problem):
        await switch(migrator, engine, model, dimensions=dimensions)

    assert active(admin) == [("text-embedding-3-small", 1536)]


async def test_a_switch_waits_for_no_ingestion_and_is_refused_as_busy(
    admin: Conn, engine: AsyncEngine, migrator: AsyncEngine, ingest_conn: Conn
) -> None:
    # An ingestion writing chunks holds them; the switch would have to wait for it, so it gives
    # up within its lock timeout, changes nothing, and is worth retrying.
    await filled(admin, engine)
    ingest_conn.execute("LOCK TABLE remitops.chunks IN ROW EXCLUSIVE MODE")

    with pytest.raises(SwitchError, match="busy") as refused:
        await switch(migrator, engine, "text-embedding-3-large", lock_timeout_ms=200)

    ingest_conn.rollback()
    assert refused.value.temporary is True
    assert active(admin) == [("text-embedding-3-small", 1536)]


# --- Who may switch -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "password"),
    [(APP_ROLE, APP_PASSWORD), (INGEST_ROLE, INGEST_PASSWORD)],
    ids=["application", "ingestion"],
)
def test_no_role_but_the_migrator_may_move_the_active_flag(
    admin: Conn, registered: BootstrapSettings, role: str, password: str
) -> None:
    with (
        psycopg.connect(
            registered.conninfo(), user=role, password=password, autocommit=True
        ) as other,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        other.execute("UPDATE remitops.embedding_models SET is_active = NOT is_active")

    assert active(admin) == [("text-embedding-3-small", 1536)]


async def test_the_migrator_still_reads_no_chunk_and_no_vector(
    admin: Conn, engine: AsyncEngine, registered: BootstrapSettings
) -> None:
    # It may write the registry, and that is all it gains (S2-1).
    await filled(admin, engine)

    with psycopg.connect(
        registered.conninfo(), user=MIGRATOR_ROLE, password=MIGRATOR_PASSWORD
    ) as migrator:
        counts = migrator.execute(
            "SELECT (SELECT count(*) FROM remitops.chunks),"  # noqa: S608
            f" (SELECT count(*) FROM remitops.{SMALL_TABLE}),"
            f" (SELECT count(*) FROM remitops.{LARGE_TABLE}),"
            " (SELECT count(*) FROM remitops.embedding_models)"
        ).fetchone()

    assert counts == (0, 0, 0, 2)
