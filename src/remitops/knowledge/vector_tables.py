"""The statements that make and remove an embedding model's vectors table (S2-7c, ADR-0008).

Only migrations run them: no role that runs at request time can create a table. Each model's
table is made the same way as migration 0013 made the first by hand, which
tests/integration/test_switch_model.py checks column for column and rule for rule:

- one vector per chunk, of exactly the model's dimensions (the type refuses any other), naming
  the chunk and its document through a foreign key on both, removed with its chunk;
- an HNSW index for cosine distance;
- row-level security forced: a user reads a vector when they read its document, the ingest role
  every one; the ingest role may add and remove vectors but never update one, and the
  application may only read.

counted() adds the triggers that move the corpus generation (S2-10), for create()'s tables and the
other tables a search reads; drop() removes them with the table.

Migrations that use these keep their result, so the statements are never changed in place: a
different table needs a new function.
"""

import re

_TABLE = re.compile(r"embeddings_[a-z0-9_]+")
HNSW_MAX_DIMENSIONS = 2000  # pgvector indexes at most this many with HNSW
# Postgres keeps names to 63 bytes and silently shortens a longer one, so a constraint or index
# would no longer name its table. Every name made here is the table's plus a suffix, the longest
# "_chunk_fkey" (11), so the table's name may have at most 52.
MAX_TABLE_NAME = 63 - len("_chunk_fkey")


def checked(table: str) -> str:
    """The name, if it is a plain embeddings table name; ValueError otherwise. Code that puts a
    name read from the registry into SQL checks it here first."""
    if not _TABLE.fullmatch(table):
        raise ValueError(f"{table!r} is not an embeddings table name (embeddings_[a-z0-9_]+)")
    if len(table) > MAX_TABLE_NAME:
        raise ValueError(
            f"the table name {table!r} has {len(table)} characters, over {MAX_TABLE_NAME}:"
            " the names made from it would be shortened"
        )
    return table


def create(table: str, dimensions: int) -> tuple[str, ...]:
    """The statements that make the table. Raises ValueError for a name or size it cannot take."""
    checked(table)
    if not 1 <= dimensions <= HNSW_MAX_DIMENSIONS:
        raise ValueError(f"{dimensions} dimensions: HNSW indexes 1 to {HNSW_MAX_DIMENSIONS}")
    return (
        f"""
    CREATE TABLE remitops.{table} (
        chunk_id uuid PRIMARY KEY,
        document_id uuid NOT NULL,
        embedding extensions.vector({dimensions}) NOT NULL,
        embedded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT {table}_chunk_fkey FOREIGN KEY (document_id, chunk_id)
            REFERENCES remitops.chunks (document_id, id) ON DELETE CASCADE
    )
    """,
        f"CREATE INDEX {table}_document ON remitops.{table} (document_id)",
        f"CREATE INDEX {table}_hnsw ON remitops.{table}"
        " USING hnsw (embedding extensions.vector_cosine_ops)",
        f"ALTER TABLE remitops.{table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE remitops.{table} FORCE ROW LEVEL SECURITY",
        f"""
    CREATE POLICY {table}_read ON remitops.{table} FOR SELECT TO remitops_app USING (
        EXISTS (SELECT 1 FROM remitops.documents d WHERE d.id = {table}.document_id)
    )
    """,  # noqa: S608
        f"CREATE POLICY {table}_ingest ON remitops.{table} FOR ALL TO remitops_ingest"
        " USING (true) WITH CHECK (true)",
        # The baseline's default privileges gave the application every right on the table.
        f"REVOKE INSERT, UPDATE, DELETE ON remitops.{table} FROM remitops_app",
        f"GRANT SELECT, INSERT, DELETE ON remitops.{table} TO remitops_ingest",
    )


# The tables other than the vectors tables that a search result depends on (S2-10).
COUNTED_TABLES = ("documents", "document_acl", "chunks", "embedding_models")
GENERATION_BUMP = "remitops.corpus_generation_bump()"  # migration 0015


def counted(table: str) -> tuple[str, ...]:
    """The statements that make every change to the table move the corpus generation (S2-10).

    Three statement-level triggers, one per event, as a trigger with a transition table may have
    only one. Each passes the rows its statement changed as `changed`, and the function moves the
    generation by one only if there are any. A migration that makes a vectors table with create()
    runs these after it. The names end in at most 11 characters, as MAX_TABLE_NAME allows.
    """
    if table not in COUNTED_TABLES:
        checked(table)
    return tuple(
        f"CREATE TRIGGER {table}_gen_{event.lower()} AFTER {event} ON remitops.{table}"
        f" REFERENCING {kept} TABLE AS changed"
        f" FOR EACH STATEMENT EXECUTE FUNCTION {GENERATION_BUMP}"
        for event, kept in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
    )


def drop(table: str) -> tuple[str, ...]:
    """The statement that removes the table, with its vectors, indexes and rules."""
    return (f"DROP TABLE remitops.{checked(table)}",)
