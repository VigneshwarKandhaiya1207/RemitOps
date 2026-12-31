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
- Work is bounded. Every task is a RemitOpsTask, which the same check enforces:
  - a task is delivered at most MAX_DELIVERIES times per attempt. A task that kills its worker
    (out of memory, a crash) would otherwise be handed on forever; past the limit it is
    acknowledged without running, and logged as task_abandoned. Deliveries are counted in Redis
    core, which Celery's Redis transport does not do. Without a count, the task does not run.
  - an error whose `temporary` attribute is True is retried, at most MAX_RETRIES times, after
    30 s, then twice as long each time. Any other error fails the task at once. A failure is
    logged as task_failed with the error's type, never its message, which may carry data.
  This cannot be done with Celery's signals: Celery swallows exceptions raised in their handlers.

Creating the application opens no connection.
"""

import inspect
import typing
import uuid
from typing import Any, Protocol

import structlog
from celery import Celery, Task
from kombu.entity import Exchange, Queue
from redis import Redis

from remitops.core.settings import WorkerSettings
from remitops.workers.metrics import connect as connect_metrics

QUEUES = ("urgent", "normal", "bulk")
DEFAULT_QUEUE = "normal"
RESTORE_INTERVAL_SECONDS = 10
# Besides these types, a str is allowed when its name says it is an identifier.
IDENTIFIER_TYPES: frozenset[type] = frozenset({uuid.UUID, int, bool})
IDENTIFIER_SUFFIXES = ("_id", "_name")
MAX_DELIVERIES = 3
MAX_RETRIES = 5
FIRST_RETRY_SECONDS = 30
COUNT_KEY = "remitops:deliveries:{task_id}:{attempt}"

log = structlog.get_logger(__name__)


class TaskArgumentError(RuntimeError):
    """A task breaks the rules: it could receive something other than identifiers, outlive the
    visibility timeout, or run without the limits of RemitOpsTask."""


class DeliveryCountError(RuntimeError):
    """A delivery could not be counted, so the task was not run."""


class DeliveryCounter(Protocol):
    def count(self, key: str, expire_seconds: int) -> int:
        """Add one to the count under this key and return it; the key expires on its own."""
        ...


class RedisDeliveryCounter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    def count(self, key: str, expire_seconds: int) -> int:
        pipeline = self._redis.pipeline()
        pipeline.incr(key)
        pipeline.expire(key, expire_seconds)
        counted, _ = pipeline.execute()
        return int(counted)


def retry_delay(retries: int) -> int:
    """Seconds to wait before retry number retries + 1: 30, 60, 120, 240, 480."""
    return int(FIRST_RETRY_SECONDS * 2**retries)


class RemitOpsTask(Task):  # type: ignore[misc]  # Celery ships no type information
    """Every RemitOps task: a bounded number of deliveries, and retries only when they may help."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # Read before running: Task.__call__ replaces the request while the task body runs.
        task_id, attempt = self.request.id, int(self.request.retries or 0)
        context = {"task": self.name, "task_id": task_id, "attempt": attempt}
        deliveries = self._count(task_id, attempt, context)
        if deliveries > MAX_DELIVERIES:
            log.error("task_abandoned", deliveries=deliveries, **context)
            return None
        try:
            return super().__call__(*args, **kwargs)
        except Exception as error:
            if getattr(error, "temporary", False) is True and attempt < MAX_RETRIES:
                countdown = retry_delay(attempt)
                log.warning(
                    "task_retrying", error=type(error).__name__, countdown=countdown, **context
                )
                raise self.retry(exc=error, countdown=countdown, max_retries=MAX_RETRIES) from error
            log.error("task_failed", error=type(error).__name__, **context)
            raise

    def _count(self, task_id: str, attempt: int, context: dict[str, Any]) -> int:
        # self.app is untyped (Celery ships no types), so name what it holds.
        settings: WorkerSettings = self.app.worker_settings
        counter: DeliveryCounter = self.app.delivery_counter
        key = COUNT_KEY.format(task_id=task_id, attempt=attempt)
        try:
            return counter.count(key, settings.visibility_timeout_seconds * (MAX_DELIVERIES + 1))
        except Exception as error:
            log.error("task_not_counted", error=type(error).__name__, **context)
            raise DeliveryCountError(f"could not count deliveries of {self.name}") from error


class _RemitOpsCelery(Celery):  # type: ignore[misc]  # Celery ships no type information
    def __init__(self, settings: WorkerSettings, **options: Any) -> None:
        super().__init__(task_cls=RemitOpsTask, **options)
        self.worker_settings = settings
        self._delivery_counter: DeliveryCounter | None = None

    @property
    def delivery_counter(self) -> DeliveryCounter:
        """Counts in the broker's Redis. Connects on first use, not when the app is created."""
        if self._delivery_counter is None:
            redis = Redis.from_url(self.conf.broker_url, socket_timeout=5)
            self._delivery_counter = RedisDeliveryCounter(redis)
        return self._delivery_counter

    @delivery_counter.setter
    def delivery_counter(self, counter: DeliveryCounter) -> None:
        self._delivery_counter = counter

    def finalize(self, auto: bool = False) -> None:
        first = not self.finalized
        super().finalize(auto)
        if first:
            check_tasks(self.tasks, self.worker_settings)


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
    # Each worker process counts with its own meter provider (metrics.py).
    connect_metrics()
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
        if not isinstance(task, RemitOpsTask):
            raise TaskArgumentError(f"task {name} is not a RemitOpsTask: it would run unbounded")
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
