"""The bootstrap against a real Postgres: least privilege, ownership, idempotence, secrecy."""

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import SecretStr

from remitops.core.db_bootstrap import (
    APP_ROLE,
    EXTENSIONS,
    FORBIDDEN_ATTRIBUTES,
    INGEST_ROLE,
    MIGRATOR_ROLE,
    SCHEMA,
    BootstrapError,
    BootstrapSettings,
    bootstrap,
)
from tests.integration.conftest import APP_PASSWORD, INGEST_PASSWORD, MIGRATOR_PASSWORD

pytestmark = pytest.mark.integration

ROLES = (MIGRATOR_ROLE, APP_ROLE, INGEST_ROLE)
PASSWORDS = {MIGRATOR_ROLE: MIGRATOR_PASSWORD, APP_ROLE: APP_PASSWORD, INGEST_ROLE: INGEST_PASSWORD}

type Admin = psycopg.Connection[TupleRow]


def login(settings: BootstrapSettings, role: str, password: str) -> Admin:
    return psycopg.connect(settings.conninfo(), user=role, password=password)


def exists(admin: Admin, catalog_query: str, name: str) -> bool:
    return admin.execute(catalog_query, (name,)).fetchone() is not None


def test_roles_can_log_in_and_have_no_special_attributes(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)

    columns = sql.SQL(", ").join(
        sql.Identifier(name) for name in ("rolcanlogin", *FORBIDDEN_ATTRIBUTES)
    )
    query = sql.SQL("SELECT {} FROM pg_roles WHERE rolname = %s").format(columns)
    for role in ROLES:
        row = admin.execute(query, (role,)).fetchone()
        assert row is not None
        can_login, *forbidden = row
        assert can_login is True
        assert not any(forbidden), role


def test_no_role_can_act_as_another(admin: Admin, bootstrap_settings: BootstrapSettings) -> None:
    # Otherwise the app could write runbooks, or ingestion could change the schema.
    bootstrap(bootstrap_settings)

    for role in ROLES:
        for other in ROLES:
            if role != other:
                member = admin.execute(
                    "SELECT pg_has_role(%s, %s, 'MEMBER')", (role, other)
                ).fetchone()
                assert member == (False,), (role, other)


def test_schema_is_owned_by_the_migrator_and_extensions_are_installed(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)

    owner = admin.execute(
        "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = %s", (SCHEMA,)
    ).fetchone()
    assert owner == (MIGRATOR_ROLE,)

    installed = admin.execute(
        "SELECT e.extname, n.nspname FROM pg_extension e"
        " JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = ANY(%s)",
        (list(EXTENSIONS),),
    ).fetchall()
    assert sorted(installed) == sorted((name, "extensions") for name in EXTENSIONS)


def test_every_role_gets_the_search_path_and_can_use_vectors(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)

    for role, password in PASSWORDS.items():
        with login(bootstrap_settings, role, password) as conn:
            assert conn.execute("SHOW search_path").fetchone() == ("remitops, extensions",)
            assert conn.execute("SELECT '[1,2,3]'::vector").fetchone() == ("[1,2,3]",)


def test_rerunning_is_safe_and_rotates_passwords(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)
    rotated = bootstrap_settings.model_copy(
        update={"app_password": SecretStr("app-test-pw-rotated")}
    )

    bootstrap(rotated)

    with login(rotated, APP_ROLE, "app-test-pw-rotated") as conn:
        assert conn.execute("SELECT current_user").fetchone() == (APP_ROLE,)
    with pytest.raises(psycopg.OperationalError):
        login(rotated, APP_ROLE, APP_PASSWORD)


def test_passwords_are_stored_as_scram_verifiers(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    bootstrap(bootstrap_settings)

    for role in ROLES:
        row = admin.execute("SELECT rolpassword FROM pg_authid WHERE rolname = %s", (role,))
        stored = row.fetchone()
        assert stored is not None
        assert stored[0].startswith("SCRAM-SHA-256$")


def test_an_over_privileged_role_stops_the_bootstrap_and_changes_nothing(
    admin: Admin, bootstrap_settings: BootstrapSettings
) -> None:
    admin.execute(sql.SQL("CREATE ROLE {} WITH LOGIN CREATEDB").format(sql.Identifier(APP_ROLE)))

    with pytest.raises(BootstrapError, match="rolcreatedb"):
        bootstrap(bootstrap_settings)

    # One transaction: the migrator role and the schema were rolled back with it.
    assert not exists(admin, "SELECT 1 FROM pg_roles WHERE rolname = %s", MIGRATOR_ROLE)
    assert not exists(admin, "SELECT 1 FROM pg_namespace WHERE nspname = %s", SCHEMA)


def test_works_with_an_administrator_that_is_not_a_superuser(
    admin: Admin, delegated_admin_settings: BootstrapSettings
) -> None:
    # Supabase's postgres user has CREATEROLE but is not a superuser.
    bootstrap(delegated_admin_settings)

    owner = admin.execute(
        "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname = %s", (SCHEMA,)
    ).fetchone()
    assert owner == (MIGRATOR_ROLE,)
    with login(delegated_admin_settings, APP_ROLE, APP_PASSWORD) as conn:
        assert conn.execute("SHOW search_path").fetchone() == ("remitops, extensions",)
