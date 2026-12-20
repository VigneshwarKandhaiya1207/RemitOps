"""Process-wide clients for Postgres, the two Redis instances and Neo4j, with readiness checks.

Opening connects to nothing: every client connects on first use, so a process can start while a
store is briefly down, and its readiness check reports that accurately. Every client has bounded
timeouts, so neither a request nor a readiness check can hang on a stalled store.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Self

from neo4j import AsyncDriver, AsyncGraphDatabase
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db import create_engine
from remitops.core.settings import Settings

REDIS_TIMEOUT_SECONDS = 3
NEO4J_CONNECTION_TIMEOUT_SECONDS = 5
NEO4J_ACQUISITION_TIMEOUT_SECONDS = 10

Check = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class Resources:
    engine: AsyncEngine
    redis_core: Redis  # sessions, locks, rate limits: configured never to evict
    redis_cache: Redis  # embeddings and retrieval IDs: evicts least recently used
    graph: AsyncDriver

    @classmethod
    def open(cls, settings: Settings) -> Self:
        """Create every client. Connects to nothing."""
        return cls(
            engine=create_engine(settings.db),
            redis_core=_redis(settings.redis.core_url.get_secret_value()),
            redis_cache=_redis(settings.redis.cache_url.get_secret_value()),
            graph=AsyncGraphDatabase.driver(
                settings.graph.uri,
                auth=(settings.graph.user, settings.graph.password.get_secret_value()),
                connection_timeout=NEO4J_CONNECTION_TIMEOUT_SECONDS,
                connection_acquisition_timeout=NEO4J_ACQUISITION_TIMEOUT_SECONDS,
            ),
        )

    async def close(self) -> None:
        """Close every client. Called once, when the process shuts down."""
        await self.redis_core.aclose()
        await self.redis_cache.aclose()
        await self.graph.close()
        await self.engine.dispose()

    def checks(self) -> dict[str, Check]:
        """One readiness check per store. Each raises the client's own error when unavailable."""
        return {
            "postgres": self._check_postgres,
            "redis_core": _ping(self.redis_core),
            "redis_cache": _ping(self.redis_cache),
            "neo4j": self.graph.verify_connectivity,
        }

    async def _check_postgres(self) -> None:
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))


def _redis(url: str) -> Redis:
    return Redis.from_url(
        url,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )


def _ping(client: Redis) -> Check:
    async def check() -> None:
        await client.ping()

    return check
