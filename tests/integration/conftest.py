"""Fixtures for tests against a real, throwaway Postgres and Redis.

Postgres tests are skipped unless REMITOPS_TEST_ADMIN_URL is set, Redis tests unless
REMITOPS_TEST_REDIS_URL is set. Both refuse any server that is not on this machine: these
fixtures drop roles and schemas, and empty the Redis database they are given.
"""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
import sqlalchemy
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import SecretStr
from redis.asyncio import Redis

from remitops.core.db_bootstrap import (
    APP_ROLE,
    EXTENSIONS,
    EXTENSIONS_SCHEMA,
    INGEST_ROLE,
    MIGRATOR_ROLE,
    SCHEMA,
    BootstrapSettings,
    bootstrap,
)

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Test-only passwords for the throwaway database these fixtures create and destroy.
MIGRATOR_PASSWORD = "migrator-test-pw-1"  # gitleaks:allow
APP_PASSWORD = "app-test-pw-000001"  # gitleaks:allow
INGEST_PASSWORD = "ingest-test-pw-001"  # gitleaks:allow
# A non-superuser administrator, shaped like Supabase's postgres user: CREATEROLE only.
DELEGATED_ADMIN = "remitops_test_delegated_admin"
DELEGATED_ADMIN_PASSWORD = "delegated-admin-pw-1"  # gitleaks:allow
# The roles Supabase's Data API uses. Created here so tests can prove they can reach nothing.
SUPABASE_API_ROLES = ("anon", "authenticated", "service_role")
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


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
        ingest_password=SecretStr(INGEST_PASSWORD),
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

    url = url_for(bootstrap_settings, DELEGATED_ADMIN, DELEGATED_ADMIN_PASSWORD)
    return bootstrap_settings.model_copy(update={"admin_url": SecretStr(url)})


@pytest.fixture
def migrated(
    admin: psycopg.Connection[TupleRow], bootstrap_settings: BootstrapSettings
) -> BootstrapSettings:
    """A database as on Supabase (API roles present), bootstrapped and migrated to head."""
    for role in SUPABASE_API_ROLES:
        admin.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
    bootstrap(bootstrap_settings)
    migrate(url_for(bootstrap_settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD))
    return bootstrap_settings


def url_for(settings: BootstrapSettings, role: str, password: str) -> str:
    """The admin URL with another role's credentials: same host, port and database."""
    parts = urlsplit(settings.admin_url.get_secret_value())
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{role}:{password}@{host}"))


def migrate(url: str, revision: str = "head") -> None:
    """Run Alembic as the role in the URL, the way the CLI would, through a provided connection."""
    config = Config(ALEMBIC_INI)
    engine = sqlalchemy.create_engine(url, poolclass=sqlalchemy.NullPool)
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
    finally:
        engine.dispose()


def _drop_everything(conn: psycopg.Connection[TupleRow]) -> None:
    for schema in (SCHEMA, EXTENSIONS_SCHEMA):
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    for role in (APP_ROLE, INGEST_ROLE, MIGRATOR_ROLE, DELEGATED_ADMIN, *SUPABASE_API_ROLES):
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if exists:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    """A client for a throwaway local Redis, emptied before and after each test."""
    url = os.environ.get("REMITOPS_TEST_REDIS_URL")
    if not url:
        pytest.skip("set REMITOPS_TEST_REDIS_URL to run tests against a throwaway Redis")
    host = urlsplit(url).hostname
    if host not in LOCAL_HOSTS:
        pytest.fail(f"refusing to empty a non-local Redis at {host!r}")
    client = Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()
