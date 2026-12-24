"""Chunks that can be reused: what made them, a hash of each, and full text over the headings.

Revision ID: 0009
Revises: 0008

ADR-0005: a document records the keys its chunks were made with, and each chunk the SHA-256 of
the text that is embedded, so a run chunks again only what changed and keeps the chunks whose
text did not.

- documents.chunking and documents.redaction: the chunking key (the chunker's version, its
  limits and the token counter) and the redaction version. NULL means never chunked, as for the
  documents written before this migration, which are therefore chunked on the next run.
- chunks.content_hash: SHA-256 of the heading text, a blank line and the content. chunks.
  heading_text: the heading path as one string, which the full-text index reads; a check keeps it
  equal to the path. A generated column cannot read heading_path itself, because array_to_string
  is not immutable.
- chunks.tsv now covers the headings, weighted A, and the content, weighted B, so an alert name
  in a heading ranks above a mention in the text.
- UNIQUE (document_id, ordinal) becomes deferrable, still checked at once unless a transaction
  defers it, so a run can renumber the chunks it keeps.

No chunk was written before this migration; any found are deleted, as their documents will be
chunked again anyway.
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

ARROW = " \u203a "  # the heading path's separator, as the chunker joins it

UPGRADE = (
    "DELETE FROM remitops.chunks",
    """
    ALTER TABLE remitops.documents
        ADD COLUMN chunking text CHECK (chunking <> ''),
        ADD COLUMN redaction text CHECK (redaction <> '')
    """,
    "ALTER TABLE remitops.chunks DROP COLUMN tsv",  # its index goes with it
    f"""
    ALTER TABLE remitops.chunks
        ADD COLUMN heading_text text NOT NULL
            CHECK (heading_text = array_to_string(heading_path, '{ARROW}')),
        ADD COLUMN content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{{64}}$'),
        ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('english', heading_text), 'A')
            || setweight(to_tsvector('english', content), 'B')
        ) STORED
    """,
    "CREATE INDEX chunks_tsv ON remitops.chunks USING gin (tsv)",
    """
    ALTER TABLE remitops.chunks
        DROP CONSTRAINT chunks_document_id_ordinal_key,
        ADD CONSTRAINT chunks_document_ordinal UNIQUE (document_id, ordinal)
            DEFERRABLE INITIALLY IMMEDIATE
    """,
)

DOWNGRADE = (
    "DELETE FROM remitops.chunks",
    """
    ALTER TABLE remitops.chunks
        DROP CONSTRAINT chunks_document_ordinal,
        ADD CONSTRAINT chunks_document_id_ordinal_key UNIQUE (document_id, ordinal)
    """,
    "ALTER TABLE remitops.chunks"
    " DROP COLUMN tsv, DROP COLUMN content_hash, DROP COLUMN heading_text",
    """
    ALTER TABLE remitops.chunks
        ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
    """,
    "CREATE INDEX chunks_tsv ON remitops.chunks USING gin (tsv)",
    "ALTER TABLE remitops.documents DROP COLUMN redaction, DROP COLUMN chunking",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
