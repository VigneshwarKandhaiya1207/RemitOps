"""The knowledge tables: sources, documents, who may read them, and their chunks.

Revision ID: 0004
Revises: 0003

Row-level security is on and forced for every table that holds content, with no rules yet: until
the rules exist (S2-3), the application reads nothing, and neither does the owner. A forgotten
rule then means that nobody sees a document, never that everybody does.

Access comes only from document_acl. A document's classification describes it, and decides
nothing. sources holds only names, addresses and licences, so it has no row-level security.

A source is open_source, with the SPDX licence it is used under, or internal: the company's own
runbooks, which it owns and which therefore have no licence. Requiring one would only make
someone invent it.
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UPGRADE = (
    """
    CREATE TABLE remitops.sources (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        name text NOT NULL UNIQUE CHECK (name <> ''),
        kind text NOT NULL CHECK (kind IN ('open_source', 'internal')),
        url text NOT NULL CHECK (url <> ''),
        licence text CHECK (licence <> ''),  -- SPDX identifier, such as Apache-2.0
        -- The version last fetched, such as a Git commit. Unknown until the first fetch.
        revision text CHECK (revision <> ''),
        created_at timestamptz NOT NULL DEFAULT now(),
        -- Open-source content always has its licence; the company's own never invents one.
        CONSTRAINT sources_licence_matches_kind
            CHECK ((kind = 'open_source') = (licence IS NOT NULL))
    )
    """,
    """
    CREATE TABLE remitops.documents (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        source_id uuid NOT NULL REFERENCES remitops.sources (id),
        path text NOT NULL CHECK (path <> ''),  -- where the document lives within its source
        title text NOT NULL,
        classification text NOT NULL
            CHECK (classification IN ('public', 'internal', 'confidential')),
        owner_team text NOT NULL CHECK (owner_team <> ''),
        version integer NOT NULL DEFAULT 1 CHECK (version > 0),
        content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),  -- SHA-256
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        -- A new version updates the row; it never becomes a second document.
        UNIQUE (source_id, path)
    )
    """,
    """
    CREATE TABLE remitops.document_acl (
        document_id uuid NOT NULL REFERENCES remitops.documents (id) ON DELETE CASCADE,
        grantee_type text NOT NULL CHECK (grantee_type IN ('team', 'role', 'principal')),
        grantee text NOT NULL CHECK (grantee <> ''),  -- a team, a role, or a person's subject
        PRIMARY KEY (document_id, grantee_type, grantee)
    )
    """,
    """
    CREATE TABLE remitops.chunks (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        document_id uuid NOT NULL REFERENCES remitops.documents (id) ON DELETE CASCADE,
        ordinal integer NOT NULL CHECK (ordinal >= 0),  -- its place in the document
        heading_path text[] NOT NULL DEFAULT '{}',
        content text NOT NULL CHECK (content <> ''),
        -- The full-text half of hybrid search. Postgres keeps it in step with the content.
        tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
        UNIQUE (document_id, ordinal)
    )
    """,
    "CREATE INDEX chunks_tsv ON remitops.chunks USING gin (tsv)",
    *(
        statement
        for table in ("documents", "document_acl", "chunks")
        for statement in (
            f"ALTER TABLE remitops.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE remitops.{table} FORCE ROW LEVEL SECURITY",  # the owner too
        )
    ),
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for table in ("chunks", "document_acl", "documents", "sources"):
        op.execute(f"DROP TABLE remitops.{table}")
