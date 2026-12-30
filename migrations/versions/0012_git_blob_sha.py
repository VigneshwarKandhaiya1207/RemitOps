"""Each document records its file's Git blob hash, so an unchanged file is not downloaded again.

Revision ID: 0012
Revises: 0011

ADR-0005, decision 3. The tree at the pinned commit gives every file's blob hash before anything
is downloaded. A file whose hash, chunking key and redaction version all equal its document's
is not downloaded, parsed or written: the run that stored it downloaded it and checked its hash
against the same tree entry. Integrity still rests on that check for every file downloaded.

- documents.git_blob_sha: 40 hexadecimal digits (SHA-1), or 64 for a SHA-256 repository, lower
  case as Git writes them. NULL for every document stored before this migration: those files
  are downloaded once more, and their hash is filled in without a new version.
- remitops_ingest may update it, as the other columns a run writes (0010).
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

UPGRADE = (
    "ALTER TABLE remitops.documents ADD COLUMN git_blob_sha text"
    " CHECK (git_blob_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$')",
    "GRANT UPDATE (git_blob_sha) ON remitops.documents TO remitops_ingest",
)

DOWNGRADE = (
    "REVOKE UPDATE (git_blob_sha) ON remitops.documents FROM remitops_ingest",
    "ALTER TABLE remitops.documents DROP COLUMN git_blob_sha",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
