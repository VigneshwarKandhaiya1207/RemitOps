"""A second embedding model, registered inactive, and the migrator's rule on the registry (S2-7c).

Revision ID: 0014
Revises: 0013

- OpenAI's text-embedding-3-large, shortened to 1,536 dimensions (HNSW indexes at most 2,000),
  is registered inactive with a table of its own, made by vector_tables.create() as 0013 made the
  first. The embed job fills it when the settings name it; search keeps reading the active one
  until the switch command makes it active (knowledge/switch_model.py).
- The first model's foreign key is renamed <table>_chunk_fkey, as vector_tables names every
  table's: the name Postgres chose for it would be shortened past 63 characters for a longer
  table name. Only the name changes.
- Row-level security is forced on the registry, so the migrator, which alone writes it, needs a
  rule of its own to read it, register a model and move the active flag. It gains nothing on
  chunks or vectors: it still reads none.
"""

from alembic import op

from remitops.knowledge.vector_tables import create, drop

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

TABLE = "embeddings_text_embedding_3_large_1536"

SMALL = "embeddings_text_embedding_3_small"
SMALL_FKEY = f"{SMALL}_document_id_chunk_id_fkey"  # as Postgres named it in 0013

UPGRADE = (
    f"ALTER TABLE remitops.{SMALL} RENAME CONSTRAINT {SMALL_FKEY} TO {SMALL}_chunk_fkey",
    "CREATE POLICY embedding_models_migrator ON remitops.embedding_models"
    " FOR ALL TO remitops_migrator USING (true) WITH CHECK (true)",
    *create(TABLE, 1536),
    f"""
    INSERT INTO remitops.embedding_models (provider, model, revision, dimensions, table_name)
    VALUES ('openai', 'text-embedding-3-large', NULL, 1536, '{TABLE}')
    """,  # noqa: S608
)

DOWNGRADE = (
    # The first model becomes active again if this one was: 0013 knows only that one.
    "UPDATE remitops.embedding_models SET is_active = false WHERE is_active",
    "UPDATE remitops.embedding_models SET is_active = true"
    " WHERE table_name = 'embeddings_text_embedding_3_small'",
    f"DELETE FROM remitops.embedding_models WHERE table_name = '{TABLE}'",  # noqa: S608
    *drop(TABLE),
    "DROP POLICY embedding_models_migrator ON remitops.embedding_models",
    f"ALTER TABLE remitops.{SMALL} RENAME CONSTRAINT {SMALL}_chunk_fkey TO {SMALL_FKEY}",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
