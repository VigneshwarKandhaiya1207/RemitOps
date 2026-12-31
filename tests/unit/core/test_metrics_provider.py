"""The meter provider (S2-13b): built like the tracer provider, registered only if telemetry is on.

With telemetry off nothing is exported and nothing is registered, so the counters stay
OpenTelemetry's no-op stand-ins. With it on, the provider exports to the Collector every
METRIC_EXPORT_INTERVAL_MS and is the process's global one.
"""

from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from remitops.core import telemetry
from remitops.core.settings import TelemetrySettings
from remitops.core.telemetry import (
    METRIC_EXPORT_INTERVAL_MS,
    build_meter_provider,
    start_metrics,
)

ON = TelemetrySettings(enabled=True, otlp_endpoint="http://127.0.0.1:1", service_name="svc")
OFF = TelemetrySettings(enabled=False)


def test_metrics_are_exported_every_fifteen_seconds() -> None:
    assert METRIC_EXPORT_INTERVAL_MS == 15_000


def test_with_telemetry_on_the_counts_reach_the_reader_named_for_the_service() -> None:
    reader = InMemoryMetricReader()
    provider = build_meter_provider(ON, env="ci", reader=reader)
    try:
        provider.get_meter("t").create_counter("probe").add(2)
        data = reader.get_metrics_data()
    finally:
        provider.shutdown()

    assert data is not None
    [resource] = data.resource_metrics
    assert resource.resource.attributes["service.name"] == "svc"
    assert resource.resource.attributes["deployment.environment.name"] == "ci"
    [scope] = resource.scope_metrics
    [metric] = scope.metrics
    assert (metric.name, metric.data.data_points[0].value) == ("probe", 2)


def test_with_telemetry_off_nothing_is_read_whatever_reader_is_given() -> None:
    reader = InMemoryMetricReader()
    provider = build_meter_provider(OFF, env="ci", reader=reader)
    try:
        provider.get_meter("t").create_counter("probe").add(2)
        assert reader.get_metrics_data() is None  # never attached, so never collected
    finally:
        provider.shutdown()


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What start_metrics registers, without touching the process's real global provider."""
    calls: list[Any] = []
    monkeypatch.setattr(telemetry.metrics, "set_meter_provider", calls.append)
    return calls


def test_with_telemetry_off_no_provider_is_registered(registered: list[Any]) -> None:
    assert start_metrics(OFF, env="ci") is None
    assert registered == []


def test_with_telemetry_on_one_provider_is_registered_and_returned(
    registered: list[Any],
) -> None:
    provider = start_metrics(ON, env="ci")
    try:
        assert isinstance(provider, MeterProvider)
        assert registered == [provider]
    finally:
        if provider is not None:
            provider.shutdown()
