"""The ingestion role against a real Postgres: it writes runbooks within the registry, and
nothing else.

remitops_ingest is the only role that may add, change or remove documents. It may not change
the registry of sources and readers, which setup writes from sources/sources.yaml. Row-level
security stays forced, and the database checks every row it writes: a document's owner team and
classification must be its source's, and an access entry must name one of its source's readers.
So even with these credentials, nobody can grant a runbook to an extra team.

Nor can a written row be moved to where other readers would see it: the role may update only
the columns ingestion writes (migrations 0010 to 0012), never a document's source, a chunk's,
section's or code unit's document, their text, an access entry or a link.
"""

from collections.abc import Iterator

import psycopg
import pytest
import sqlalchemy
from psycopg.errors import InsufficientPrivilege
from psycopg.rows import TupleRow

from remitops.core.db_bootstrap import INGEST_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.knowledge.registry import sync_registry
from remitops.knowledge.sources import Source
from tests.integration.conftest import INGEST_PASSWORD, MIGRATOR_PASSWORD, url_for
from tests.integration.test_audit_log import login
from tests.integration.test_knowledge_tables import HASH, TABLES, WITH_CONTENT, count

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

COMMIT = "0123456789abcdef0123456789abcdef01234567"
REGISTERED = Source.model_validate(
    {
        "name": "storefront-runbooks",
        "kind": "internal",
        "repository": "example-org/storefront-runbooks",
        "commit": COMMIT,
        "folder": "runbooks",
        "owner_team": "storefront",
        "classification": "internal",
        "readers": {"teams": ["storefront"], "roles": ["auditor"]},
    }
)


# Same owner team and classification as REGISTERED, so the document check alone cannot tell the
# two apart: only the readers differ.
PLATFORM_ONLY = Source.model_validate(
    {
        **REGISTERED.model_dump(mode="json"),
        "name": "platform-runbooks",
        "repository": "example-org/platform-runbooks",
        "readers": {"teams": ["platform"]},
    }
)

# The embedding registry, which only the migrator writes, and each model's vectors, which
# ingestion adds and removes but never rewrites (migrations 0013 and 0014).
EMBEDDING_REGISTRY = "embedding_models"
VECTORS = ("embeddings_text_embedding_3_small", "embeddings_text_embedding_3_large_1536")

# What ingestion updates, and nothing else (migrations 0010 to 0012).
UPDATABLE = [
    ("chunks", "ordinal"),
    ("code_units", "ordinal"),
    ("code_units", "section_id"),
    ("documents", "chunking"),
    ("documents", "content_hash"),
    ("documents", "git_blob_sha"),
    ("documents", "redaction"),
    ("documents", "title"),
    ("documents", "updated_at"),
    ("documents", "version"),
    ("sections", "ordinal"),
]


def register(settings: BootstrapSettings, sources: list[Source]) -> None:
    """Write the registry as setup does: as the migrator, in one transaction."""
    url = url_for(settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD)
    engine = sqlalchemy.create_engine(url, poolclass=sqlalchemy.NullPool)
    try:
        with engine.begin() as connection:
            sync_registry(connection, sources)
    finally:
        engine.dispose()


@pytest.fixture
def registered(admin: Conn, migrated: BootstrapSettings) -> BootstrapSettings:
    register(migrated, [REGISTERED])
    return migrated


@pytest.fixture
def ingest(registered: BootstrapSettings) -> Iterator[Conn]:
    with psycopg.connect(
        registered.conninfo(), user=INGEST_ROLE, password=INGEST_PASSWORD, autocommit=True
    ) as connection:
        yield connection


def add_document(
    conn: Conn,
    *,
    owner_team: str = "storefront",
    classification: str = "internal",
    path: str = "runbooks/restart.md",
) -> str:
    row = conn.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT id, %s, 'Restart the checkout service', %s, %s, %s"
        " FROM remitops.sources WHERE name = %s RETURNING id",
        (path, classification, owner_team, HASH, REGISTERED.name),
    ).fetchone()
    assert row is not None
    return str(row[0])


