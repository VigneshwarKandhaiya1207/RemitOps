"""Bounded work: a task is delivered a fixed number of times at most, and retried only when the
error says trying again may help.

Tasks run here with Celery's apply(), in this process, through the same tracer a worker uses. The
delivery counter is an in-memory stand-in for Redis core. The test that kills real workers until
a task is abandoned is in tests/integration/test_worker_redelivery.py.
"""

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from celery import Celery, Task
from redis.exceptions import ConnectionError as RedisConnectionError
from structlog.testing import capture_logs

from remitops.core.settings import WorkerSettings
from remitops.knowledge.github import FetchError
from remitops.workers.app import (
    MAX_DELIVERIES,
    MAX_RETRIES,
    DeliveryCountError,
    RemitOpsTask,
    TaskArgumentError,
    create_celery,
    retry_delay,
)

BROKER = "redis://127.0.0.1:6379/0"


class Counter:
    """Counts like Redis INCR, and remembers each key's expiry."""

    def __init__(self, down: bool = False) -> None:
        self.counts: dict[str, int] = {}
        self.expiry: dict[str, int] = {}
        self.down = down

    def count(self, key: str, expire_seconds: int) -> int:
        if self.down:
            raise RedisConnectionError("Redis core is not reachable")
        self.counts[key] = self.counts.get(key, 0) + 1
        self.expiry[key] = expire_seconds
        return self.counts[key]


class Temporary(Exception):
    temporary = True


@pytest.fixture
def counter() -> Counter:
    return Counter()


@pytest.fixture
def app(counter: Counter) -> Celery:
    app = create_celery(BROKER, WorkerSettings())
    app.delivery_counter = counter
    return app


def task(app: Celery, body: Callable[[], None]) -> Any:
    def run(job_id: str) -> None:
        body()

    return app.task(name=f"test.{uuid.uuid4().hex}", shared=False)(run)


def deliver(t: Any, task_id: str = "task-1", retries: int = 0) -> Any:
    return t.apply(args=["job"], task_id=task_id, retries=retries, throw=True)


# --- Deliveries --------------------------------------------------------------------------------


def test_the_limits() -> None:
    assert (MAX_DELIVERIES, MAX_RETRIES) == (3, 5)


def test_a_task_runs_on_its_first_three_deliveries_and_never_on_the_fourth(app: Celery) -> None:
    runs: list[int] = []
    t = task(app, lambda: runs.append(1))

    for _ in range(MAX_DELIVERIES + 2):
        deliver(t)

    assert len(runs) == MAX_DELIVERIES


def test_an_abandoned_task_is_logged_with_its_name_and_counts(app: Celery) -> None:
    t = task(app, lambda: None)
    for _ in range(MAX_DELIVERIES):
        deliver(t)

    with capture_logs() as logs:
        deliver(t)

    (entry,) = [e for e in logs if e["event"] == "task_abandoned"]
    assert entry["task"] == t.name
    assert entry["task_id"] == "task-1"
    assert entry["deliveries"] == MAX_DELIVERIES + 1
    assert entry["log_level"] == "error"


def test_each_task_and_each_retry_is_counted_on_its_own(app: Celery, counter: Counter) -> None:
    # A retry is a new attempt: three deliveries of the first do not use up the second's.
    runs: list[int] = []
    t = task(app, lambda: runs.append(1))

    for _ in range(MAX_DELIVERIES):
        deliver(t, task_id="task-1", retries=0)
    deliver(t, task_id="task-1", retries=1)
    deliver(t, task_id="task-2", retries=0)

    assert len(runs) == MAX_DELIVERIES + 2
    assert set(counter.counts) == {
        "remitops:deliveries:task-1:0",
        "remitops:deliveries:task-1:1",
        "remitops:deliveries:task-2:0",
    }


def test_a_count_outlives_every_delivery_it_counts_then_expires(
    app: Celery, counter: Counter
) -> None:
    # Redis hands a task on after the visibility timeout; four of them cover every delivery.
    deliver(task(app, lambda: None))

    assert set(counter.expiry.values()) == {WorkerSettings().visibility_timeout_seconds * 4}


def test_without_its_count_a_task_does_not_run() -> None:
    app = create_celery(BROKER, WorkerSettings())
    app.delivery_counter = Counter(down=True)
    runs: list[int] = []
    t = task(app, lambda: runs.append(1))

    with pytest.raises(DeliveryCountError):
        deliver(t)
    assert runs == []


# --- Retries -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("retries", "seconds"), [(0, 30), (1, 60), (2, 120), (3, 240), (4, 480)])
def test_the_wait_doubles_from_thirty_seconds(retries: int, seconds: int) -> None:
    assert retry_delay(retries) == seconds


class Retried(Exception):
    """Stands in for Celery's Retry, which would otherwise run the retry at once, in process."""


@pytest.fixture
def retries_asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    def retry(self: Task, **options: Any) -> None:
        asked.append(options)
        raise Retried

    monkeypatch.setattr(RemitOpsTask, "retry", retry)
    return asked


@pytest.mark.parametrize("retries", range(MAX_RETRIES))
def test_a_temporary_error_is_retried_after_the_wait(
    app: Celery, retries_asked: list[dict[str, Any]], retries: int
) -> None:
    def fails() -> None:
        raise FetchError("GitHub answered 503", temporary=True)

    with pytest.raises(Retried):
        deliver(task(app, fails), retries=retries)

    (asked,) = retries_asked
    assert asked["countdown"] == retry_delay(retries)
    assert asked["max_retries"] == MAX_RETRIES
    assert isinstance(asked["exc"], FetchError)


def test_after_the_last_retry_a_temporary_error_fails_the_task(
    app: Celery, retries_asked: list[dict[str, Any]]
) -> None:
    def fails() -> None:
        raise Temporary

    with capture_logs() as logs, pytest.raises(Temporary):
        deliver(task(app, fails), retries=MAX_RETRIES)

    assert retries_asked == []
    assert [e["event"] for e in logs if e["log_level"] == "error"] == ["task_failed"]


@pytest.mark.parametrize(
    "error",
    [
        ValueError("a bug"),
        FetchError("hash mismatch", temporary=False),
        type("Says", (Exception,), {"temporary": "yes"})(),
    ],
    ids=["ordinary-error", "permanent-fetch-error", "temporary-not-true"],
)
def test_any_other_error_is_never_retried(
    app: Celery, retries_asked: list[dict[str, Any]], error: Exception
) -> None:
    def fails() -> None:
        raise error

    with pytest.raises(type(error)):
        deliver(task(app, fails))
    assert retries_asked == []


def test_a_failure_is_logged_with_the_errors_type_never_its_message(
    app: Celery, retries_asked: list[dict[str, Any]]
) -> None:
    # A message can carry data: a path, a token, a person's name.
    def fails() -> None:
        raise ValueError("secret-token-123")

    with capture_logs() as logs, pytest.raises(ValueError):
        deliver(task(app, fails))

    (entry,) = [e for e in logs if e["event"] == "task_failed"]
    assert entry["error"] == "ValueError"
    assert "secret-token-123" not in repr(logs)


# --- Every task has the limits -----------------------------------------------------------------


def test_a_task_gets_the_limits_without_asking(app: Celery) -> None:
    assert isinstance(task(app, lambda: None), RemitOpsTask)


def test_a_task_that_avoids_the_limits_stops_the_worker() -> None:
    app = create_celery(BROKER, WorkerSettings())

    def run(job_id: str) -> None: ...

    app.task(name="test.unbounded", base=Task, shared=False)(run)

    with pytest.raises(TaskArgumentError, match="RemitOpsTask"):
        app.finalize()
