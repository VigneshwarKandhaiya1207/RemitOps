"""Process-wide clients: lazy to open, bounded in time, and readiness checks that fail fast."""

import time
from collections.abc import AsyncIterator

import neo4j.exceptions
import pytest
import redis.exceptions
import sqlalchemy.exc
from pydantic import SecretStr

from remitops.core.resources import REDIS_TIMEOUT_SECONDS, Resources
from remitops.core.settings import DatabaseSettings, GraphSettings, RedisSettings, Settings

# Port 1 on the loopback address: nothing listens there, so every connection is refused.
UNREACHABLE = Settings(
    _env_file=None,  # type: ignore[call-arg]
    db=DatabaseSettings(
        app_url=SecretStr("postgresql+psycopg://remitops_app:pw@127.0.0.1:1/postgres"),
        migrator_url=SecretStr("postgresql+psycopg://remitops_migrator:pw@127.0.0.1:1/postgres"),
    ),
    redis=RedisSettings(
        core_url=SecretStr("redis://127.0.0.1:1/0"),
        cache_url=SecretStr("redis://127.0.0.1:1/1"),
    ),
    graph=GraphSettings(uri="bolt://127.0.0.1:1", password=SecretStr("pw")),
)

# Far below "hanging", but generous: Windows waits about two seconds before reporting a
# refused local connection, and client libraries may retry once or twice.
FAIL_FAST_SECONDS = 15


@pytest.fixture
async def resources() -> AsyncIterator[Resources]:
    opened = Resources.open(UNREACHABLE)
    try:
        yield opened
    finally:
        await opened.close()


async def test_open_connects_to_nothing_and_exposes_one_check_per_store(
    resources: Resources,
) -> None:
    # Reaching this line proves open() did not connect: every target refuses connections.
    assert set(resources.checks()) == {"postgres", "redis_core", "redis_cache", "neo4j"}


async def test_redis_clients_have_timeouts(resources: Resources) -> None:
    for client in (resources.redis_core, resources.redis_cache):
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == REDIS_TIMEOUT_SECONDS
        assert kwargs["socket_connect_timeout"] == REDIS_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("check", "error"),
    [
        ("postgres", sqlalchemy.exc.OperationalError),
        ("redis_core", redis.exceptions.ConnectionError),
        ("redis_cache", redis.exceptions.ConnectionError),
        ("neo4j", neo4j.exceptions.ServiceUnavailable),
    ],
)
async def test_checks_fail_fast_when_unreachable(
    resources: Resources, check: str, error: type[Exception]
) -> None:
    started = time.monotonic()
    with pytest.raises(error):
        await resources.checks()[check]()
    assert time.monotonic() - started < FAIL_FAST_SECONDS