def grant(conn: Conn, document: str, grantee_type: str, grantee: str) -> None:
    conn.execute(
        "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
        " VALUES (%s, %s, %s)",
        (document, grantee_type, grantee),
    )


def add_runbook(conn: Conn) -> str:
    """A document of the registered source, readable by the storefront team, with one chunk."""
    document = add_document(conn)
    grant(conn, document, "team", "storefront")
    conn.execute(
        "INSERT INTO remitops.chunks"
        " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
        " VALUES (%s, 0, ARRAY['Checkout', 'Restart'], %s, 'Restart the pods one at a time.',"
        " repeat('0', 64))",
        (document, "Checkout \u203a Restart"),
    )
    return document


# --- What the role may reach -------------------------------------------------------------------


def test_ingestion_may_write_documents_and_only_read_the_registry(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    # Read from the catalogue, so a grant added later on any table shows up here.
    tables = admin.execute(
        "SELECT table_name, string_agg(privilege_type, ',' ORDER BY privilege_type)"
        " FROM information_schema.role_table_grants WHERE grantee = %s GROUP BY table_name",
        (INGEST_ROLE,),
    ).fetchall()
    columns = admin.execute(
        "SELECT table_name, column_name, privilege_type FROM information_schema.column_privileges"
        " WHERE grantee = %s AND table_name <> ALL (%s) ORDER BY 1, 2, 3",
        (INGEST_ROLE, [*TABLES, "source_readers", EMBEDDING_REGISTRY, *VECTORS]),
    ).fetchall()
    # A table-wide grant shows on every column too, so only UPDATE is read here: it must be
    # granted column by column.
    updatable = admin.execute(
        "SELECT table_name, column_name FROM information_schema.column_privileges"
        " WHERE grantee = %s AND privilege_type = 'UPDATE' ORDER BY 1, 2",
        (INGEST_ROLE,),
    ).fetchall()

    assert dict(tables) == {
        "sources": "SELECT",
        "source_readers": "SELECT",
        **{table: "DELETE,INSERT,SELECT" for table in WITH_CONTENT},
        EMBEDDING_REGISTRY: "SELECT",
        **dict.fromkeys(VECTORS, "DELETE,INSERT,SELECT"),
    }
    assert updatable == UPDATABLE
    # Adding audit entries, and only the columns a writer may choose (migration 0008).
    assert columns == [
        ("audit_log", "details", "INSERT"),
        ("audit_log", "event", "INSERT"),
        ("audit_log", "subject", "INSERT"),
    ]


def test_ingestion_writes_a_runbook_and_sees_every_row(ingest: Conn) -> None:
    # The runbook is for the storefront team, and the ingest role says nobody is asking: it sees
    # the rows anyway, because it writes for every team.
    document = add_runbook(ingest)
    add_code(ingest, document)
    one_each = {**dict.fromkeys(WITH_CONTENT, 1), "sections": 2}  # add_code writes two sections
    assert {table: count(ingest, table) for table in WITH_CONTENT} == one_each

    ingest.execute(
        "UPDATE remitops.documents SET title = 'Restart checkout', version = 2 WHERE id = %s",
        (document,),
    )
    ingest.execute("DELETE FROM remitops.documents WHERE id = %s", (document,))

    assert {table: count(ingest, table) for table in WITH_CONTENT} == dict.fromkeys(WITH_CONTENT, 0)


# --- The database checks what it writes --------------------------------------------------------


def test_every_reader_the_registry_lists_may_be_granted(ingest: Conn) -> None:
    document = add_document(ingest)

    grant(ingest, document, "team", "storefront")
    grant(ingest, document, "role", "auditor")

    assert count(ingest, "document_acl") == 2


@pytest.mark.parametrize(
    ("grantee_type", "grantee"),
    [("team", "payments"), ("role", "responder"), ("principal", "someone"), ("role", "storefront")],
    ids=["another-team", "another-role", "a-person", "a-team-name-as-a-role"],
)
def test_granting_a_runbook_to_anyone_else_is_refused(
    ingest: Conn, grantee_type: str, grantee: str
) -> None:
    document = add_document(ingest)

    with pytest.raises(InsufficientPrivilege):
        grant(ingest, document, grantee_type, grantee)


@pytest.mark.parametrize(
    "changes",
    [{"owner_team": "payments"}, {"classification": "public"}, {"classification": "confidential"}],
    ids=["another-owner", "less-protected", "more-protected"],
)
def test_a_document_must_carry_its_sources_owner_and_classification(
    ingest: Conn, changes: dict[str, str]
) -> None:
    with pytest.raises(InsufficientPrivilege):
        add_document(ingest, **changes)


def test_a_written_document_cannot_be_moved_to_another_owner(ingest: Conn) -> None:
    document = add_document(ingest)

    with pytest.raises(InsufficientPrivilege):
        ingest.execute(
            "UPDATE remitops.documents SET owner_team = 'payments' WHERE id = %s", (document,)
        )


def test_ingestion_may_update_what_a_run_writes(ingest: Conn) -> None:
    document = add_runbook(ingest)

    ingest.execute(
        "UPDATE remitops.documents SET title = 'Restart', content_hash = %s, chunking = 'c',"
        " redaction = 'r', version = version + 1, updated_at = now() WHERE id = %s",
        (HASH, document),
    )
    ingest.execute("UPDATE remitops.chunks SET ordinal = 1 WHERE document_id = %s", (document,))

    assert ingest.execute("SELECT version FROM remitops.documents").fetchone() == (2,)


def add_code(conn: Conn, document: str) -> dict[str, object]:
    """Two sections of the document, a code unit in the first, and the chunk's links to both."""
    ids: dict[str, object] = {"document": document}
    for ordinal in (0, 1):
        row = conn.execute(
            "INSERT INTO remitops.sections"
            " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
            " VALUES (%s, %s, ARRAY['Checkout'], 'Checkout', 'Restart the pods.', repeat('1', 64))"
            " RETURNING id",
            (document, ordinal),
        ).fetchone()
        assert row is not None
        ids[f"section{ordinal}"] = row[0]
    unit = conn.execute(
        "INSERT INTO remitops.code_units (document_id, section_id, ordinal, code, content_hash)"
        " VALUES (%s, %s, 0, '```sh\nkubectl get pods\n```', repeat('2', 64)) RETURNING id",
        (document, ids["section0"]),
    ).fetchone()
    chunk = conn.execute(
        "SELECT id FROM remitops.chunks WHERE document_id = %s", (document,)
    ).fetchone()
    assert unit is not None and chunk is not None
    ids["unit"], ids["chunk"] = unit[0], chunk[0]
    conn.execute(
        "INSERT INTO remitops.chunk_sections (document_id, chunk_id, section_id)"
        " VALUES (%s, %s, %s)",
        (document, chunk[0], ids["section0"]),
    )
    conn.execute(
        "INSERT INTO remitops.chunk_code_units (document_id, chunk_id, code_unit_id, part, parts)"
        " VALUES (%s, %s, %s, 1, 1)",
        (document, chunk[0], unit[0]),
    )
    return ids


def test_ingestion_may_renumber_sections_and_code_and_move_code_to_another_section(
    ingest: Conn,
) -> None:
    ids = add_code(ingest, add_runbook(ingest))

    ingest.execute("UPDATE remitops.sections SET ordinal = ordinal + 2")
    ingest.execute(
        "UPDATE remitops.code_units SET ordinal = 1, section_id = %s", (ids["section1"],)
    )
    ingest.execute("DELETE FROM remitops.chunk_sections")
    ingest.execute("DELETE FROM remitops.sections WHERE id = %s", (ids["section0"],))

    assert ingest.execute("SELECT section_id FROM remitops.code_units").fetchall() == [
        (ids["section1"],)
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE remitops.sections SET content = 'Something else'",
        "UPDATE remitops.sections SET content_hash = repeat('9', 64)",
        "UPDATE remitops.code_units SET code = '```sh\nrm -rf /\n```'",
        "UPDATE remitops.code_units SET steps = ARRAY['1. Something else.']",
        "UPDATE remitops.chunk_code_units SET part = 1",
        "UPDATE remitops.chunk_sections SET section_id = section_id",
    ],
    ids=["section-text", "section-hash", "code", "steps", "link-part", "link-even-unchanged"],
)
def test_a_written_section_code_unit_or_link_is_never_rewritten(
    ingest: Conn, statement: str
) -> None:
    # A change is a removal and an addition: the new row gets a new id, so nothing that cited the
    # old one silently reads other text.
    add_code(ingest, add_runbook(ingest))

    with pytest.raises(InsufficientPrivilege):
        ingest.execute(statement)


