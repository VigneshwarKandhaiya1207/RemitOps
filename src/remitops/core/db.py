"""Async SQLAlchemy engine for the application role.

The application connects as remitops_app through Supabase's transaction pooler (ADR-0003):

- prepare_threshold=None turns off psycopg's server-side prepared statements. Behind a
  transaction pooler, consecutive statements may run on different server connections, so a
  statement prepared on one may not exist on the next.
- Every wait is bounded: opening a connection, and waiting for a free one in the pool.
- The statement timeout and who is asking are set per transaction by as_user, never per
  connection: poolers reject options sent when a connection opens, and the next transaction on
  the same connection may serve someone else.

Migrations use the migrator role and its own URL; this module never touches it.
"""

from collections.abc import AsyncIterator
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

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


# The third argument, true, makes each setting last only until the transaction ends.
SET_CONTEXT = text(
    "SELECT set_config('remitops.subject', :subject, true),"
    " set_config('remitops.roles', :roles, true),"
    " set_config('remitops.teams', :teams, true),"
    " set_config('remitops.capabilities', :capabilities, true),"
    " set_config('statement_timeout', :timeout, true)"
)


class Asker(Protocol):
    """Who a transaction serves: a Principal fits. Described here, because core imports nothing."""

    @property
    def subject(self) -> str: ...

    @property
    def roles(self) -> AbstractSet[str]: ...

    @property
    def teams(self) -> AbstractSet[str]: ...


class InvalidAskerError(ValueError):
    """The identity cannot be stated exactly to Postgres, so nothing is sent at all."""


def _listed(kind: str, names: AbstractSet[str]) -> str:
    # Postgres splits the list at commas: a name containing one would become two names.
    for name in names:
        if not name or "," in name:
            # The name itself stays out of the message: errors end up in logs.
            raise InvalidAskerError(f"a {kind} name is empty or contains a comma")
    return ",".join(sorted(names))


def rls_settings(
    user: Asker, *, capabilities: AbstractSet[str], statement_timeout_ms: int
) -> dict[str, str]:
    """The settings every row-level security rule compares with. Raises InvalidAskerError.

    capabilities is what effective() allows this user, or this user through an agent: the rules
    apply the same result as the code, so an admin who also holds another role still reads nothing.
    """
    if not user.subject:
        raise InvalidAskerError("the subject is empty")
    return {
        "subject": user.subject,
        "roles": _listed("role", user.roles),
        "teams": _listed("team", user.teams),
        "capabilities": _listed("capability", capabilities),
        "timeout": f"{statement_timeout_ms}ms",
    }


@asynccontextmanager
async def as_user(
    engine: AsyncEngine,
    user: Asker,
    *,
    capabilities: AbstractSet[str],
    statement_timeout_ms: int,
) -> AsyncIterator[AsyncConnection]:
    """One transaction on behalf of user: committed if the block ends normally, else rolled back.

    The identity is checked before any connection is taken from the pool.
    """
    settings = rls_settings(
        user, capabilities=capabilities, statement_timeout_ms=statement_timeout_ms
    )
    async with engine.begin() as connection:
        await connection.execute(SET_CONTEXT, settings)
        yield connection
