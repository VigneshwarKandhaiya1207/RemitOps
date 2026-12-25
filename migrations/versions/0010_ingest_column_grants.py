"""Ingestion may update only the columns a run writes, so it cannot move a row.

Revision ID: 0010
Revises: 0009

The row checks (0007) test what a row says: a document's owner team and classification are its
source's, and an access entry names one of its source's readers. They do not stop a written row
being moved to where other readers would see it:

- a document moved to another source of the same owner and classification kept the access
  entries of the first, so its old readers still saw it;
- a chunk moved to another document would be read by that document's readers.

So remitops_ingest loses UPDATE on these tables and gets it back only on the columns a run
writes (knowledge/ingest.py): a document's title, hash, keys, version and time, and a chunk's
place. A document's source, path, owner and classification, a chunk's document and text, and
every access entry are written once; a change is a removal and an addition, which the row checks
see. Postgres refuses the rest with insufficient_privilege.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

DOCUMENT_COLUMNS = "title, content_hash, chunking, redaction, version, updated_at"

UPGRADE = (
    "REVOKE UPDATE ON remitops.documents, remitops.chunks, remitops.document_acl"
    " FROM remitops_ingest",
    f"GRANT UPDATE ({DOCUMENT_COLUMNS}) ON remitops.documents TO remitops_ingest",
    "GRANT UPDATE (ordinal) ON remitops.chunks TO remitops_ingest",
)

DOWNGRADE = (
    f"REVOKE UPDATE ({DOCUMENT_COLUMNS}) ON remitops.documents FROM remitops_ingest",
    "REVOKE UPDATE (ordinal) ON remitops.chunks FROM remitops_ingest",
    "GRANT UPDATE ON remitops.documents, remitops.chunks, remitops.document_acl TO remitops_ingest",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
