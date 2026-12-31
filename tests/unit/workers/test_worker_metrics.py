"""Each Celery worker process has its own meter provider (S2-13b).

Celery forks its worker processes, and a provider's export thread does not survive a fork, so
each process starts its own after the fork (worker_process_init) and shuts it down, flushing the
last counts, when it exits (worker_process_shutdown). With telemetry off, neither does anything.
"""

import weakref
from typing import Any

import pytest
from celery.signals import worker_process_init, worker_process_shutdown

from remitops.core.settings import Settings, TelemetrySettings, WorkerSettings
from remitops.workers import metrics as worker_metrics
from remitops.workers.app import create_celery
from remitops.workers.metrics import on_process_init, on_process_shutdown


class Provider:
    def __init__(self) -> None:
        self.shut = 0

    def shutdown(self) -> None:
        self.shut += 1


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> list[Any]:
    calls: list[Any] = []

    def start(telemetry: TelemetrySettings, *, env: str) -> Provider | None:
        calls.append((telemetry.enabled, env))
        return Provider() if telemetry.enabled else None

    monkeypatch.setattr(worker_metrics, "start_metrics", start)
    monkeypatch.setattr(worker_metrics, "get_settings", lambda: settings)
    return calls


def test_a_worker_process_starts_its_provider_and_shuts_it_down_on_exit(
    started: list[Any], settings: Settings
) -> None:
    settings.telemetry = TelemetrySettings(enabled=True)

    on_process_init()
    provider = worker_metrics.current()
    on_process_shutdown()

    assert started == [(True, "ci")]
    assert isinstance(provider, Provider) and provider.shut == 1
    assert worker_metrics.current() is None


def test_with_telemetry_off_a_worker_process_starts_nothing(started: list[Any]) -> None:
    on_process_init()
    on_process_shutdown()

    assert started == [(False, "ci")]
    assert worker_metrics.current() is None


def connected(signal: Any) -> list[Any]:
    """The signal's handlers, whether held weakly or not; never called here."""
    return [
        receiver() if isinstance(receiver, weakref.ReferenceType) else receiver
        for _, receiver in signal.receivers
    ]


def test_creating_the_application_connects_both_hooks_once() -> None:
    for _ in range(2):
        create_celery("redis://127.0.0.1:1/0", WorkerSettings())

    assert connected(worker_process_init).count(on_process_init) == 1
    assert connected(worker_process_shutdown).count(on_process_shutdown) == 1
