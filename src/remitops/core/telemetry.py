"""OpenTelemetry tracing.

build_tracer_provider only builds the provider: it registers nothing globally. The process that
owns it (the API app factory, a worker) registers it at start-up and shuts it down on exit, which
flushes the last batch of spans.

Spans never carry prompt or evidence content here. Model-call spans, which could, are created by
the model gateway, and it honours telemetry.capture_content (off by default).
"""

from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from remitops import __version__
from remitops.core.settings import TelemetrySettings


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
