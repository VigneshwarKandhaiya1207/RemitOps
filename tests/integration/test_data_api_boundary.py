"""The Data API boundary (S2-15, AUTHZ-10, ADR-0003) against a real Postgres.

Supabase's Data API and GraphQL reach the database as anon, authenticated or service_role. None
of them, nor PUBLIC, may reach anything in the remitops schema: not the schema, not a table, view,
sequence or column, not a function, and no default privilege may give them what is created later.
The same checker runs here and against the hosted project (python -m
remitops.core.data_api_boundary), so each grant below proves it can fail, not only pass.
"""

from collections.abc import Iterator

import psycopg
import pytest
from psycopg import pq
from psycopg.rows import TupleRow

from remitops.core.data_api_boundary import API_ROLES, Finding, check
from remitops.core.db_bootstrap import MIGRATOR_ROLE, BootstrapSettings, bootstrap
from tests.integration.conftest import MIGRATOR_PASSWORD, migrate, url_for

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]

# A table every migrated database has, holding runbook text.
TABLE = "remitops.documents"


def login(settings: BootstrapSettings, role: str, password: str) -> Conn:
    url = url_for(settings, role, password).replace("postgresql+psycopg://", "postgresql://", 1)
    return psycopg.connect(url, autocommit=True)


def as_migrator(settings: BootstrapSettings, statement: str) -> None:
    """What a later migration would do: create an object as the schema owner."""
    with login(settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD) as migrator:
        migrator.execute(statement)


@pytest.fixture
def authenticator(admin: Conn) -> Iterator[str]:
    """Supabase's role for the Data API, which holds its exposed schemas; dropped afterwards."""
    admin.execute("CREATE ROLE authenticator NOLOGIN")
    try:
        yield "authenticator"
    finally:
        admin.execute("DROP ROLE authenticator")


# --- At head -----------------------------------------------------------------------------------


def test_at_head_no_api_role_reaches_anything(admin: Conn, migrated: BootstrapSettings) -> None:
    report = check(admin)

    assert report.findings == ()
    # Each role was also tried as itself: it listed no table and read none.
    assert report.tried_as == API_ROLES
    # Only Supabase has the role that holds the exposed schemas: named as skipped, never passed.
    assert [skipped.check for skipped in report.skipped] == ["exposed schemas"]


def test_the_check_leaves_the_connection_as_it_found_it(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    user = admin.execute("SELECT current_user").fetchone()

    check(admin)

    assert admin.info.transaction_status == pq.TransactionStatus.IDLE
    assert admin.execute("SELECT current_user").fetchone() == user


# --- Each grant is found -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "grant", "expected"),
    [
        (
            None,
            "GRANT USAGE ON SCHEMA remitops TO anon",
            Finding("anon", "schema remitops", "USAGE"),
        ),
        (
            None,
            f"GRANT SELECT ON {TABLE} TO anon",
            Finding("anon", f"table {TABLE}", "SELECT"),
        ),
        (
            None,
            f"GRANT UPDATE ON {TABLE} TO service_role",
            Finding("service_role", f"table {TABLE}", "UPDATE"),
        ),
        (
            None,
            f"GRANT SELECT (id) ON {TABLE} TO authenticated",
            Finding("authenticated", f"table {TABLE}", "SELECT on a column"),
        ),
        (
            None,
            f"GRANT TRUNCATE ON {TABLE} TO PUBLIC",
            Finding("public", f"table {TABLE}", "TRUNCATE"),
        ),
        (
            "CREATE VIEW remitops.probe_view AS SELECT 1 AS one",
            "GRANT SELECT ON remitops.probe_view TO anon",
            Finding("anon", "view remitops.probe_view", "SELECT"),
        ),
        (
            "CREATE SEQUENCE remitops.probe_sequence",
            "GRANT USAGE ON SEQUENCE remitops.probe_sequence TO anon",
            Finding("anon", "sequence remitops.probe_sequence", "USAGE"),
        ),
        (
            "CREATE FUNCTION remitops.probe() RETURNS int LANGUAGE sql AS 'SELECT 1'",
            "GRANT EXECUTE ON FUNCTION remitops.probe() TO PUBLIC",
            Finding("public", "function remitops.probe()", "EXECUTE"),
        ),
        (
            None,
            "ALTER DEFAULT PRIVILEGES FOR ROLE remitops_migrator IN SCHEMA remitops"
            " GRANT SELECT ON TABLES TO anon",
            Finding("anon", "default privileges on tables in remitops", "SELECT"),
        ),
        (
            None,
            "ALTER DEFAULT PRIVILEGES FOR ROLE remitops_migrator"
            " GRANT EXECUTE ON FUNCTIONS TO authenticated",
            Finding("authenticated", "default privileges on functions", "EXECUTE"),
        ),
    ],
    ids=[
        "schema",
        "table",
        "table-write",
        "column",
        "public",
        "view",
        "sequence",
        "function",
        "default-in-schema",
        "default-global",
    ],
)
def test_a_grant_to_an_api_role_is_a_finding(
    admin: Conn,
    migrated: BootstrapSettings,
    setup: str | None,
    grant: str,
    expected: Finding,
) -> None:
    if setup is not None:
        as_migrator(migrated, setup)
    admin.execute(grant)

    assert expected in check(admin).findings


