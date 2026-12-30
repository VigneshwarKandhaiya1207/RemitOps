"""The embedding model registry, and the vectors of the active model's chunks (S2-7b, ADR-0008).

Revision ID: 0013
Revises: 0012

- embedding_models: each model's provider, name, revision, dimensions and table, and which one
  is active. At most one is active, which a partial unique index enforces. Only the migrator
  writes it; the application and the ingest role read it. This migration registers OpenAI's
  text-embedding-3-small at 1,536 dimensions as active (ADR-0009). Switching models is S2-7c.
- embeddings_text_embedding_3_small: one vector per chunk, of exactly 1,536 dimensions (the
  type refuses any other), with an HNSW index for cosine distance. A vector names its chunk and
  the chunk's document, and the foreign key names both, so a vector can never point at another
  runbook's chunk; it is removed with its chunk.
- A chunk's text is never rewritten (a change is a removal and an addition), so a vector is never
  rewritten either: remitops_ingest may add and remove vectors, never update one.
- Row-level security is forced, with the rules chunks have: a user reads a vector when they read
  its document (0005), the ingest role every one (0006). The application may only read.

The vector type and its operator class live in the extensions schema, as Supabase keeps them.
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

REGISTRY = "embedding_models"
VECTORS = "embeddings_text_embedding_3_small"

UPGRADE = (
    f"""
    CREATE TABLE remitops.{REGISTRY} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        provider text NOT NULL CHECK (provider IN ('openai', 'tei')),
        model text NOT NULL CHECK (model <> ''),
        revision text CHECK (revision <> ''),
        dimensions integer NOT NULL CHECK (dimensions BETWEEN 1 AND 2000),
        table_name text NOT NULL UNIQUE CHECK (table_name ~ '^embeddings_[a-z0-9_]+$'),
        is_active boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT {REGISTRY}_model UNIQUE NULLS NOT DISTINCT
            (provider, model, revision, dimensions)
    )
    """,
    f"CREATE UNIQUE INDEX {REGISTRY}_one_active ON remitops.{REGISTRY} (is_active) WHERE is_active",
    # Registered before row-level security is forced on the table, which binds the migrator too.
    f"""
    INSERT INTO remitops.{REGISTRY} (provider, model, revision, dimensions, table_name, is_active)
    VALUES ('openai', 'text-embedding-3-small', NULL, 1536, '{VECTORS}', true)
    """,  # noqa: S608
    f"ALTER TABLE remitops.{REGISTRY} ENABLE ROW LEVEL SECURITY",
    f"ALTER TABLE remitops.{REGISTRY} FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY {REGISTRY}_read ON remitops.{REGISTRY} FOR SELECT"
    " TO remitops_app, remitops_ingest USING (true)",
    # The baseline's default privileges gave the application every right on the table.
    f"REVOKE INSERT, UPDATE, DELETE ON remitops.{REGISTRY} FROM remitops_app",
    f"GRANT SELECT ON remitops.{REGISTRY} TO remitops_ingest",
    f"""
    CREATE TABLE remitops.{VECTORS} (
        chunk_id uuid PRIMARY KEY,
        document_id uuid NOT NULL,
        embedding extensions.vector(1536) NOT NULL,
        embedded_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (document_id, chunk_id)
            REFERENCES remitops.chunks (document_id, id) ON DELETE CASCADE
    )
    """,
    f"CREATE INDEX {VECTORS}_document ON remitops.{VECTORS} (document_id)",
    f"CREATE INDEX {VECTORS}_hnsw ON remitops.{VECTORS}"
    " USING hnsw (embedding extensions.vector_cosine_ops)",
    f"ALTER TABLE remitops.{VECTORS} ENABLE ROW LEVEL SECURITY",
    f"ALTER TABLE remitops.{VECTORS} FORCE ROW LEVEL SECURITY",
    f"""
    CREATE POLICY {VECTORS}_read ON remitops.{VECTORS} FOR SELECT TO remitops_app USING (
        EXISTS (SELECT 1 FROM remitops.documents d WHERE d.id = {VECTORS}.document_id)
    )
    """,  # noqa: S608
    f"CREATE POLICY {VECTORS}_ingest ON remitops.{VECTORS} FOR ALL TO remitops_ingest"
    " USING (true) WITH CHECK (true)",
    f"REVOKE INSERT, UPDATE, DELETE ON remitops.{VECTORS} FROM remitops_app",
    f"GRANT SELECT, INSERT, DELETE ON remitops.{VECTORS} TO remitops_ingest",
)

DOWNGRADE = (
    f"DROP TABLE remitops.{VECTORS}",
    f"DROP TABLE remitops.{REGISTRY}",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
