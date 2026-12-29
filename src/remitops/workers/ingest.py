"""Queue ingestion runs, one task per source, for the bulk worker:

    python -m remitops.workers.ingest openshift-runbooks kubernetes-debugging
    python -m remitops.workers.ingest --all

Only names declared in the sources file are accepted, and only names travel to the broker. A new
commit arrives with a deployment, so an operator queues the runs after it; nothing schedules them.

Before queuing, the command logs in once as the ingest role, with the bulk worker's settings. A
run retries a failed connection, which may be an outage; a wrong password would then be retried
by every run for a quarter of an hour. Checked here, it stops the command at once (exit code 1)
and nothing is queued. The log says only that the login failed, never why: the database's words
may name the role or the host.
"""

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import Any, Protocol

import sqlalchemy
import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings
from remitops.knowledge.sources import load_sources
from remitops.workers.app import create_celery
from remitops.workers.tasks import BULK, INGEST_SOURCE

log = structlog.get_logger(__name__)
CONNECT_TIMEOUT_SECONDS = 10


class Sender(Protocol):
    def send_task(self, name: str, *args: Any, **kwargs: Any) -> Any: ...


def chosen(argv: Sequence[str], declared: Sequence[str]) -> tuple[str, ...]:
    """The sources to ingest. Anything else is a usage error (SystemExit 2), before any task."""
    parser = argparse.ArgumentParser(
        prog="python -m remitops.workers.ingest", description="Queue ingestion runs."
    )
    parser.add_argument("names", nargs="*", metavar="source", help="a declared source's name")
    parser.add_argument("--all", action="store_true", help="every declared source")
    arguments = parser.parse_args(list(argv))
    if arguments.all == bool(arguments.names):
        parser.error("name the sources to ingest, or give --all")
    if arguments.all:
        return tuple(sorted(declared))
    unknown = [name for name in arguments.names if name not in declared]
    if unknown:
        parser.error(f"not declared in the sources file: {', '.join(unknown)}")
    return tuple(arguments.names)


def queue(app: Sender, names: Sequence[str]) -> None:
    for name in names:
        app.send_task(INGEST_SOURCE, args=[name], queue=BULK)


def can_connect(url: str) -> bool:
    """Whether the role in the URL can log in and run a query."""
    engine = sqlalchemy.create_engine(
        url,
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    try:
        with engine.connect() as connection:
            connection.execute(sqlalchemy.text("SELECT 1"))
        return True
    except DBAPIError:
        return False
    finally:
        engine.dispose()


def queue_checked(app: Sender, names: Sequence[str], *, can_connect: Callable[[], bool]) -> bool:
    """Queue the runs if the ingest role can log in; otherwise queue nothing."""
    if not can_connect():
        log.error("ingest_login_failed")
        return False
    queue(app, names)
    log.info("ingestion_queued", sources=names)
    return True


def main(argv: Sequence[str] | None = None) -> None:
    settings = get_settings()
    declared = [source.name for source in load_sources(settings.sources_path)]
    names = chosen(sys.argv[1:] if argv is None else argv, declared)
    url = settings.db.require_ingest_url().get_secret_value()
    app = create_celery(settings.redis.core_url.get_secret_value(), settings.workers)
    if not queue_checked(app, names, can_connect=lambda: can_connect(url)):
        raise SystemExit(1)


if __name__ == "__main__":
    configure_logging("INFO")
    main()
