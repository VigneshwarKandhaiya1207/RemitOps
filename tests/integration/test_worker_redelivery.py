"""A worker killed in the middle of a task: the task runs again on the next worker, not lost; and
a task that kills every worker it runs on is given up after three deliveries.

Real worker processes against the throwaway Redis, with the visibility timeout cut to seconds.
The worker is killed outright, as by the kernel's out-of-memory killer, so it cannot tell Redis
anything: the task is handed on only because it was never acknowledged.

(task_reject_on_worker_lost covers a pool child dying under a living worker. It needs the prefork
pool, which Windows lacks, so the unit tests check that setting instead.)

Linux only. A Windows worker runs Celery's blocking loop, where Kombu looks for abandoned tasks
only after a poll that returns nothing at all; Redis answers every empty wait, so that never
happens and an abandoned task is never handed on. The workers run on Linux, in their containers
and in CI, which runs this test.
"""

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from redis import Redis

from tests.integration.conftest import LOCAL_HOSTS

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform == "win32", reason="Kombu never hands on abandoned tasks on Windows"
    ),
]

ROOT = Path(__file__).resolve().parents[2]
START_SECONDS = 60  # a worker's first start is slow on a busy computer
HAND_ON_SECONDS = 60  # the visibility timeout, then the next look for abandoned tasks


def wait_for(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.5)
    return False


@pytest.fixture
def redis_url() -> Iterator[str]:
    url = os.environ.get("REMITOPS_TEST_REDIS_URL")
    if not url:
        pytest.skip("set REMITOPS_TEST_REDIS_URL to run tests against a throwaway Redis")
    if urlsplit(url).hostname not in LOCAL_HOSTS:
        pytest.fail("refusing to empty a non-local Redis")
    client = Redis.from_url(url, socket_timeout=5)
    client.flushdb()
    yield url
    client.flushdb()
    client.close()


@pytest.fixture
def start_worker(redis_url: str) -> Iterator[Callable[[], subprocess.Popen[bytes]]]:
    started: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        worker = subprocess.Popen(  # noqa: S603  # a fixed command, this Python's own Celery
            [
                sys.executable,
                "-m",
                "celery",
                "--app=tests.integration.worker_app",
                "worker",
                "--pool=solo",
                "--queues=normal",
                "--loglevel=WARNING",
                "--without-gossip",
                "--without-mingle",
                "--without-heartbeat",
                f"--hostname=test-{uuid.uuid4().hex[:8]}@%h",
            ],
            cwd=ROOT,
            env={**os.environ, "REMITOPS_TEST_REDIS_URL": redis_url, "PYTHONPATH": str(ROOT)},
        )
        started.append(worker)
        return worker

    yield start
    for worker in started:
        worker.kill()
        worker.wait(timeout=30)


def test_a_task_interrupted_by_a_dead_worker_runs_again(
    redis_url: str, start_worker: Callable[[], subprocess.Popen[bytes]]
) -> None:
    from tests.integration.worker_app import app

    redis = Redis.from_url(redis_url, socket_timeout=5)
    job = uuid.uuid4().hex
    attempts, finished = f"test:{job}:attempts", f"test:{job}:finished"

    first = start_worker()
    app.send_task("test.redelivered", args=[job], queue="normal")
    assert wait_for(lambda: redis.get(attempts) == b"1", START_SECONDS), "the task never started"

    first.kill()  # mid-task: the first attempt is still asleep
    first.wait(timeout=30)
    assert redis.get(finished) is None

    start_worker()
    assert wait_for(lambda: redis.get(finished) is not None, START_SECONDS + HAND_ON_SECONDS)
    assert redis.get(finished) == b"2"  # the same task, its second attempt
    redis.close()


def test_a_task_that_kills_every_worker_runs_three_times_then_never_again(
    redis_url: str, start_worker: Callable[[], subprocess.Popen[bytes]]
) -> None:
    from remitops.workers.app import MAX_DELIVERIES
    from tests.integration.worker_app import app

    redis = Redis.from_url(redis_url, socket_timeout=5)
    job = uuid.uuid4().hex
    runs = f"test:{job}:runs"
    app.send_task("test.crashes", args=[job], queue="normal")

    def counts() -> list[bytes | None]:
        return [redis.get(key) for key in redis.keys("remitops:deliveries:*")]

    def ran(times: int) -> Callable[[], bool]:
        return lambda: redis.get(runs) == str(times).encode()

    for delivery in range(1, MAX_DELIVERIES + 1):
        worker = start_worker()
        assert wait_for(ran(delivery), START_SECONDS + HAND_ON_SECONDS), f"delivery {delivery}"
        assert worker.wait(timeout=30) != 0  # the task killed it

    # The next delivery is counted, refused and acknowledged: the worker survives, the task is gone.
    survivor = start_worker()
    abandoned = wait_for(lambda: counts() == [b"4"], START_SECONDS + HAND_ON_SECONDS)
    assert abandoned, f"never abandoned: {counts()}"
    assert wait_for(lambda: redis.hlen("unacked") == 0, 30)
    time.sleep(25)  # longer than a visibility timeout and a look for abandoned tasks
    assert redis.get(runs) == str(MAX_DELIVERIES).encode()
    assert survivor.poll() is None
    redis.close()
