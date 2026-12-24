"""The knowledge tables against a real Postgres: what they hold, and who reads them by default.

Row-level security is on and forced. Its rules (tested per user in test_rls_policies.py) compare
each row with who is asking, so a connection that never says reads nothing, and neither does the
tables' owner. The test administrator is a superuser, who is never subject to row-level
security: that is how these tests put rows in.
"""

import psycopg
import pytest
from psycopg.rows import TupleRow

from remitops.core.db_bootstrap import APP_ROLE, MIGRATOR_ROLE, BootstrapSettings
from tests.integration.test_audit_log import login

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

TABLES = ("sources", "documents", "document_acl", "chunks")
WITH_CONTENT = ("documents", "document_acl", "chunks")
HASH = "a" * 64
COMMIT = "0123456789abcdef0123456789abcdef01234567"  # a Git commit ID: 40 hexadecimal digits


def add_runbook(admin: Conn, path: str = "runbooks/restart.md") -> str:
    """One source, one document readable by the storefront team, one chunk. Returns its ID."""
    source = admin.execute(
        "INSERT INTO remitops.sources"
        " (name, kind, url, licence, revision, owner_team, classification)"
        " VALUES (%s, 'open_source', %s, 'Apache-2.0', %s, 'storefront', 'internal')"
        " ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id",
        ("openshift-runbooks", "https://github.com/openshift/runbooks", COMMIT),
    ).fetchone()
    assert source is not None
    document = admin.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " VALUES (%s, %s, 'Restart the checkout service', 'internal', 'storefront', %s)"
        " RETURNING id",
        (source[0], path, HASH),
    ).fetchone()
    assert document is not None
    admin.execute(
        "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
        " VALUES (%s, 'team', 'storefront')",
        (document[0],),
    )
    admin.execute(
        "INSERT INTO remitops.chunks"
        " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
        " VALUES (%s, 0, ARRAY['Checkout', 'Restart'], %s, 'Restart the pods one at a time.',"
        " repeat('0', 64))",
        (document[0], "Checkout \u203a Restart"),
    )
    return str(document[0])


def count(connection: Conn, table: str) -> int:
    row = connection.execute(f"SELECT count(*) FROM remitops.{table}").fetchone()  # noqa: S608
    assert row is not None
    return int(row[0])


# --- Who owns the tables, and row-level security ---------------------------------------------


def test_the_migrator_owns_every_table_and_the_application_none(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    owners = admin.execute(
        "SELECT tablename, tableowner FROM pg_tables"
        " WHERE schemaname = 'remitops' AND tablename = ANY(%s)",
        (list(TABLES),),
    ).fetchall()

    assert dict(owners) == dict.fromkeys(TABLES, MIGRATOR_ROLE)


def test_row_level_security_is_forced_on_every_table_with_content(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    flags = admin.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
        " WHERE relnamespace = 'remitops'::regnamespace AND relname = ANY(%s)",
        (list(TABLES),),
    ).fetchall()

    assert {name: (enabled, forced) for name, enabled, forced in flags} == {
        "sources": (False, False),  # names, addresses and licences only
        "documents": (True, True),
        "document_acl": (True, True),
        "chunks": (True, True),
    }


@pytest.mark.parametrize("role", [APP_ROLE, MIGRATOR_ROLE], ids=["application", "owner"])
def test_without_saying_who_is_asking_nobody_reads_any_content(
    admin: Conn, migrated: BootstrapSettings, role: str
) -> None:
    add_runbook(admin)

    with login(migrated, role) as connection:
        assert count(connection, "sources") == 1
        for table in WITH_CONTENT:
            assert count(connection, table) == 0, table


def test_the_application_cannot_add_a_document(admin: Conn, migrated: BootstrapSettings) -> None:
    add_runbook(admin)
    source = admin.execute("SELECT id FROM remitops.sources").fetchone()
    assert source is not None

    with login(migrated) as app, pytest.raises(psycopg.errors.InsufficientPrivilege):
        app.execute(
            "INSERT INTO remitops.documents"
            " (source_id, path, title, classification, owner_team, content_hash)"
            " VALUES (%s, 'other.md', 'Other', 'public', 'payments', %s)",
            (source[0], HASH),
        )


# --- Where documents come from ---------------------------------------------------------------


def test_a_companys_own_runbooks_need_no_licence(admin: Conn, migrated: BootstrapSettings) -> None:
    # The company owns them. Requiring a licence would only make someone invent one.
    admin.execute(
        "INSERT INTO remitops.sources (name, kind, url, owner_team, classification)"
        " VALUES ('platform-runbooks', 'internal', 'https://git.example.com/platform/runbooks',"
        " 'platform', 'internal')"
    )

    row = admin.execute(
        "SELECT kind, licence, revision FROM remitops.sources WHERE name = 'platform-runbooks'"
    ).fetchone()

    assert row == ("internal", None, None)


# --- What the tables hold --------------------------------------------------------------------


def test_a_chunk_can_be_found_by_its_words(admin: Conn, migrated: BootstrapSettings) -> None:
    # The full-text half of hybrid search (S2-8): filled in by Postgres, never by the application.
    add_runbook(admin)

    found = admin.execute(
        "SELECT content FROM remitops.chunks"
        " WHERE tsv @@ websearch_to_tsquery('english', 'restarting pod')"
    ).fetchall()

    assert found == [("Restart the pods one at a time.",)]


def test_removing_a_document_removes_its_chunks_and_who_may_read_it(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    document = add_runbook(admin)

    admin.execute("DELETE FROM remitops.documents WHERE id = %s", (document,))

    assert count(admin, "chunks") == 0
    assert count(admin, "document_acl") == 0


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE remitops.documents SET classification = 'secret'",
        "UPDATE remitops.documents SET owner_team = ''",
        "UPDATE remitops.documents SET content_hash = 'not-a-hash'",
        "UPDATE remitops.document_acl SET grantee_type = 'group'",
        "UPDATE remitops.document_acl SET grantee = ''",
        "UPDATE remitops.chunks SET content = ''",
        "UPDATE remitops.sources SET licence = ''",
        "UPDATE remitops.sources SET licence = NULL",
        "UPDATE remitops.sources SET kind = 'internal'",
        "UPDATE remitops.sources SET kind = 'vendor'",
        "UPDATE remitops.sources SET revision = ''",
    ],
    ids=[
        "unknown-classification",
        "no-owner-team",
        "not-a-hash",
        "unknown-grantee-type",
        "no-grantee",
        "empty-chunk",
        "empty-licence",
        "open-source-without-licence",
        "internal-with-licence",
        "unknown-kind",
        "empty-revision",
    ],
)
def test_a_malformed_row_is_refused(
    admin: Conn, migrated: BootstrapSettings, statement: str
) -> None:
    add_runbook(admin)

    with pytest.raises(psycopg.errors.CheckViolation):
        admin.execute(statement)


def test_a_document_is_stored_once_per_source_and_path(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    # A new version updates the row; it never becomes a second document.
    add_runbook(admin)

    with pytest.raises(psycopg.errors.UniqueViolation):
        add_runbook(admin)
