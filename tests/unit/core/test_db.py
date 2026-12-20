"""Database engine: pooler-safe, bounded in time, and always connected as the app role."""

from pydantic import SecretStr

from remitops.core.db import (
    CONNECT_TIMEOUT_SECONDS,
    POOL_TIMEOUT_SECONDS,
    create_engine,
    engine_options,
)
from remitops.core.settings import DatabaseSettings

SETTINGS = DatabaseSettings(
    app_url=SecretStr("postgresql+psycopg://remitops_app:app-pw@pooler.example:6543/postgres"),
    migrator_url=SecretStr("postgresql+psycopg://remitops_migrator:mig-pw@db:5432/postgres"),
    pool_size=3,
)


def test_engine_options_are_pooler_safe_and_bounded() -> None:
    options = engine_options(SETTINGS)

    # Prepared statements off: a transaction pooler may run each statement on another connection.
    assert options["connect_args"]["prepare_threshold"] is None
    # Never wait forever: not for a new connection, not for a free one from the pool.
    assert options["connect_args"]["connect_timeout"] == CONNECT_TIMEOUT_SECONDS
    assert options["pool_timeout"] == POOL_TIMEOUT_SECONDS
    assert options["pool_size"] == 3
    assert options["pool_pre_ping"] is True


async def test_engine_connects_as_the_app_role_never_the_migrator() -> None:
    engine = create_engine(SETTINGS)
    try:
        # The migrator owns the schema, and an owner bypasses row-level security.
        assert engine.url.username == "remitops_app"
        assert engine.url.host == "pooler.example"
        assert engine.url.port == 6543
        assert "app-pw" not in repr(engine)
    finally:
        await engine.dispose()
