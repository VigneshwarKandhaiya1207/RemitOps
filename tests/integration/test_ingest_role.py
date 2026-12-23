"""The ingestion role against a real Postgres: it writes runbooks, and nothing else.

remitops_ingest is the only role that may add, change or remove runbooks. Row-level security
stays forced on the knowledge tables; the ingest role has rules of its own that let it see and
write every row, while users still read only what document_acl grants them.
"""

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege
from psycopg.rows import TupleRow

from remitops.core.db_bootstrap import INGEST_ROLE, BootstrapSettings
from tests.integration.conftest import INGEST_PASSWORD
from tests.integration.test_audit_log import login
from tests.integration.test_knowledge_tables import TABLES, WITH_CONTENT, add_runbook, count

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]


def as_ingest(settings: BootstrapSettings) -> Conn:
    return psycopg.connect(
        settings.conninfo(), user=INGEST_ROLE, password=INGEST_PASSWORD, autocommit=True
    )


def test_ingestion_may_read_and_write_the_four_knowledge_tables_and_nothing_else(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    # Read from the catalogue, so a grant added later on any table shows up here.
    tables = admin.execute(
        "SELECT table_name, string_agg(privilege_type, ',' ORDER BY privilege_type)"
        " FROM information_schema.role_table_grants WHERE grantee = %s GROUP BY table_name",
        (INGEST_ROLE,),
    ).fetchall()
    columns = admin.execute(
        "SELECT table_name, column_name FROM information_schema.column_privileges"
        " WHERE grantee = %s AND table_name <> ALL (%s)",
        (INGEST_ROLE, list(TABLES)),
    ).fetchall()

    assert dict(tables) == {table: "DELETE,INSERT,SELECT,UPDATE" for table in TABLES}
    assert columns == []


def test_ingestion_writes_a_runbook_and_sees_every_row(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    # The runbook is for the storefront team, and the ingest role says nobody is asking: it sees
    # the rows anyway, because it writes for every team.
    with as_ingest(migrated) as ingest:
        document = add_runbook(ingest)
        assert {table: count(ingest, table) for table in WITH_CONTENT} == dict.fromkeys(
            WITH_CONTENT, 1
        )

        ingest.execute(
            "UPDATE remitops.documents SET title = 'Restart checkout', version = 2 WHERE id = %s",
            (document,),
        )
        ingest.execute("DELETE FROM remitops.documents WHERE id = %s", (document,))

        assert {table: count(ingest, table) for table in WITH_CONTENT} == dict.fromkeys(
            WITH_CONTENT, 0
        )


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT 1 FROM remitops.audit_log",
        "INSERT INTO remitops.audit_log (event, subject, details) VALUES ('x', 'y', '{}')",
        "SELECT 1 FROM remitops.policy_versions",
        "SELECT 1 FROM remitops.alembic_version",
        "CREATE TABLE remitops.notes (id int)",
        "ALTER TABLE remitops.documents ADD COLUMN note text",
        "DROP POLICY documents_read ON remitops.documents",
        "TRUNCATE remitops.chunks",
    ],
    ids=[
        "read-audit",
        "write-audit",
        "read-policy-versions",
        "read-migrations",
        "create-table",
        "change-table",
        "drop-a-read-rule",
        "truncate",
    ],
)
def test_ingestion_is_refused_everything_else(migrated: BootstrapSettings, statement: str) -> None:
    with as_ingest(migrated) as ingest, pytest.raises(InsufficientPrivilege):
        ingest.execute(statement)


def test_users_still_read_only_their_runbooks_after_ingestion(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    with as_ingest(migrated) as ingest:
        add_runbook(ingest)  # readable by the storefront team only

    def documents(team: str | None) -> int:
        with login(migrated) as app, app.transaction():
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


def test_the_application_still_cannot_write_runbooks(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    with login(migrated) as app, pytest.raises(InsufficientPrivilege):
        add_runbook(app)
