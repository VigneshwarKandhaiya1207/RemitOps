"""The registry of sources: who owns each source and who may read it, checked on every write.

Revision ID: 0007
Revises: 0006

setup writes the registry from sources/sources.yaml as the migrator (remitops.knowledge.registry).
Nobody else may change it: the ingest role and the application lose INSERT, UPDATE and DELETE on
sources, and source_readers is readable by the ingest role alone.

The ingest role's rules from 0006 allowed every row it wrote. They now check each row against
the registry, so even with its credentials nobody can grant a runbook to an extra reader:

- documents: owner team and classification must be the source's;
- document_acl: the entry must name one of the source's readers.

Removing a source removes its documents, and with them their access entries and chunks. Foreign
key actions are not filtered by row-level security, so the migrator can remove documents it
cannot see. The registry replaces a source whose access changed for the same reason: documents
written for the old readers must not stay readable under them.

Adding the NOT NULL columns fails on a database that already has sources. None is written before
this migration, so that failure would mean something wrote sources outside the registry.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

UPGRADE = (
    "ALTER TABLE remitops.sources ADD COLUMN owner_team text NOT NULL CHECK (owner_team <> '')",
    "ALTER TABLE remitops.sources ADD COLUMN classification text NOT NULL"
    " CHECK (classification IN ('public', 'internal', 'confidential'))",
    "COMMENT ON COLUMN remitops.sources.revision IS"
    " 'The commit pinned in sources.yaml, which ingestion fetches.'",
    """
    CREATE TABLE remitops.source_readers (
        source_id uuid NOT NULL REFERENCES remitops.sources (id) ON DELETE CASCADE,
        -- No principal: a source is read by teams and roles, never by a named person.
        grantee_type text NOT NULL CHECK (grantee_type IN ('team', 'role')),
        grantee text NOT NULL CHECK (grantee <> ''),
        PRIMARY KEY (source_id, grantee_type, grantee)
    )
    """,
    # Removing a source removes its documents; 0004 refused it while documents remained.
    "ALTER TABLE remitops.documents DROP CONSTRAINT documents_source_id_fkey",
    "ALTER TABLE remitops.documents ADD CONSTRAINT documents_source_id_fkey"
    " FOREIGN KEY (source_id) REFERENCES remitops.sources (id) ON DELETE CASCADE",
    # Only the migrator writes the registry.
    "REVOKE INSERT, UPDATE, DELETE ON remitops.sources FROM remitops_ingest, remitops_app",
    # The baseline's default privileges gave the application every right on the new table.
    "REVOKE ALL ON remitops.source_readers FROM remitops_app",
    "GRANT SELECT ON remitops.source_readers TO remitops_ingest",
    # Rules that check each written row against the registry, for the ingest role only.
    "DROP POLICY documents_ingest ON remitops.documents",
    """
    CREATE POLICY documents_ingest ON remitops.documents FOR ALL TO remitops_ingest
    USING (true)
    WITH CHECK (
        EXISTS (
            SELECT 1 FROM remitops.sources s
            WHERE s.id = documents.source_id
              AND s.owner_team = documents.owner_team
              AND s.classification = documents.classification
        )
    )
    """,
    "DROP POLICY document_acl_ingest ON remitops.document_acl",
    """
    CREATE POLICY document_acl_ingest ON remitops.document_acl FOR ALL TO remitops_ingest
    USING (true)
    WITH CHECK (
        EXISTS (
            SELECT 1 FROM remitops.documents d
            JOIN remitops.source_readers r ON r.source_id = d.source_id
            WHERE d.id = document_acl.document_id
              AND r.grantee_type = document_acl.grantee_type
              AND r.grantee = document_acl.grantee
        )
    )
    """,
)

DOWNGRADE = (
    "DROP POLICY document_acl_ingest ON remitops.document_acl",
    "CREATE POLICY document_acl_ingest ON remitops.document_acl FOR ALL TO remitops_ingest"
    " USING (true) WITH CHECK (true)",
    "DROP POLICY documents_ingest ON remitops.documents",
    "CREATE POLICY documents_ingest ON remitops.documents FOR ALL TO remitops_ingest"
    " USING (true) WITH CHECK (true)",
    "GRANT INSERT, UPDATE, DELETE ON remitops.sources TO remitops_ingest, remitops_app",
    "ALTER TABLE remitops.documents DROP CONSTRAINT documents_source_id_fkey",
    "ALTER TABLE remitops.documents ADD CONSTRAINT documents_source_id_fkey"
    " FOREIGN KEY (source_id) REFERENCES remitops.sources (id)",
    "DROP TABLE remitops.source_readers",
    "COMMENT ON COLUMN remitops.sources.revision IS NULL",
    "ALTER TABLE remitops.sources DROP COLUMN classification",
    "ALTER TABLE remitops.sources DROP COLUMN owner_team",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
