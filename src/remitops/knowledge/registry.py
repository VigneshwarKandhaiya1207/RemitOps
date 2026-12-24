"""The registry of sources: sources/sources.yaml, written into the database at deployment.

The database checks every document and access entry the ingest role writes against this
registry (migration 0007), so it must match the reviewed file exactly. setup writes it as the
migrator, after the policy version, in one transaction: all of the file or none of it.

- A source not yet registered is added, with its readers.
- A new commit, address or licence changes the source in place. Its documents stay, and the next
  ingestion compares them with the new commit.
- New readers, owner team or classification replace the source, and its documents go with it.
  They were written for the old access, so they must not stay readable under it; the next
  ingestion writes them again under the new access.
- A source gone from the file is removed, with its documents.

Usage:  python -m remitops.knowledge.registry
"""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import Connection, Engine, create_engine, pool, text

from remitops.core.logging import configure_logging
from remitops.core.settings import get_settings
from remitops.knowledge.sources import Source, SourcesError, load_sources

CONNECT_TIMEOUT_SECONDS = 10

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Changes:
    """The names of the sources each kind of change applied to, in name order."""

    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()


# Two deployments at the same moment write one after the other, never interleaved. Readers, and
# ingestion's foreign key checks, are not blocked.
_LOCK = text("LOCK TABLE remitops.sources IN SHARE ROW EXCLUSIVE MODE")
_SOURCES = text(
    "SELECT id, name, kind, url, licence, revision, owner_team, classification"
    " FROM remitops.sources"
)
_READERS = text("SELECT source_id, grantee_type, grantee FROM remitops.source_readers")
_ADD = text(
    "INSERT INTO remitops.sources"
    " (name, kind, url, licence, revision, owner_team, classification)"
    " VALUES (:name, :kind, :url, :licence, :revision, :owner_team, :classification)"
    " RETURNING id"
)
_ADD_READER = text(
    "INSERT INTO remitops.source_readers (source_id, grantee_type, grantee)"
    " VALUES (:source_id, :grantee_type, :grantee)"
)
_UPDATE = text(
    "UPDATE remitops.sources SET kind = :kind, url = :url, licence = :licence,"
    " revision = :revision WHERE id = :id"
)
# Removes the source's readers and documents too, and with the documents their access entries
# and chunks (foreign keys ON DELETE CASCADE).
_REMOVE = text("DELETE FROM remitops.sources WHERE id = :id")


def _where(source: Source) -> tuple[Any, ...]:
    return (source.kind, source.url, source.licence, source.commit)


def _access(source: Source) -> tuple[Any, ...]:
    return (source.owner_team, source.classification, source.acl)


def _add(connection: Connection, source: Source) -> None:
    source_id = connection.execute(
        _ADD,
        {
            "name": source.name,
            "kind": source.kind,
            "url": source.url,
            "licence": source.licence,
            "revision": source.commit,
            "owner_team": source.owner_team,
            "classification": source.classification,
        },
    ).scalar_one()
    connection.execute(
        _ADD_READER,
        [
            {"source_id": source_id, "grantee_type": grantee_type, "grantee": grantee}
            for grantee_type, grantee in sorted(source.acl)
        ],
    )


def sync_registry(connection: Connection, sources: Iterable[Source]) -> Changes:
    """Make the registry match these sources. The caller owns the transaction."""
    wanted = {source.name: source for source in sources}
    connection.execute(_LOCK)

    readers: dict[Any, set[tuple[str, str]]] = {}
    for source_id, grantee_type, grantee in connection.execute(_READERS):
        readers.setdefault(source_id, set()).add((grantee_type, grantee))
    current = {
        name: (source_id, (kind, url, licence, revision), (owner, classification))
        for source_id, name, kind, url, licence, revision, owner, classification in (
            connection.execute(_SOURCES)
        )
    }

    added: list[str] = []
    updated: list[str] = []
    replaced: list[str] = []
    removed: list[str] = []
    for name in sorted(current.keys() - wanted.keys()):
        connection.execute(_REMOVE, {"id": current[name][0]})
        removed.append(name)
    for name, source in sorted(wanted.items()):
        if name not in current:
            _add(connection, source)
            added.append(name)
            continue
        source_id, where, (owner, classification) = current[name]
        access = (owner, classification, frozenset(readers.get(source_id, set())))
        if access != _access(source):
            connection.execute(_REMOVE, {"id": source_id})
            _add(connection, source)
            replaced.append(name)
        elif where != _where(source):
            kind, url, licence, commit = _where(source)
            connection.execute(
                _UPDATE,
                {"id": source_id, "kind": kind, "url": url, "licence": licence, "revision": commit},
            )
            updated.append(name)

    return Changes(tuple(added), tuple(updated), tuple(replaced), tuple(removed))


def register(engine: Engine, path: Path) -> Changes:
    """Load the file, then write it in one transaction. A file that does not load changes nothing.

    Raises SourcesError if the file cannot be used.
    """
    sources = load_sources(path)
    with engine.begin() as connection:
        return sync_registry(connection, sources)


def main() -> None:
    """Write the sources file into the registry, or stop the deployment."""
    settings = get_settings()
    engine = create_engine(
        settings.db.require_migrator_url().get_secret_value(),
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    try:
        changes = register(engine, settings.sources_path)
    except SourcesError as error:
        log.error("sources refused", reason=str(error))
        raise SystemExit(1) from None
    finally:
        engine.dispose()
    log.info(
        "sources recorded",
        added=changes.added,
        updated=changes.updated,
        replaced=changes.replaced,
        removed=changes.removed,
    )


if __name__ == "__main__":
    configure_logging("INFO")
    main()
