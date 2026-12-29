"""Sections and code units, and each chunk's links to the sections it covers and the code it holds.

Revision ID: 0011
Revises: 0010

ADR-0007, rules 5 and 7. A chunk is what search finds; a section is the text under one heading,
and a code unit one code block whole, with its steps, lead-in and output. The agent reads code
at its code unit, never at a part of it, so a command split over two chunks is never used half.

- sections and code_units: hashed like chunks and matched by hash, so an unchanged one keeps its
  row and ID. A code unit belongs to one section of its document.
- chunk_sections and chunk_code_units: a chunk covers one or more sections (short ones are
  merged) and holds part `part` of `parts` of each code unit in it.
- Every reference carries the document: (document_id, id) is unique in each table, and each
  foreign key names both columns. So a link joins rows of one document only, and a chunk can
  never lead a reader to another runbook's text, whatever wrote the row.
- Removing a document removes all of it; removing a chunk removes its links. A section cannot
  be removed while a code unit or a link still names it, nor a code unit while a link does:
  ingestion moves or unlinks them first, and a mistake fails instead of losing the link.
- Row-level security is forced, with the rules chunks have: a user reads a row when they read
  its document (0005), the ingest role every row (0006). The application may only read.
- remitops_ingest may add and remove rows, and update only a place: a section's or code unit's
  ordinal, and a code unit's section, within its document (as 0010 for chunks). Text, hashes and
  links are never rewritten: a change is a removal and an addition.

Every document stored before this migration has no sections or code units, so its chunking key
is cleared and the next run prepares it again. Its chunks are kept by hash; only the new rows
are written. Its version does not change: its runbook did not. The migrator owns documents but
is under its forced row-level security, so it lifts that for this one statement only, inside
this migration's transaction.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

ARROW = " \u203a "  # the heading path's separator, as the chunker joins it
HASH = "CHECK (content_hash ~ '^[0-9a-f]{64}$')"
TABLES = ("sections", "code_units", "chunk_sections", "chunk_code_units")
DOCUMENT = "document_id uuid NOT NULL REFERENCES remitops.documents (id) ON DELETE CASCADE"

UPGRADE = (
    "ALTER TABLE remitops.chunks ADD CONSTRAINT chunks_document_id UNIQUE (document_id, id)",
    f"""
    CREATE TABLE remitops.sections (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        {DOCUMENT},
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        heading_path text[] NOT NULL DEFAULT '{{}}',
        heading_text text NOT NULL CHECK (heading_text = array_to_string(heading_path, '{ARROW}')),
        content text NOT NULL CHECK (content <> ''),
        content_hash text NOT NULL {HASH},
        CONSTRAINT sections_document_ordinal UNIQUE (document_id, ordinal)
            DEFERRABLE INITIALLY IMMEDIATE,
        CONSTRAINT sections_document_id UNIQUE (document_id, id)
    )
    """,
    f"""
    CREATE TABLE remitops.code_units (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        {DOCUMENT},
        section_id uuid NOT NULL,
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        steps text[] NOT NULL DEFAULT '{{}}',
        lead_in text NOT NULL DEFAULT '',
        code text NOT NULL CHECK (code <> ''),
        output text NOT NULL DEFAULT '',
        content_hash text NOT NULL {HASH},
        CONSTRAINT code_units_section FOREIGN KEY (document_id, section_id)
            REFERENCES remitops.sections (document_id, id),
        CONSTRAINT code_units_document_ordinal UNIQUE (document_id, ordinal)
            DEFERRABLE INITIALLY IMMEDIATE,
        CONSTRAINT code_units_document_id UNIQUE (document_id, id)
    )
    """,
    "CREATE INDEX code_units_section ON remitops.code_units (section_id)",
    f"""
    CREATE TABLE remitops.chunk_sections (
        {DOCUMENT},
        chunk_id uuid NOT NULL,
        section_id uuid NOT NULL,
        PRIMARY KEY (chunk_id, section_id),
        FOREIGN KEY (document_id, chunk_id)
            REFERENCES remitops.chunks (document_id, id) ON DELETE CASCADE,
        FOREIGN KEY (document_id, section_id) REFERENCES remitops.sections (document_id, id)
    )
    """,
    "CREATE INDEX chunk_sections_section ON remitops.chunk_sections (section_id)",
    "CREATE INDEX chunk_sections_document ON remitops.chunk_sections (document_id)",
    f"""
    CREATE TABLE remitops.chunk_code_units (
        {DOCUMENT},
        chunk_id uuid NOT NULL,
        code_unit_id uuid NOT NULL,
        part integer NOT NULL,
        parts integer NOT NULL,
        PRIMARY KEY (chunk_id, code_unit_id),
        CHECK (1 <= part AND part <= parts),
        FOREIGN KEY (document_id, chunk_id)
            REFERENCES remitops.chunks (document_id, id) ON DELETE CASCADE,
        FOREIGN KEY (document_id, code_unit_id) REFERENCES remitops.code_units (document_id, id)
    )
    """,
    "CREATE INDEX chunk_code_units_code_unit ON remitops.chunk_code_units (code_unit_id)",
    "CREATE INDEX chunk_code_units_document ON remitops.chunk_code_units (document_id)",
    *(
        statement
        for table in TABLES
        for statement in (
            f"ALTER TABLE remitops.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE remitops.{table} FORCE ROW LEVEL SECURITY",
            # The table names are this file's constants, never input.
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
    ),
    "GRANT UPDATE (ordinal) ON remitops.sections TO remitops_ingest",
    "GRANT UPDATE (ordinal, section_id) ON remitops.code_units TO remitops_ingest",
    # Prepare every stored document again (see above).
    "ALTER TABLE remitops.documents NO FORCE ROW LEVEL SECURITY",
    "UPDATE remitops.documents SET chunking = NULL",
    "ALTER TABLE remitops.documents FORCE ROW LEVEL SECURITY",
)

DOWNGRADE = (
    *(f"DROP TABLE remitops.{table}" for table in reversed(TABLES)),
    "ALTER TABLE remitops.chunks DROP CONSTRAINT chunks_document_id",
    # The chunking keys cleared on upgrade stay cleared: the next run prepares each document
    # again, as it would have anyway.
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
