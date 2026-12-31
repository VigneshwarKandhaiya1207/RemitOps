"""Each Celery worker process's meter provider (S2-13b).

Celery's prefork pool forks its worker processes, and a provider's export thread does not survive
a fork. So each process starts its own once it is forked (worker_process_init) and shuts it down
when it exits (worker_process_shutdown), which sends its last counts. With telemetry off neither
does anything. The parent process records nothing: tasks run only in the forked processes.

A failure here is logged by Celery and the process goes on without metrics: counting is never a
reason for a task not to run.
"""

from typing import Any

from celery.signals import worker_process_init, worker_process_shutdown
from opentelemetry.sdk.metrics import MeterProvider

from remitops.core.settings import get_settings
from remitops.core.telemetry import start_metrics

_provider: MeterProvider | None = None


def current() -> MeterProvider | None:
    """This process's provider, or None before it starts, after it exits, or with telemetry off."""
    return _provider


def on_process_init(**_: Any) -> None:
    global _provider  # one provider per process, as OpenTelemetry allows
    settings = get_settings()
    _provider = start_metrics(settings.telemetry, env=settings.env)


def on_process_shutdown(**_: Any) -> None:
    global _provider
    if _provider is not None:
        _provider.shutdown()  # sends the last counts
    _provider = None


def connect() -> None:
    """Connect both hooks, once however often the application is created."""
    worker_process_init.connect(on_process_init, weak=False, dispatch_uid="remitops.metrics.init")
    worker_process_shutdown.connect(
        on_process_shutdown, weak=False, dispatch_uid="remitops.metrics.shutdown"
    )
