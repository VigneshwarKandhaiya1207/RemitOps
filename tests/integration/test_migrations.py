"""Migrations against a real Postgres: who may do what inside the remitops schema."""

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow

from remitops.core.db_bootstrap import APP_ROLE, MIGRATOR_ROLE, BootstrapSettings, bootstrap
from tests.integration.conftest import (
    APP_PASSWORD,
    MIGRATOR_PASSWORD,
    SUPABASE_API_ROLES,
    migrate,
    url_for,
)

pytestmark = pytest.mark.integration

type Conn = psycopg.Connection[TupleRow]


def login(settings: BootstrapSettings, role: str, password: str) -> Conn:
    # Autocommit: a refused statement must not abort the statements that follow it.
    return psycopg.connect(settings.conninfo(), user=role, password=password, autocommit=True)


def as_migrator(settings: BootstrapSettings, statement: str) -> None:
    """What a later migration would do: create an object as the migrator."""
    with login(settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD) as migrator:
        migrator.execute(statement)


def test_the_version_table_lives_in_the_remitops_schema(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    schemas = admin.execute(
        "SELECT table_schema FROM information_schema.tables WHERE table_name = 'alembic_version'"
    ).fetchall()
    assert schemas == [("remitops",)]
    version = admin.execute("SELECT version_num FROM remitops.alembic_version").fetchall()
    assert version == [("0012",)]


def test_the_app_can_use_new_tables_but_cannot_change_the_schema(
    migrated: BootstrapSettings,
) -> None:
    as_migrator(migrated, "CREATE TABLE remitops.probe (id bigint GENERATED ALWAYS AS IDENTITY)")

    with login(migrated, APP_ROLE, APP_PASSWORD) as app:
        app.execute("INSERT INTO remitops.probe DEFAULT VALUES")  # also needs the sequence
        assert app.execute("SELECT count(*) FROM remitops.probe").fetchone() == (1,)
        app.execute("DELETE FROM remitops.probe")

        for statement in (
            "DROP TABLE remitops.probe",
            "ALTER TABLE remitops.probe ADD COLUMN extra int",
            "CREATE TABLE remitops.intruder (id int)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(statement)


def test_supabase_api_roles_cannot_reach_new_tables(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    # AUTHZ-10: the Data API roles see nothing in remitops, even if the API were switched on.
    as_migrator(migrated, "CREATE TABLE remitops.probe (id int)")

    for role in SUPABASE_API_ROLES:
        admin.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
        try:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                admin.execute("SELECT * FROM remitops.probe")
        finally:
            admin.execute("RESET ROLE")


def test_new_functions_are_not_executable_by_everyone(
    admin: Conn, migrated: BootstrapSettings
) -> None:
    as_migrator(migrated, "CREATE FUNCTION remitops.probe() RETURNS int LANGUAGE sql AS 'SELECT 1'")

    query = "SELECT has_function_privilege(%s, 'remitops.probe()', 'EXECUTE')"
    assert admin.execute(query, ("public",)).fetchone() == (False,)
    assert admin.execute(query, (APP_ROLE,)).fetchone() == (True,)


def test_migrations_refuse_to_run_as_any_other_role(
    admin: Conn, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)

    with pytest.raises(RuntimeError, match=f"must run as {MIGRATOR_ROLE}"):
        migrate(bootstrap_settings.admin_url.get_secret_value())

    tables = admin.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = 'alembic_version'"
    ).fetchall()
    assert tables == []


def test_documents_written_before_sections_were_stored_are_prepared_again(
    admin: Conn, bootstrap_settings: BootstrapSettings
) -> None:
    # 0011 adds sections and code units. A document chunked before it has none, so its chunking
    # key is cleared: the next run prepares it again, keeps every chunk by hash and adds the rest.
    for role in SUPABASE_API_ROLES:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    bootstrap(bootstrap_settings)
    url = url_for(bootstrap_settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD)
    migrate(url, "0010")
    admin.execute(
        "INSERT INTO remitops.sources (name, kind, url, owner_team, classification)"
        " VALUES ('demo', 'internal', 'https://git.example.com/runbooks', 'platform', 'internal')"
    )
    admin.execute(
        "INSERT INTO remitops.documents (source_id, path, title, classification, owner_team,"
        " content_hash, chunking, redaction, version)"
        " SELECT id, 'a.md', 'A', 'internal', 'platform', repeat('a', 64), 'chunker=4', '2', 3"
        " FROM remitops.sources"
    )

    migrate(url, "head")

    row = admin.execute("SELECT chunking, redaction, version FROM remitops.documents").fetchone()
    assert row == (None, "2", 3)  # the runbook did not change: no new version
