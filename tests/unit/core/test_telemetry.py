"""Tracer provider: spans carry the service identity, and disabled telemetry exports nothing."""

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import remitops
from remitops.core.settings import TelemetrySettings
from remitops.core.telemetry import build_tracer_provider, otlp_insecure


def test_spans_are_exported_with_service_identity() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(
        TelemetrySettings(service_name="remitops-test"), env="ci", exporter=exporter
    )
    with provider.get_tracer("test").start_as_current_span("work"):
        pass
    provider.force_flush()

    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["work"]
    attributes = spans[0].resource.attributes
    assert attributes["service.name"] == "remitops-test"
    assert attributes["service.version"] == remitops.__version__
    assert attributes["deployment.environment.name"] == "ci"


def test_disabled_telemetry_exports_nothing_even_with_an_exporter() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(TelemetrySettings(enabled=False), env="ci", exporter=exporter)
    with provider.get_tracer("test").start_as_current_span("work"):
        pass
    provider.force_flush()

    assert exporter.get_finished_spans() == ()


@pytest.mark.parametrize(
    ("endpoint", "insecure"),
    [
        ("http://otel-collector:4317", True),
        ("https://otel.example.com:4317", False),
    ],
)
def test_tls_follows_the_endpoint_scheme(endpoint: str, insecure: bool) -> None:
    assert otlp_insecure(endpoint) is insecure
