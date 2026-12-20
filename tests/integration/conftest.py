"""Fixtures for tests against a real, throwaway Postgres.

They are skipped unless REMITOPS_TEST_ADMIN_URL is set, and they refuse any database that is not
on this machine: these fixtures drop roles and schemas.
"""

import os
from collections.abc import Iterator
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import SecretStr

from remitops.core.db_bootstrap import (
    APP_ROLE,
    EXTENSIONS_SCHEMA,
    MIGRATOR_ROLE,
    SCHEMA,
    BootstrapSettings,
)

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
MIGRATOR_PASSWORD = "migrator-test-pw-1"
APP_PASSWORD = "app-test-pw-000001"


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


def _drop_everything(conn: psycopg.Connection[TupleRow]) -> None:
    for schema in (SCHEMA, EXTENSIONS_SCHEMA):
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    for role in (APP_ROLE, MIGRATOR_ROLE):
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if exists:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