@pytest.mark.parametrize("table", ["sections", "code_units"])
def test_a_section_or_code_unit_cannot_be_moved_to_another_document(
    ingest_two: Conn, table: str
) -> None:
    add_code(ingest_two, add_runbook(ingest_two))
    other = ingest_two.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT id, 'runbooks/other.md', 'Other', 'internal', 'storefront', %s"
        " FROM remitops.sources WHERE name = 'platform-runbooks' RETURNING id",
        (HASH,),
    ).fetchone()
    assert other is not None

    with pytest.raises(InsufficientPrivilege):
        ingest_two.execute(
            f"UPDATE remitops.{table} SET document_id = %s",  # noqa: S608
            (other[0],),
        )


@pytest.fixture
def ingest_two(admin: Conn, migrated: BootstrapSettings) -> Iterator[Conn]:
    """The ingest role, with a second source of the same owner whose only reader is platform."""
    register(migrated, [REGISTERED, PLATFORM_ONLY])
    with psycopg.connect(
        migrated.conninfo(), user=INGEST_ROLE, password=INGEST_PASSWORD, autocommit=True
    ) as connection:
        yield connection


def test_a_document_cannot_be_moved_to_a_source_with_other_readers(ingest_two: Conn) -> None:
    # The storefront team's access entry would stay on a document only platform may read.
    document = add_runbook(ingest_two)

    with pytest.raises(InsufficientPrivilege):
        ingest_two.execute(
            "UPDATE remitops.documents SET source_id ="
            " (SELECT id FROM remitops.sources WHERE name = 'platform-runbooks') WHERE id = %s",
            (document,),
        )


