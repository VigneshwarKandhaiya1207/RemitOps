"""The tasks workers run, registered on the application by register().

knowledge.ingest_source ingests one declared source. It runs on the bulk queue, whose worker
alone holds the ingest role's credentials, and carries only the source's name: the source itself
is read from the sources file in the image. Being a RemitOpsTask, it is delivered at most
MAX_DELIVERIES times, and a temporary error (a timeout, a rate limit, a busy source, a database
outage by its SQLSTATE) is retried later with backoff; any other error fails it at once. A
detectors file that cannot be trusted (guardrails/redaction.yaml) is such an error: nothing is
ingested unredacted.

Once a run has written, it queues knowledge.embed_source for the same source, by name only, even
when nothing changed: chunks an earlier run left without a vector get one. Embedding is a task
of its own (S2-7b), on the same queue, so a model's rate limit retries the embedding, never the
ingestion; the bulk worker alone holds the model's key.
"""

import asyncio

import httpx2
import structlog
from celery import Celery
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from remitops.core.settings import get_settings
from remitops.knowledge.embed import EmbedSummary, embed_source
from remitops.knowledge.embedding_cache import CachedEmbeddings
from remitops.knowledge.embeddings import check_fits, open_provider
from remitops.knowledge.ingest import Summary, ingest, load_source
from remitops.knowledge.preparation import preparer

INGEST_SOURCE = "knowledge.ingest_source"
EMBED_SOURCE = "knowledge.embed_source"
BULK = "bulk"
CONNECT_TIMEOUT_SECONDS = 10
CACHE_TIMEOUT_SECONDS = 3  # the cache's client; each GET or SET has its own, shorter, limit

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


async def embed(source_name: str) -> tuple[EmbedSummary, int]:
    """One embedding run, with an engine, a client, a provider and a cache client of its own.

    Returns the summary and how many texts came from the embedding cache (S2-12).
    """
    settings = get_settings()
    load_source(settings.sources_path, source_name)  # a name the sources file declares
    engine = create_async_engine(
        settings.db.require_ingest_url().get_secret_value(),
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    cache = Redis.from_url(
        settings.redis.cache_url.get_secret_value(),
        socket_timeout=CACHE_TIMEOUT_SECONDS,
        socket_connect_timeout=CACHE_TIMEOUT_SECONDS,
    )
    try:
        # The provider sets the timeout and "no redirects" on every request.
        async with httpx2.AsyncClient() as http:
            provider = await open_provider(settings.embeddings, http)
            # Before any text is sent: a model that cannot hold the largest chunk is refused.
            check_fits(provider.max_input_tokens, settings.knowledge)
            cached = CachedEmbeddings(provider, cache, provider_kind=settings.embeddings.provider)
            summary = await embed_source(
                source_name,
                engine,
                cached,
                provider_kind=settings.embeddings.provider,
                max_texts=settings.embeddings.max_texts_per_run,
            )
            return summary, cached.cached
    finally:
        await cache.aclose()
        await engine.dispose()


def embed_source_task(source_name: str) -> None:
    summary, from_cache = asyncio.run(embed(source_name))
    log.info(
        "source_embedded",
        source=summary.source_name,
        model=summary.model,
        dimensions=summary.dimensions,
        active=summary.active,
        embedded=summary.embedded,
        from_cache=from_cache,  # of the texts embedded, how many the model was not sent
        too_long=summary.too_long,
        already=summary.already,
    )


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

    def ingest_then_embed(source_name: str) -> None:
        ingest_source(source_name)
        # Only once the run has written: a failed run raises above and queues nothing.
        app.send_task(EMBED_SOURCE, args=[source_name])

    app.task(name=INGEST_SOURCE, shared=False)(ingest_then_embed)
    app.task(name=EMBED_SOURCE, shared=False)(embed_source_task)
    app.conf.task_routes = {
        **(app.conf.task_routes or {}),
        INGEST_SOURCE: {"queue": BULK},
        EMBED_SOURCE: {"queue": BULK},
    }
