"""The ingestion task and the command that queues it, without a database or a network.

The task carries only the source's name, on the bulk queue, where the only worker holding the
ingest role's credentials listens. What a run does is tested against Postgres in
tests/integration/test_ingest_write.py; here, that the task starts it and reports it.
"""

from typing import Any

import pytest
from celery import Celery
from structlog.testing import capture_logs

from remitops.core.logging import redact_secrets
from remitops.core.settings import WorkerSettings
from remitops.knowledge.embed import EmbedSummary
from remitops.knowledge.ingest import Summary
from remitops.workers import tasks
from remitops.workers.app import RemitOpsTask, create_celery
from remitops.workers.ingest import chosen, queue, queue_checked
from remitops.workers.tasks import EMBED_SOURCE, INGEST_SOURCE, register
from tests.unit.workers.test_task_limits import BROKER, Counter

COMMIT = "0123456789abcdef0123456789abcdef01234567"
NAMES = ("prometheus-operator-runbooks", "kubernetes-debugging", "openshift-runbooks")


@pytest.fixture
def app() -> Celery:
    app = create_celery(BROKER, WorkerSettings())
    app.delivery_counter = Counter()
    register(app)
    # A finished ingestion queues an embedding run; no broker runs here, so nothing is sent.
    # The tests about queueing replace this with their own recorder.
    app.send_task = lambda name, *args, **options: None  # type: ignore[method-assign]
    return app


# --- The task ----------------------------------------------------------------------------------


def test_the_task_runs_on_the_bulk_queue_within_the_limits(app: Celery) -> None:
    app.finalize()  # checks every task, as a worker does before its first task

    task = app.tasks[INGEST_SOURCE]
    assert INGEST_SOURCE == "knowledge.ingest_source"
    assert isinstance(task, RemitOpsTask)
    # Where Celery's own router sends it, as when the API or the command queues it.
    assert app.amqp.router.route({}, INGEST_SOURCE)["queue"].name == "bulk"


