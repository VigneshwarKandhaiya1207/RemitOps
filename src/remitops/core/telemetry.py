"""OpenTelemetry tracing.

build_tracer_provider only builds the provider: it registers nothing globally. The process that
owns it (the API app factory, a worker) registers it at start-up and shuts it down on exit, which
flushes the last batch of spans.

Spans never carry prompt or evidence content here. Model-call spans, which could, are created by
the model gateway, and it honours telemetry.capture_content (off by default).
"""

from collections.abc import Mapping
from typing import Any

from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Span

from remitops import __version__
from remitops.core.settings import TelemetrySettings

# Span attributes that hold a URL with its query string (old and new semantic conventions).
_URL_ATTRIBUTES = ("http.url", "http.target", "url.full")


def drop_query_string(span: Span, _scope: Mapping[str, Any]) -> None:
    """Server request hook: keep the path, drop the query string.

    Query strings carry authorization codes during a login, and whatever users search for. The
    instrumentation runs this after it has written the URL, before the request is handled.
    """
    if not isinstance(span, ReadableSpan):
        return  # a span that is not recorded has no attributes
    attributes = span.attributes or {}
    for name in _URL_ATTRIBUTES:
        value = attributes.get(name)
        if isinstance(value, str) and "?" in value:
            span.set_attribute(name, value.partition("?")[0])
    if attributes.get("url.query"):
        span.set_attribute("url.query", "")


def otlp_insecure(endpoint: str) -> bool:
    """Plain-text gRPC only for an explicit http:// endpoint. Anything else uses TLS."""
    return endpoint.startswith("http://")


def build_tracer_provider(
    settings: TelemetrySettings, *, env: str, exporter: SpanExporter | None = None
) -> TracerProvider:
    """Build a provider whose spans identify the service, its version and its environment.

    With telemetry disabled, spans are still created (so log lines keep their trace IDs) but
    nothing is exported, whatever exporter is passed.
    """
    resource = Resource.create(
        {
            "service.name": settings.service_name,
            "service.version": __version__,
            "deployment.environment.name": env,
        }
    )
    provider = TracerProvider(resource=resource)
    if not settings.enabled:
        return provider

    if exporter is None:
        exporter = OTLPSpanExporter(
            endpoint=settings.otlp_endpoint, insecure=otlp_insecure(settings.otlp_endpoint)
        )
    # Batched export runs in the background, so a request never waits on the Collector.
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider
