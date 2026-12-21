"""Request traces: what a span may say about the URL it served."""

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from remitops.api.app import create_app
from remitops.core.settings import Settings
from remitops.core.telemetry import build_tracer_provider


async def ok() -> None:
    return None


@pytest.mark.parametrize("path", ["/readyz", "/no-such-page"])
def test_spans_have_the_path_but_no_query_string(settings: Settings, path: str) -> None:
    # The login callback carries an authorization code and the state in its query string.
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(
        settings.telemetry.model_copy(update={"enabled": True}), env="ci", exporter=exporter
    )
    app = create_app(settings, tracer_provider=provider, checks={"postgres": ok})
    with TestClient(app) as client:
        client.get(f"{path}?code=c0de-value&state=st4te-value")
    provider.force_flush()

    spans = exporter.get_finished_spans()
    recorded = " ".join(f"{span.name} {dict(span.attributes or {})}" for span in spans)
    assert path in recorded
    assert "c0de-value" not in recorded
    assert "st4te-value" not in recorded
