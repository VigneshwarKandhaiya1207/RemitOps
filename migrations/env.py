"""Alembic environment: migrations run as remitops_migrator, and only as that role.

Objects belong to whoever creates them, and the default privileges in the baseline apply only to
objects the migrator creates. Run as any other role, a migration would leave tables the app
cannot use (or an administrator owns), so this refuses to start instead.

The URL comes from settings (REMITOPS_DB__MIGRATOR_URL), never from alembic.ini. Tests pass an
open connection in config.attributes["connection"] instead.
"""

from alembic import context
from sqlalchemy import Connection, create_engine, pool, text

from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings

MIGRATOR_ROLE = "remitops_migrator"
VERSION_TABLE_SCHEMA = "remitops"
CONNECT_TIMEOUT_SECONDS = 10


class WrongRoleError(RuntimeError):
    """Migrations were started as a role other than the migrator."""


def run_migrations(connection: Connection) -> None:
    current_user = connection.execute(text("SELECT current_user")).scalar_one()
    if current_user != MIGRATOR_ROLE:
        raise WrongRoleError(f"migrations must run as {MIGRATOR_ROLE}, not {current_user}")
    # Fail fast instead of queueing behind a long lock, which would block the app's queries too.
    connection.execute(text("SET lock_timeout = '5s'"))
    # End the transaction those statements opened, so Alembic controls its own transactions.
    connection.commit()

    context.configure(
        connection=connection,
        target_metadata=None,
        version_table_schema=VERSION_TABLE_SCHEMA,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def main() -> None:
    if context.is_offline_mode():
        raise RuntimeError("offline migrations are not supported: run them against a database")

    provided: Connection | None = context.config.attributes.get("connection")
    if provided is not None:
        run_migrations(provided)
        return

    settings = get_settings()
    configure_logging(settings.log_level)
    engine = create_engine(
        settings.db.require_migrator_url().get_secret_value(),
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    try:
        with engine.connect() as connection:
            run_migrations(connection)
    finally:
        engine.dispose()


main()
