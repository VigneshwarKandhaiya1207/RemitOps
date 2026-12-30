"""The tasks workers run, registered on the application by register().

knowledge.ingest_source ingests one declared source. It runs on the bulk queue, whose worker
alone holds the ingest role's credentials, and carries only the source's name: the source itself
is read from the sources file in the image. Being a RemitOpsTask, it is delivered at most
MAX_DELIVERIES times, and a temporary error (a timeout, a rate limit, a busy source, a database
outage by its SQLSTATE) is retried later with backoff; any other error fails it at once. A
detectors file that cannot be trusted (guardrails/redaction.yaml) is such an error: nothing is
ingested unredacted.
"""

import asyncio

import httpx2
import structlog
from celery import Celery
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from remitops.core.settings import get_settings
from remitops.knowledge.ingest import Summary, ingest, load_source
from remitops.knowledge.preparation import preparer

INGEST_SOURCE = "knowledge.ingest_source"
BULK = "bulk"
CONNECT_TIMEOUT_SECONDS = 10

log = structlog.get_logger(__name__)


async def run(source_name: str) -> Summary:
    """One ingestion run, with an engine and a client of its own.

    An engine belongs to one event loop, and each task runs on a new one, so nothing is kept
    between runs; NullPool, because a run needs one connection at a time.
    """
    settings = get_settings()
    source = load_source(settings.sources_path, source_name)
    # Before any connection: a detectors file that fails its own examples stops the run here.
    prepare = preparer(settings.knowledge, settings.redaction_path)
    engine = create_async_engine(
        settings.db.require_ingest_url().get_secret_value(),
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    try:
        # The fetcher sets the headers, the timeout and "no redirects" on every request.
        async with httpx2.AsyncClient() as http:
            return await ingest(source, engine, http, prepare)
    finally:
        await engine.dispose()


def ingest_source(source_name: str) -> None:
    summary = asyncio.run(run(source_name))
    log.info(
        "source_ingested",
        source=summary.source_name,
        commit=summary.commit,
        added=summary.added,
        changed=summary.changed,
        removed=summary.removed,
        unchanged=summary.unchanged,
        downloaded=summary.downloaded,
        skipped=summary.skipped,
        rechunked=summary.rechunked,
        sections=summary.sections,
        chunks=summary.chunks,
        code_units=summary.code_units,
        # As [kind, count] pairs: kinds such as "password" or "github_token" are names the log
        # masking hides when they are keys, and a count is never a secret. The audit has the dict.
        redacted=[[kind, count] for kind, count in summary.redacted.items()],
    )


def register(app: Celery) -> None:
    """Register every task on the application, before it is finalised.

    Each task's queue is a route: Celery 5.7 deprecates the queue option on a task itself.
    """
    app.task(name=INGEST_SOURCE, shared=False)(ingest_source)
    app.conf.task_routes = {**(app.conf.task_routes or {}), INGEST_SOURCE: {"queue": BULK}}
