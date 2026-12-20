"""Async SQLAlchemy engine for the application role.

The application connects as remitops_app through Supabase's transaction pooler (ADR-0003):

- prepare_threshold=None turns off psycopg's server-side prepared statements. Behind a
  transaction pooler, consecutive statements may run on different server connections, so a
  statement prepared on one may not exist on the next.
- Every wait is bounded: opening a connection, and waiting for a free one in the pool.
- The statement timeout and the RLS session settings are applied per transaction with
  SET LOCAL (Sprint 2), because poolers reject options sent when the connection opens.

Migrations use the migrator role and its own URL; this module never touches it.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.settings import DatabaseSettings

CONNECT_TIMEOUT_SECONDS = 5
POOL_TIMEOUT_SECONDS = 10


def engine_options(settings: DatabaseSettings) -> dict[str, Any]:
    """Keyword arguments for create_async_engine. Public so tests can check them directly."""
    return {
        "pool_size": settings.pool_size,
        "pool_timeout": POOL_TIMEOUT_SECONDS,
        "pool_pre_ping": True,
        "connect_args": {
            "prepare_threshold": None,
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
        },
    }


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    """The application's engine. Creating it opens no connection."""
    return create_async_engine(settings.app_url.get_secret_value(), **engine_options(settings))
