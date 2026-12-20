"""Fixtures for tests against a real, throwaway Postgres.

They are skipped unless REMITOPS_TEST_ADMIN_URL is set, and they refuse any database that is not
on this machine: these fixtures drop roles and schemas.
"""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import SecretStr

from remitops.core.db_bootstrap import (
    APP_ROLE,
    EXTENSIONS,
    EXTENSIONS_SCHEMA,
    MIGRATOR_ROLE,
    SCHEMA,
    BootstrapSettings,
)

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MIGRATOR_PASSWORD = "migrator-test-pw-1"
APP_PASSWORD = "app-test-pw-000001"
# A non-superuser administrator, shaped like Supabase's postgres user: CREATEROLE only.
DELEGATED_ADMIN = "remitops_test_delegated_admin"
DELEGATED_ADMIN_PASSWORD = "delegated-admin-pw-1"


@pytest.fixture(scope="session")
def admin_url() -> str:
    url = os.environ.get("REMITOPS_TEST_ADMIN_URL")
    if not url:
        pytest.skip("set REMITOPS_TEST_ADMIN_URL to run tests against a throwaway Postgres")
    host = urlsplit(url).hostname
    if host not in LOCAL_HOSTS:
        pytest.fail(f"refusing to run destructive tests against non-local host {host!r}")
    return url


@pytest.fixture
def bootstrap_settings(admin_url: str) -> BootstrapSettings:
    return BootstrapSettings(
        _env_file=None,  # type: ignore[call-arg]
        admin_url=SecretStr(admin_url),
        migrator_password=SecretStr(MIGRATOR_PASSWORD),
        app_password=SecretStr(APP_PASSWORD),
    )


@pytest.fixture
def admin(bootstrap_settings: BootstrapSettings) -> Iterator[psycopg.Connection[TupleRow]]:
    """An administrator connection on a clean slate: no RemitOps schemas or roles."""
    with psycopg.connect(bootstrap_settings.conninfo(), autocommit=True) as conn:
        _drop_everything(conn)
        yield conn
        _drop_everything(conn)


@pytest.fixture
def delegated_admin_settings(
    admin: psycopg.Connection[TupleRow], bootstrap_settings: BootstrapSettings
) -> BootstrapSettings:
    """Bootstrap settings whose administrator is not a superuser, as on Supabase."""
    role = sql.Identifier(DELEGATED_ADMIN)
    password = admin.pgconn.encrypt_password(
        DELEGATED_ADMIN_PASSWORD.encode(), DELEGATED_ADMIN.encode(), b"scram-sha-256"
    ).decode()
    admin.execute(
        sql.SQL("CREATE ROLE {} WITH LOGIN CREATEROLE PASSWORD {}").format(
            role, sql.Literal(password)
        )
    )
    database = admin.execute("SELECT current_database()").fetchone()
    assert database is not None
    admin.execute(
        sql.SQL("GRANT CREATE ON DATABASE {} TO {}").format(sql.Identifier(database[0]), role)
    )
    # As on Supabase: the extensions are already installed (vector is not a trusted extension, so
    # only a superuser can install it), and the administrator may grant use of their schema.
    extensions = sql.Identifier(EXTENSIONS_SCHEMA)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(extensions))
    for extension in EXTENSIONS:
        admin.execute(
            sql.SQL("CREATE EXTENSION {} WITH SCHEMA {}").format(
                sql.Identifier(extension), extensions
            )
        )
    admin.execute(
        sql.SQL("GRANT ALL ON SCHEMA {} TO {} WITH GRANT OPTION").format(extensions, role)
    )

    parts = urlsplit(bootstrap_settings.admin_url.get_secret_value())
    netloc = f"{DELEGATED_ADMIN}:{DELEGATED_ADMIN_PASSWORD}@{parts.netloc.rpartition('@')[2]}"
    return bootstrap_settings.model_copy(
        update={"admin_url": SecretStr(urlunsplit(parts._replace(netloc=netloc)))}
    )


def _drop_everything(conn: psycopg.Connection[TupleRow]) -> None:
    for schema in (SCHEMA, EXTENSIONS_SCHEMA):
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    for role in (APP_ROLE, MIGRATOR_ROLE, DELEGATED_ADMIN):
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if exists:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