def test_a_chunk_cannot_be_moved_to_another_document(ingest_two: Conn) -> None:
    add_runbook(ingest_two)
    other = ingest_two.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT id, 'runbooks/other.md', 'Other', 'internal', 'storefront', %s"
        " FROM remitops.sources WHERE name = 'platform-runbooks' RETURNING id",
        (HASH,),
    ).fetchone()
    assert other is not None

    with pytest.raises(InsufficientPrivilege):
        ingest_two.execute("UPDATE remitops.chunks SET document_id = %s", (other[0],))


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE remitops.document_acl SET grantee_type = 'role', grantee = 'auditor'",
        "UPDATE remitops.document_acl SET grantee = grantee",
    ],
    ids=["to-another-reader", "even-unchanged"],
)
def test_an_access_entry_is_only_added_or_removed_never_updated(
    ingest: Conn, statement: str
) -> None:
    add_runbook(ingest)

    with pytest.raises(InsufficientPrivilege):
        ingest.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO remitops.sources (name, kind, url, owner_team, classification)"
        " VALUES ('mine', 'internal', 'https://example.com', 'payments', 'public')",
        "UPDATE remitops.sources SET owner_team = 'payments'",
        "DELETE FROM remitops.sources",
        "INSERT INTO remitops.source_readers (source_id, grantee_type, grantee)"
        " SELECT id, 'team', 'payments' FROM remitops.sources",
        "DELETE FROM remitops.source_readers",
        "INSERT INTO remitops.embedding_models (provider, model, dimensions, table_name)"
        " VALUES ('openai', 'text-embedding-3-large', 1024, 'embeddings_large')",
        "UPDATE remitops.embedding_models SET is_active = false",
        "DELETE FROM remitops.embedding_models",
    ],
    ids=[
        "add-source",
        "change-source",
        "remove-source",
        "add-reader",
        "remove-reader",
        "register-a-model",
        "switch-models",
        "remove-a-model",
    ],
)
def test_ingestion_cannot_change_the_registry(ingest: Conn, statement: str) -> None:
    with pytest.raises(InsufficientPrivilege):
        ingest.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT 1 FROM remitops.audit_log",
        "INSERT INTO remitops.audit_log (event, subject, details)"
        " VALUES ('auth.signed_in', 'someone', '{}')",
        "SELECT 1 FROM remitops.policy_versions",
        "SELECT 1 FROM remitops.alembic_version",
        "CREATE TABLE remitops.notes (id int)",
        "ALTER TABLE remitops.documents ADD COLUMN note text",
        "DROP POLICY documents_read ON remitops.documents",
        "TRUNCATE remitops.chunks",
    ],
    ids=[
        "read-audit",
        "forge-a-sign-in",
        "read-policy-versions",
        "read-migrations",
        "create-table",
        "change-table",
        "drop-a-read-rule",
        "truncate",
    ],
)
def test_ingestion_is_refused_everything_else(ingest: Conn, statement: str) -> None:
    with pytest.raises(InsufficientPrivilege):
        ingest.execute(statement)


