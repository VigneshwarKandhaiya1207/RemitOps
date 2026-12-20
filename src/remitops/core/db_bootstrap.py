"""One-time database bootstrap, run as the database administrator (ADR-0003).

Prepares a database for RemitOps:

- extensions vector and pgcrypto in a dedicated `extensions` schema, as Supabase keeps them;
- role remitops_migrator, which owns schema remitops and runs Alembic;
- role remitops_app, which the application connects as: not an owner, no special attributes;
- search_path = remitops, extensions on both roles, because poolers reject it at connect time.

Idempotent: a second run changes nothing except the two role passwords, which are set to the
values in the environment, so this is also how passwords are rotated. Passwords are turned into
SCRAM-SHA-256 verifiers on the client: the server never receives them in clear text, so they
cannot appear in its statement logs. Everything runs in one transaction: a failure changes
nothing.

Usage:  python -m remitops.core.db_bootstrap
"""

from typing import Self

import psycopg
import structlog
from psycopg import sql
from psycopg.rows import TupleRow
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from remitops.core.logging import configure_logging

type Connection = psycopg.Connection[TupleRow]

MIGRATOR_ROLE = "remitops_migrator"
APP_ROLE = "remitops_app"
SCHEMA = "remitops"
EXTENSIONS_SCHEMA = "extensions"
EXTENSIONS = ("vector", "pgcrypto")
MIN_PASSWORD_LENGTH = 12
CONNECT_TIMEOUT_SECONDS = 10

# Role attributes a RemitOps role must never have.
FORBIDDEN_ATTRIBUTES = (
    "rolsuper",
    "rolcreaterole",
    "rolcreatedb",
    "rolbypassrls",
    "rolreplication",
)

log = structlog.get_logger(__name__)


class BootstrapError(RuntimeError):
    """The database is not in a state RemitOps can safely use."""


class BootstrapSettings(BaseSettings):
    """Administrator credentials. Read only by this command, never by the running application."""

    model_config = SettingsConfigDict(
        env_prefix="REMITOPS_BOOTSTRAP_",
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    admin_url: SecretStr
    migrator_password: SecretStr
    app_password: SecretStr

    @field_validator("admin_url")
    @classmethod
    def _psycopg_driver(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("the admin URL must start with postgresql+psycopg://")
        return value

    @field_validator("migrator_password", "app_password")
    @classmethod
    def _long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"role passwords need at least {MIN_PASSWORD_LENGTH} characters")
        return value

    @model_validator(mode="after")
    def _passwords_differ(self) -> Self:
        # With one shared password, the app's credentials would also log in as the schema owner.
        if self.migrator_password.get_secret_value() == self.app_password.get_secret_value():
            raise ValueError("the migrator and app passwords must differ")
        return self

    def conninfo(self) -> str:
        """The admin URL in the form libpq expects (without SQLAlchemy's driver suffix)."""
        url = self.admin_url.get_secret_value()
        return url.replace("postgresql+psycopg://", "postgresql://", 1)


def bootstrap(settings: BootstrapSettings) -> None:
    """Bring the database to the state described in the module docstring, in one transaction."""
    with (
        psycopg.connect(settings.conninfo(), connect_timeout=CONNECT_TIMEOUT_SECONDS) as conn,
        conn.transaction(),
    ):
        _ensure_extensions(conn)
        _ensure_role(conn, MIGRATOR_ROLE, settings.migrator_password)
        _ensure_role(conn, APP_ROLE, settings.app_password)
        _ensure_schema(conn)
        for role in (MIGRATOR_ROLE, APP_ROLE):
            _set_search_path(conn, role)
            _verify_least_privilege(conn, role)
        _verify_app_cannot_act_as_migrator(conn)


def _ensure_extensions(conn: Connection) -> None:
    schema = sql.Identifier(EXTENSIONS_SCHEMA)
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
    for extension in EXTENSIONS:
        conn.execute(
            sql.SQL("CREATE EXTENSION IF NOT EXISTS {} WITH SCHEMA {}").format(
                sql.Identifier(extension), schema
            )
        )


def _ensure_role(conn: Connection, role: str, password: SecretStr) -> None:
    """Create the role, or reset its password if it exists. Attributes stay at safe defaults."""
    verifier = conn.pgconn.encrypt_password(
        password.get_secret_value().encode(), role.encode(), b"scram-sha-256"
    ).decode()
    if _role_exists(conn, role):
        statement = sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}")
    else:
        statement = sql.SQL("CREATE ROLE {} WITH LOGIN PASSWORD {}")
    conn.execute(statement.format(sql.Identifier(role), sql.Literal(verifier)))
    conn.execute(
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
            sql.Identifier(EXTENSIONS_SCHEMA), sql.Identifier(role)
        )
    )


def _ensure_schema(conn: Connection) -> None:
    schema, owner = sql.Identifier(SCHEMA), sql.Identifier(MIGRATOR_ROLE)
    if not _is_superuser(conn):
        # A delegated administrator (CREATEROLE, as Supabase's postgres) may manage the roles it
        # creates but not act as them, and handing a schema to a role requires acting as it.
        # SET TRUE allows exactly that; INHERIT FALSE keeps the migrator's privileges out of the
        # administrator's normal session.
        conn.execute(sql.SQL("GRANT {} TO CURRENT_USER WITH INHERIT FALSE, SET TRUE").format(owner))
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {} AUTHORIZATION {}").format(schema, owner))
    # Corrects the owner if the schema already existed under someone else.
    conn.execute(sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(schema, owner))


def _set_search_path(conn: Connection, role: str) -> None:
    conn.execute(
        sql.SQL("ALTER ROLE {} SET search_path = {}, {}").format(
            sql.Identifier(role), sql.Identifier(SCHEMA), sql.Identifier(EXTENSIONS_SCHEMA)
        )
    )


def _verify_least_privilege(conn: Connection, role: str) -> None:
    columns = sql.SQL(", ").join(sql.Identifier(name) for name in FORBIDDEN_ATTRIBUTES)
    query = sql.SQL("SELECT {} FROM pg_roles WHERE rolname = %s").format(columns)
    row = conn.execute(query, (role,)).fetchone()
    if row is None:
        raise BootstrapError(f"role {role} does not exist")
    granted = [name for name, value in zip(FORBIDDEN_ATTRIBUTES, row, strict=True) if value]
    if granted:
        raise BootstrapError(f"role {role} has {', '.join(granted)}; RemitOps roles must not")


def _verify_app_cannot_act_as_migrator(conn: Connection) -> None:
    query = "SELECT pg_has_role(%s, %s, 'MEMBER')"
    row = conn.execute(query, (APP_ROLE, MIGRATOR_ROLE)).fetchone()
    if row is None or row[0]:
        raise BootstrapError(f"{APP_ROLE} is a member of {MIGRATOR_ROLE}; it must not be")


def _is_superuser(conn: Connection) -> bool:
    row = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
    return bool(row and row[0])


def _role_exists(conn: Connection, role: str) -> bool:
    row = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    return row is not None


def main() -> None:
    configure_logging("INFO")
    bootstrap(BootstrapSettings())
    log.info("database_bootstrapped", schema=SCHEMA, roles=[MIGRATOR_ROLE, APP_ROLE])


if __name__ == "__main__":
    main()
