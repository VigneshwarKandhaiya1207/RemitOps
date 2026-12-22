"""Row-level security rules for the knowledge tables: who may read which runbook.

Revision ID: 0005
Revises: 0004

The rules form a chain, so the check that names a reader exists only once:

- document_acl: a user sees an access entry when it names one of their teams, one of their roles
  or them, and when what they may do includes runbook.read. remitops.capabilities is what
  effective() allows, so an admin who also holds another role reads nothing, as in the code.
- documents: a user sees a document when they see one of its access entries.
- chunks: a user sees a chunk when they see its document.

The rules inside each rule are themselves filtered by row-level security: that is what makes the
chain work, and the forced row-level security from 0004 is what keeps it from being bypassed.
A user therefore never learns which other teams may read a document.

Only reading has rules. The application's right to add, change or remove rows in these tables is
taken away as well, so a write fails loudly instead of changing nothing in silence; who may write
is decided with ingestion (S2-5).
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

TABLES = ("documents", "document_acl", "chunks")


def _listed(setting: str) -> str:
    # NULL if never set in this session, which matches nothing; '' gives an empty list.
    return f"string_to_array(current_setting('remitops.{setting}', true), ',')"


UPGRADE = (
    f"""
    CREATE POLICY document_acl_read ON remitops.document_acl FOR SELECT TO remitops_app USING (
        'runbook.read' = ANY ({_listed("capabilities")})
        AND (
               (grantee_type = 'team'      AND grantee = ANY ({_listed("teams")}))
            OR (grantee_type = 'role'      AND grantee = ANY ({_listed("roles")}))
            OR (grantee_type = 'principal' AND grantee = current_setting('remitops.subject', true))
        )
    )
    """,
    """
    CREATE POLICY documents_read ON remitops.documents FOR SELECT TO remitops_app USING (
        EXISTS (SELECT 1 FROM remitops.document_acl a WHERE a.document_id = documents.id)
    )
    """,
    """
    CREATE POLICY chunks_read ON remitops.chunks FOR SELECT TO remitops_app USING (
        EXISTS (SELECT 1 FROM remitops.documents d WHERE d.id = chunks.document_id)
    )
    """,
    *(f"REVOKE INSERT, UPDATE, DELETE ON remitops.{table} FROM remitops_app" for table in TABLES),
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"GRANT INSERT, UPDATE, DELETE ON remitops.{table} TO remitops_app")
    op.execute("DROP POLICY chunks_read ON remitops.chunks")
    op.execute("DROP POLICY documents_read ON remitops.documents")
    op.execute("DROP POLICY document_acl_read ON remitops.document_acl")