def test_ingestion_records_its_runs_in_the_audit_log(admin: Conn, ingest: Conn) -> None:
    # Only knowledge.* events: a trigger refuses any other from this role (migration 0008).
    ingest.execute(
        "INSERT INTO remitops.audit_log (event, subject, details)"
        " VALUES ('knowledge.ingested', NULL, '{}')"
    )

    assert admin.execute("SELECT event, subject FROM remitops.audit_log").fetchall() == [
        ("knowledge.ingested", None)
    ]


# --- Everyone else -----------------------------------------------------------------------------


def test_users_still_read_only_their_runbooks_after_ingestion(
    ingest: Conn, registered: BootstrapSettings
) -> None:
    add_runbook(ingest)  # readable by the storefront team only

    def documents(team: str | None) -> int:
        with login(registered) as app, app.transaction():
            if team is not None:
                app.execute(
                    "SELECT set_config('remitops.subject', 'someone', true),"
                    " set_config('remitops.roles', 'responder', true),"
                    " set_config('remitops.teams', %s, true),"
                    " set_config('remitops.capabilities', 'runbook.read', true)",
                    (team,),
                )
            return count(app, "documents")

    assert documents("storefront") == 1
    assert documents("payments") == 0
    assert documents(None) == 0  # the ingest role's rules are not the application's


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO remitops.sources (name, kind, url, owner_team, classification)"
        " VALUES ('mine', 'internal', 'https://example.com', 'payments', 'public')",
        "UPDATE remitops.sources SET owner_team = 'payments'",
        "SELECT 1 FROM remitops.source_readers",
        "INSERT INTO remitops.documents (source_id, path, title, classification, owner_team,"
        " content_hash) SELECT id, 'x.md', 'x', 'internal', 'storefront', repeat('a', 64)"
        " FROM remitops.sources",
    ],
    ids=["add-source", "change-source", "read-readers", "add-document"],
)
def test_the_application_can_change_neither_the_registry_nor_runbooks(
    registered: BootstrapSettings, statement: str
) -> None:
    with login(registered) as app, pytest.raises(InsufficientPrivilege):
        app.execute(statement)
