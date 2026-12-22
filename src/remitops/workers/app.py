"""The Celery application: three queues on Redis core, and tasks that cannot be lost.

- A task is acknowledged only after it finishes (acks late). If its worker dies, Redis hands it to
  another worker once the visibility timeout has passed, so every task must be safe to run twice.
  Workers look for such tasks every 10 s. On Windows, Kombu's blocking loop never looks at all:
  workers run on Linux.
- Messages are JSON only: pickle would let whoever can write to the broker run code here.
- No results are kept in Redis; tasks write what they produce to Postgres, under its rules.
- A task may receive identifiers only. Its arguments are visible to anyone who can read the broker
  or Flower, so text, tokens and settings never travel there. The check runs when the application
  is finalised, before the worker takes its first task: a task that breaks it stops the worker.

Creating the application opens no connection.
"""

import inspect
import typing
import uuid
from typing import Any

from celery import Celery
from kombu.entity import Exchange, Queue

from remitops.core.settings import WorkerSettings

QUEUES = ("urgent", "normal", "bulk")
DEFAULT_QUEUE = "normal"
RESTORE_INTERVAL_SECONDS = 10
# Besides these types, a str is allowed when its name says it is an identifier.
IDENTIFIER_TYPES: frozenset[type] = frozenset({uuid.UUID, int, bool})
IDENTIFIER_SUFFIXES = ("_id", "_name")


class TaskArgumentError(RuntimeError):
    """A task could receive something other than identifiers, or outlive the visibility timeout."""


class _RemitOpsCelery(Celery):  # type: ignore[misc]  # Celery ships no type information
    def __init__(self, settings: WorkerSettings, **options: Any) -> None:
        super().__init__(**options)
        self._worker_settings = settings

    def finalize(self, auto: bool = False) -> None:
        first = not self.finalized
        super().finalize(auto)
        if first:
            check_tasks(self.tasks, self._worker_settings)


def create_celery(broker_url: str, settings: WorkerSettings) -> Celery:
    """The application for the API to send tasks with, and for workers to run them."""
    app = _RemitOpsCelery(settings, main="remitops", broker=broker_url, set_as_current=False)
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_transport_options={
            "visibility_timeout": settings.visibility_timeout_seconds,
            # Look for abandoned tasks every 10 s. Kombu's default throttle scans only every
            # tenth look, so a task would wait about 100 s more than its visibility timeout.
            "unacked_restore_interval": RESTORE_INTERVAL_SECONDS,
            "unacked_restore_throttle": 1,
        },
        broker_connection_retry_on_startup=True,
        task_time_limit=settings.time_limit_seconds,
        task_soft_time_limit=settings.time_limit_seconds * 9 // 10,
        task_queues=[_queue(name) for name in QUEUES],
        task_default_queue=DEFAULT_QUEUE,
        task_create_missing_queues=False,
        task_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
        result_backend=None,
        worker_hijack_root_logger=False,
    )
    return app


def _queue(name: str) -> Queue:
    """A queue with its own exchange and routing key. Without them it would take the default
    queue's, and a task sent to any queue would be delivered to all of them."""
    # Kombu is typed, but these two constructors are not annotated.
    exchange = Exchange(name, type="direct")  # type: ignore[no-untyped-call]
    return Queue(name, exchange, routing_key=name)  # type: ignore[no-untyped-call]


def check_tasks(tasks: typing.Mapping[str, Any], settings: WorkerSettings) -> None:
    """Raise TaskArgumentError for the first of our tasks that breaks the rules."""
    for name, task in sorted(tasks.items()):
        if name.startswith("celery."):  # Celery's own, for groups and chords: not ours to check
            continue
        if task.time_limit is not None and task.time_limit >= settings.visibility_timeout_seconds:
            raise TaskArgumentError(
                f"task {name} may run longer than the visibility timeout: it could run twice"
            )
        _check_arguments(name, task.run)


def _check_arguments(name: str, run: Any) -> None:
    hints = typing.get_type_hints(run)
    for parameter in inspect.signature(run).parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            raise TaskArgumentError(f"task {name} takes *args or **kwargs: name each identifier")
        hint = hints.get(parameter.name)
        if hint in IDENTIFIER_TYPES:
            continue
        if hint is str and parameter.name.endswith(IDENTIFIER_SUFFIXES):
            continue
        raise TaskArgumentError(
            f"task {name}: parameter {parameter.name} must be a UUID, int or bool, or a str whose"
            " name ends in _id or _name; task arguments carry identifiers only"
        )
