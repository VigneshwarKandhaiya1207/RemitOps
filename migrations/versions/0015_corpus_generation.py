"""The corpus generation, moved by the database on every change a search can depend on (S2-10).

Revision ID: 0015
Revises: 0014

- corpus_state holds one row, the generation, from 0. The retrieval cache (S2-11) will put it in
  every key, so after any change all older keys are unreachable at once (ADR-0006). It is a row
  raised inside the writer's transaction, not a sequence: a sequence moves before the commit and
  never rolls back, so a search could read the new number with the old data.
- corpus_generation_bump() raises it by one for a statement that changed any row, counted through
  the statement's transition table: a statement that changes none, such as an ingestion run's
  for an unchanged file, leaves it where it was (ADR-0005, decision 8). It runs as its owner, so
  no writer needs any right on the row: the ingest role has none, and the application, whose
  searches will read it, may only read it. Neither may call the function.
- Triggers on documents, access entries, chunks, the model registry and both vectors tables
  (vector_tables.counted()). TRUNCATE fires none of them: only the owner may truncate, and no
  code does.
"""

from alembic import op

from remitops.knowledge.vector_tables import COUNTED_TABLES, GENERATION_BUMP, counted

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

VECTORS = ("embeddings_text_embedding_3_small", "embeddings_text_embedding_3_large_1536")
TABLES = (*COUNTED_TABLES, *VECTORS)

UPGRADE = (
    """
    CREATE TABLE remitops.corpus_state (
        id smallint PRIMARY KEY CHECK (id = 1),
        generation bigint NOT NULL CHECK (generation >= 0)
    )
    """,
    "INSERT INTO remitops.corpus_state (id, generation) VALUES (1, 0)",
    # The baseline's default privileges gave the application every right on the table.
    "REVOKE ALL ON remitops.corpus_state FROM remitops_app, remitops_ingest",
    "GRANT SELECT ON remitops.corpus_state TO remitops_app",  # the searches, from S2-11
    f"""
    CREATE FUNCTION {GENERATION_BUMP} RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM changed) THEN
            UPDATE remitops.corpus_state SET generation = generation + 1 WHERE id = 1;
        END IF;
        RETURN NULL;
    END
    $$
    """,  # noqa: S608
    # The baseline's default privileges let the application call any new function.
    f"REVOKE ALL ON FUNCTION {GENERATION_BUMP} FROM PUBLIC, remitops_app, remitops_ingest",
    *(statement for table in TABLES for statement in counted(table)),
)

DOWNGRADE = (
    *(
        f"DROP TRIGGER {table}_gen_{event} ON remitops.{table}"
        for table in TABLES
        for event in ("insert", "update", "delete")
    ),
    f"DROP FUNCTION {GENERATION_BUMP}",
    "DROP TABLE remitops.corpus_state",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
