"""What remitops_ingest may do: read and write the four knowledge tables, and nothing else.

Revision ID: 0006
Revises: 0005

The bootstrap creates the role with no rights. The schema's default privileges go to the
application only, so the ingest role gains nothing from a later table unless a migration says so.

Row-level security stays forced on documents, document_acl and chunks. The ingest role writes
for every team, so its rules allow every row, for it alone: the users' read rules from 0005 are
untouched. The alternative, BYPASSRLS, would reach every table, present and future, and the
bootstrap refuses it.
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TABLES = ("sources", "documents", "document_acl", "chunks")
WITH_ROW_SECURITY = ("documents", "document_acl", "chunks")

UPGRADE = (
    "GRANT USAGE ON SCHEMA remitops TO remitops_ingest",
    *(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON remitops.{table} TO remitops_ingest"
        for table in TABLES
    ),
    *(
        f"CREATE POLICY {table}_ingest ON remitops.{table} FOR ALL TO remitops_ingest"
        " USING (true) WITH CHECK (true)"
        for table in WITH_ROW_SECURITY
    ),
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for table in WITH_ROW_SECURITY:
        op.execute(f"DROP POLICY {table}_ingest ON remitops.{table}")
    for table in TABLES:
        op.execute(f"REVOKE ALL ON remitops.{table} FROM remitops_ingest")
    op.execute("REVOKE USAGE ON SCHEMA remitops FROM remitops_ingest")
