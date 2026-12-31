"""OpenTelemetry tracing and metrics.

build_tracer_provider only builds the provider: it registers nothing globally. The process that
owns it (the API app factory, a worker) registers it at start-up and shuts it down on exit, which
flushes the last batch of spans.

Metrics (S2-13b) are pushed to the same Collector every METRIC_EXPORT_INTERVAL_MS, never served
from an endpoint of their own. Counters are made once, at import, from OpenTelemetry's global
meter, which counts nothing until start_metrics registers a provider: with telemetry off it
registers none. The process that called it shuts the provider down on exit, which sends the last
counts. OpenTelemetry allows one global provider per process, so start_metrics runs once.

Spans never carry prompt or evidence content here. Model-call spans, which could, are created by
the model gateway, and it honours telemetry.capture_content (off by default).
"""

from collections.abc import Mapping
from typing import Any

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Span

from remitops import __version__
from remitops.core.settings import TelemetrySettings

# How often the counts are sent to the Collector, and how long one sending may take, so a
# Collector that is down never holds up a process's exit for long.
METRIC_EXPORT_INTERVAL_MS = 15_000
METRIC_EXPORT_TIMEOUT_SECONDS = 5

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
    provider = TracerProvider(resource=_resource(settings, env))
    if not settings.enabled:
        return provider

    if exporter is None:
        exporter = OTLPSpanExporter(
            endpoint=settings.otlp_endpoint, insecure=otlp_insecure(settings.otlp_endpoint)
        )
    # Batched export runs in the background, so a request never waits on the Collector.
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def build_meter_provider(
    settings: TelemetrySettings, *, env: str, reader: MetricReader | None = None
) -> MeterProvider:
    """Build a provider whose counts identify the service, its version and its environment.

    With telemetry disabled it has no reader, whatever reader is passed: nothing is exported.
    """
    if not settings.enabled:
        return MeterProvider(resource=_resource(settings, env))
    if reader is None:
        exporter = OTLPMetricExporter(
            endpoint=settings.otlp_endpoint,
            insecure=otlp_insecure(settings.otlp_endpoint),
            timeout=METRIC_EXPORT_TIMEOUT_SECONDS,
        )
        reader = PeriodicExportingMetricReader(
            exporter, export_interval_millis=METRIC_EXPORT_INTERVAL_MS
        )
    return MeterProvider(resource=_resource(settings, env), metric_readers=[reader])


def start_metrics(settings: TelemetrySettings, *, env: str) -> MeterProvider | None:
    """Register the process's meter provider, or none with telemetry off. The caller shuts the
    returned provider down on exit."""
    if not settings.enabled:
        return None
    provider = build_meter_provider(settings, env=env)
    metrics.set_meter_provider(provider)
    return provider


def _resource(settings: TelemetrySettings, env: str) -> Resource:
    return Resource.create(
        {
            "service.name": settings.service_name,
            "service.version": __version__,
            "deployment.environment.name": env,
        }
    )