def test_the_task_ingests_the_source_it_names_and_logs_the_counts(
    app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def run(source_name: str) -> Summary:
        started.append(source_name)
        return Summary(source_name, COMMIT, added=2, changed=1, removed=0, unchanged=5)

    monkeypatch.setattr(tasks, "run", run)

    with capture_logs() as logs:
        app.tasks[INGEST_SOURCE].apply(args=["openshift-runbooks"], throw=True)

    assert started == ["openshift-runbooks"]
    assert {
        "event": "source_ingested",
        "source": "openshift-runbooks",
        "commit": COMMIT,
        "added": 2,
        "changed": 1,
        "removed": 0,
        "unchanged": 5,
        "downloaded": 0,
        "skipped": {},
        "rechunked": 0,
        "sections": {"added": 0, "kept": 0, "removed": 0},
        "chunks": {"added": 0, "kept": 0, "removed": 0},
        "code_units": {"added": 0, "kept": 0, "removed": 0},
        "redacted": [],
        "log_level": "info",
    } in logs


def test_redaction_counts_survive_the_log_masking(
    app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kinds named like secrets ("password", "github_token") would be masked as keys; as values
    # in [kind, count] pairs they are not, and a count is never a secret.
    async def run(source_name: str) -> Summary:
        counts = {"email": 3, "github_token": 2, "password": 1}
        return Summary(source_name, COMMIT, 0, 0, 0, 0, redacted=counts)

    monkeypatch.setattr(tasks, "run", run)

    with capture_logs() as logs:
        app.tasks[INGEST_SOURCE].apply(args=["openshift-runbooks"], throw=True)

    ingested = next(log for log in logs if log["event"] == "source_ingested")
    masked = redact_secrets(None, "info", dict(ingested))
    assert masked["redacted"] == [["email", 3], ["github_token", 2], ["password", 1]]


# --- Embedding after ingestion (S2-7b) ----------------------------------------------------------


def test_the_embedding_task_runs_on_the_bulk_queue_within_the_limits(app: Celery) -> None:
    # On bulk, whose worker alone holds the ingest role and the OpenAI key.
    app.finalize()

    assert EMBED_SOURCE == "knowledge.embed_source"
    assert isinstance(app.tasks[EMBED_SOURCE], RemitOpsTask)
    assert app.amqp.router.route({}, EMBED_SOURCE)["queue"].name == "bulk"


def test_an_ingested_source_is_queued_for_embedding_by_its_name_only(
    app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run(source_name: str) -> Summary:
        return Summary(source_name, COMMIT, added=0, changed=0, removed=0, unchanged=5)

    sent: list[tuple[str, Any]] = []
    monkeypatch.setattr(tasks, "run", run)
    monkeypatch.setattr(app, "send_task", lambda name, **options: sent.append((name, options)))

    app.tasks[INGEST_SOURCE].apply(args=["openshift-runbooks"], throw=True)

    # Even with nothing changed: chunks left without a vector by an earlier run get one.
    assert sent == [(EMBED_SOURCE, {"args": ["openshift-runbooks"]})]


def test_a_failed_ingestion_queues_no_embedding(
    app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run(source_name: str) -> Summary:
        raise RuntimeError("the run failed")

    sent: list[str] = []
    monkeypatch.setattr(tasks, "run", run)
    monkeypatch.setattr(app, "send_task", lambda name, **options: sent.append(name))

    with pytest.raises(RuntimeError):
        app.tasks[INGEST_SOURCE].apply(args=["openshift-runbooks"], throw=True)

    assert sent == []


def test_the_embedding_task_embeds_the_source_it_names_and_logs_the_counts(
    app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def embed(source_name: str) -> tuple[EmbedSummary, int]:
        started.append(source_name)
        # Filling a model before a switch (S2-7c): the log names which table, and that it is
        # not the one search reads yet.
        summary = EmbedSummary(
            source_name,
            "text-embedding-3-large",
            embedded=12,
            too_long=1,
            already=300,
            dimensions=1536,
            active=False,
        )
        return summary, 5  # 5 of the 12 from the embedding cache (S2-12)

    monkeypatch.setattr(tasks, "embed", embed)

    with capture_logs() as logs:
        app.tasks[EMBED_SOURCE].apply(args=["openshift-runbooks"], throw=True)

    assert started == ["openshift-runbooks"]
    assert {
        "event": "source_embedded",
        "source": "openshift-runbooks",
        "model": "text-embedding-3-large",
        "dimensions": 1536,
        "active": False,
        "embedded": 12,
        "from_cache": 5,
        "too_long": 1,
        "already": 300,
        "log_level": "info",
    } in logs


# --- The command that queues runs --------------------------------------------------------------


def test_named_sources_are_queued_in_the_order_given() -> None:
    assert chosen(["openshift-runbooks", "kubernetes-debugging"], NAMES) == (
        "openshift-runbooks",
        "kubernetes-debugging",
    )


def test_all_means_every_declared_source_in_name_order() -> None:
    assert chosen(["--all"], NAMES) == tuple(sorted(NAMES))


@pytest.mark.parametrize(
    "argv",
    [[], ["--all", "openshift-runbooks"], ["payments-runbooks"]],
    ids=["nothing", "all-and-a-name", "an-undeclared-name"],
)
def test_anything_else_is_refused_before_a_task_is_queued(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        chosen(argv, NAMES)

    assert refused.value.code == 2  # a usage error, as argparse reports it


class Sender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def send_task(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.sent.append((name, args, kwargs))


def test_each_run_is_queued_on_bulk_with_the_name_only() -> None:
    sender = Sender()

    queue(sender, ("kubernetes-debugging", "openshift-runbooks"))

    assert sender.sent == [
        (INGEST_SOURCE, (), {"args": ["kubernetes-debugging"], "queue": "bulk"}),
        (INGEST_SOURCE, (), {"args": ["openshift-runbooks"], "queue": "bulk"}),
    ]


# --- The login check before queuing --------------------------------------------------------------


def test_runs_are_queued_once_the_ingest_role_can_log_in() -> None:
    sender = Sender()

    with capture_logs() as logs:
        queued = queue_checked(sender, ("openshift-runbooks",), can_connect=lambda: True)

    assert queued is True
    assert [kwargs for _, _, kwargs in sender.sent] == [
        {"args": ["openshift-runbooks"], "queue": "bulk"}
    ]
    queued_event = {"event": "ingestion_queued", "sources": ("openshift-runbooks",)}
    assert {**queued_event, "log_level": "info"} in logs


def test_nothing_is_queued_when_the_ingest_role_cannot_log_in() -> None:
    # A wrong password would otherwise be retried for a quarter of an hour by every run.
    sender = Sender()

    with capture_logs() as logs:
        queued = queue_checked(sender, ("openshift-runbooks",), can_connect=lambda: False)

    assert queued is False
    assert sender.sent == []
    assert logs == [{"event": "ingest_login_failed", "log_level": "error"}]  # nothing else said
