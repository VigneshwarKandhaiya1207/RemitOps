"""Shared pytest configuration for every test in the repository."""

import asyncio
import sys
from collections.abc import Callable, Mapping

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from pydantic import SecretStr

from remitops.core.settings import (
    DatabaseSettings,
    GraphSettings,
    RedisSettings,
    Settings,
    TelemetrySettings,
)


@pytest.fixture(scope="session")
def metric_reader() -> InMemoryMetricReader:
    """The process's one meter provider, read in memory (tests/metrics.py)."""
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return reader


@pytest.fixture
def settings() -> Settings:
    """Complete, valid settings that ignore the developer's .env file and shell.

    Nothing listens at these addresses; tests that need a store replace the readiness checks.
    Telemetry is off, so no test ever tries to reach a Collector.
    """
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="ci",
        db=DatabaseSettings(
            # No migrator_url: the API must run without the schema owner's credentials.
            app_url=SecretStr("postgresql+psycopg://remitops_app:pw@127.0.0.1:1/db"),
        ),
        redis=RedisSettings(
            core_url=SecretStr("redis://127.0.0.1:1/0"),
            cache_url=SecretStr("redis://127.0.0.1:1/1"),
        ),
        graph=GraphSettings(uri="bolt://127.0.0.1:1", password=SecretStr("pw")),
        telemetry=TelemetrySettings(enabled=False),
    )


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
    """Choose the event loop every async test runs on.

    Async psycopg cannot run on Windows' default Proactor event loop, so on Windows async tests
    use the selector loop. Elsewhere (CI, containers) the platform default is used.
    """
    if sys.platform == "win32":
        return {"selector": asyncio.SelectorEventLoop}
    return {"default": asyncio.new_event_loop}