def test_a_table_an_api_role_can_list_and_read_is_found_as_that_role(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    admin.execute("GRANT USAGE ON SCHEMA remitops TO anon")
    admin.execute(f"GRANT SELECT ON {TABLE} TO anon")

    findings = check(admin).findings

    assert Finding("anon", f"table {TABLE}", "listed") in findings
    assert Finding("anon", f"table {TABLE}", "read") in findings


# --- What cannot be checked is named, never passed ---------------------------------------------


def test_a_user_that_cannot_become_the_api_roles_skips_only_that_part(
    migrated: BootstrapSettings,
) -> None:
    # The migrator is no member of the API roles: the catalog checks run, those as each role do
    # not.
    with login(migrated, MIGRATOR_ROLE, MIGRATOR_PASSWORD) as migrator:
        report = check(migrator)

    assert report.findings == ()
    assert report.tried_as == ()
    assert {f"as {role}" for role in API_ROLES} <= {skipped.check for skipped in report.skipped}


def test_an_api_role_missing_from_the_database_is_named(
    admin: Conn, bootstrap_settings: BootstrapSettings
) -> None:
    # A plain Postgres, with no Supabase roles.
    bootstrap(bootstrap_settings)
    migrate(url_for(bootstrap_settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD))

    report = check(admin)

    assert report.findings == ()
    assert {f"role {role}" for role in API_ROLES} <= {skipped.check for skipped in report.skipped}


# --- The exposed schemas (Supabase) ------------------------------------------------------------


def test_remitops_among_the_exposed_schemas_is_a_finding(
    admin: Conn, migrated: BootstrapSettings, authenticator: str
) -> None:
    admin.execute(f"ALTER ROLE {authenticator} SET pgrst.db_schemas = 'public, remitops'")

    report = check(admin)

    assert Finding(authenticator, "exposed schemas", "remitops") in report.findings
    assert "exposed schemas" not in {skipped.check for skipped in report.skipped}


def test_exposed_schemas_without_remitops_pass(
    admin: Conn, migrated: BootstrapSettings, authenticator: str
) -> None:
    admin.execute(f"ALTER ROLE {authenticator} SET pgrst.db_schemas = 'public, graphql_public'")

    report = check(admin)

    assert report.findings == ()
    assert "exposed schemas" not in {skipped.check for skipped in report.skipped}


def test_exposed_schemas_not_set_on_the_role_are_named(
    admin: Conn, migrated: BootstrapSettings, authenticator: str
) -> None:
    # Then they live elsewhere (the dashboard): named as skipped, never passed.
    report = check(admin)

    assert "exposed schemas" in {skipped.check for skipped in report.skipped}
