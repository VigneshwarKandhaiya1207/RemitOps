"""The Celery application: queues, reliability, and what a task may receive.

Nothing here connects to Redis: creating the application opens no connection. The test that
kills a worker and sees its task run again is in tests/integration/test_worker_redelivery.py.
"""

import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from remitops.core.settings import WorkerSettings
from remitops.workers.app import QUEUES, TaskArgumentError, create_celery

BROKER = "redis://127.0.0.1:6379/0"


def config() -> Any:
    return create_celery(BROKER, WorkerSettings()).conf


# --- Reliability -------------------------------------------------------------------------------


def test_a_task_is_acknowledged_only_after_it_finishes() -> None:
    conf = config()

    assert conf.task_acks_late is True  # if the worker dies mid-task, Redis hands the task on
    assert conf.task_reject_on_worker_lost is True  # and so does a pool child that dies
    assert conf.worker_prefetch_multiplier == 1  # a worker never holds tasks it has not started


def test_redis_waits_longer_than_any_task_may_run_before_handing_it_on() -> None:
    conf = create_celery(BROKER, WorkerSettings(visibility_timeout_seconds=900)).conf

    assert conf.broker_transport_options["visibility_timeout"] == 900


def test_workers_look_for_abandoned_tasks_every_ten_seconds() -> None:
    # Kombu's defaults scan only every tenth time, every 10 s: about 100 s after the visibility
    # timeout has passed. One cheap Redis query every 10 s hands an abandoned task on sooner.
    options = config().broker_transport_options

    assert (options["unacked_restore_interval"], options["unacked_restore_throttle"]) == (10, 1)


def test_every_task_has_a_time_limit_and_a_warning_before_it() -> None:
    conf = create_celery(BROKER, WorkerSettings(time_limit_seconds=600)).conf

    assert conf.task_time_limit == 600
    assert conf.task_soft_time_limit == 540


def test_the_defaults() -> None:
    settings = WorkerSettings()

    assert (settings.visibility_timeout_seconds, settings.time_limit_seconds) == (7200, 600)


def test_a_visibility_timeout_shorter_than_the_time_limit_is_refused() -> None:
    # Redis would hand a task that is still running to a second worker: it would run twice.
    with pytest.raises(ValidationError):
        WorkerSettings(visibility_timeout_seconds=600, time_limit_seconds=600)


# --- Queues, messages and results --------------------------------------------------------------


def test_there_are_three_queues_and_no_others() -> None:
    conf = config()

    assert QUEUES == ("urgent", "normal", "bulk")
    assert {queue.name for queue in conf.task_queues} == set(QUEUES)
    assert conf.task_default_queue == "normal"
    assert conf.task_create_missing_queues is False  # a misspelt queue fails, never appears


def test_each_queue_receives_only_its_own_tasks() -> None:
    # A queue without its own exchange and routing key takes the default queue's: every queue
    # would then be bound to "normal", and a task sent to one would land in all three.
    for queue in config().task_queues:
        assert (queue.exchange.name, queue.exchange.type, queue.routing_key) == (
            queue.name,
            "direct",
            queue.name,
        )


def test_messages_are_json_only() -> None:
    # Pickle would let whoever can write to the broker run code in the worker.
    conf = config()

    assert (conf.task_serializer, conf.accept_content) == ("json", ["json"])


def test_no_results_are_stored_in_the_broker() -> None:
    # Tasks write what they produce to Postgres, under its rules; Redis keeps only the queue.
    conf = config()

    assert conf.task_ignore_result is True
    assert conf.result_backend is None


def test_celery_leaves_logging_to_the_application() -> None:
    assert config().worker_hijack_root_logger is False


# --- What a task may receive -------------------------------------------------------------------


def test_a_task_that_receives_only_identifiers_is_accepted() -> None:
    app = create_celery(BROKER, WorkerSettings())

    @app.task(name="test.ingest", shared=False)
    def ingest(document_id: uuid.UUID, source_name: str, attempt: int, force: bool) -> None: ...

    app.finalize()

    assert "test.ingest" in app.tasks


def test_a_bound_task_may_receive_itself() -> None:
    app = create_celery(BROKER, WorkerSettings())

    @app.task(name="test.bound", shared=False, bind=True)
    def bound(self: Any, run_id: uuid.UUID) -> None: ...

    app.finalize()

    assert "test.bound" in app.tasks


def content(text: str) -> None: ...
def payload(details: dict[str, str]) -> None: ...
def anything(*args: str) -> None: ...
def keywords(**kwargs: str) -> None: ...
def unannotated(document_id) -> None: ...  # no annotation at all


@pytest.mark.parametrize(
    "function",
    [content, payload, anything, keywords, unannotated],
    ids=["text", "a-dict", "star-args", "star-kwargs", "no-annotation"],
)
def test_a_task_that_could_receive_content_stops_the_worker_from_starting(function: Any) -> None:
    # Task arguments are visible to anyone who can read the broker or Flower: identifiers only.
    app = create_celery(BROKER, WorkerSettings())
    app.task(name=f"test.{function.__name__}", shared=False)(function)

    with pytest.raises(TaskArgumentError):
        app.finalize()


def test_a_task_allowed_to_run_longer_than_the_visibility_timeout_is_refused() -> None:
    app = create_celery(BROKER, WorkerSettings(visibility_timeout_seconds=900))

    @app.task(name="test.long", shared=False, time_limit=900)
    def long(run_id: uuid.UUID) -> None: ...

    with pytest.raises(TaskArgumentError):
        app.finalize()


def test_the_error_names_the_task() -> None:
    app = create_celery(BROKER, WorkerSettings())
    app.task(name="test.bad", shared=False)(content)

    with pytest.raises(TaskArgumentError, match=r"test\.bad"):
        app.finalize()
