"""A worker application for test_worker_redelivery.py, started as a real worker process.

test.redelivered counts its attempts in Redis. The first attempt sleeps, so the test can kill
the worker while it runs; any later attempt records that it finished.

test.crashes counts its runs, then kills its own worker every time, as a task that runs out of
memory would. Only the delivery limit stops it.
"""

import os
import time

from redis import Redis

from remitops.core.settings import WorkerSettings
from remitops.workers.app import create_celery

BROKER = os.environ["REMITOPS_TEST_REDIS_URL"]
# Seconds, not hours: the test waits this long for Redis to hand the task on.
SETTINGS = WorkerSettings(visibility_timeout_seconds=10, time_limit_seconds=9)
FIRST_ATTEMPT_SECONDS = 8  # the test kills the worker long before this ends

app = create_celery(BROKER, SETTINGS)
redis = Redis.from_url(BROKER, socket_timeout=5)


@app.task(name="test.redelivered", shared=False)
def redelivered(job_id: str) -> None:
    attempts = redis.incr(f"test:{job_id}:attempts")
    if attempts == 1:
        time.sleep(FIRST_ATTEMPT_SECONDS)
    redis.set(f"test:{job_id}:finished", attempts)


@app.task(name="test.crashes", shared=False)
def crashes(job_id: str) -> None:
    redis.incr(f"test:{job_id}:runs")
    os._exit(1)  # the whole worker process, at once: no chance to tell Redis anything
