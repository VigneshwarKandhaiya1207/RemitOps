"""Ingesting one source: fetch it at its pinned commit, then write what changed, as one change.

    summary = await ingest(source, engine, http, preparer)

The engine connects as remitops_ingest, the only role that writes runbooks. The database checks
every row it writes against the registry that setup wrote (migration 0007), so this module
cannot grant a runbook to an extra reader even by mistake; it copies owner team, classification
and readers from the registry so that the code and the check agree.

1. Fetch, outside any transaction: the network may take minutes, and no lock is held meanwhile.
   A pinned commit makes the fetch repeatable, so a second delivery fetches the same files.
2. One transaction, under one lock per source: every change is saved, or none is, and two runs
   of the same source never write at once. Waiting for the lock is bounded; a run that waits too
   long is tried again later.
3. Inside it, the source must still be the registry's: same commit, address, licence, owner
   team, classification and readers. If not, the image's sources file and the database disagree,
   a broken deployment: the run is refused, not guessed.
4. Each file is compared with the stored document of the same path: new ones are added with the
   registry's readers, changed ones get a new version, documents whose file is gone are removed
   with their access entries and chunks, and the rest is not touched.
5. A new or changed file, or one whose chunks were made with other keys (another chunker,
   other limits, another redaction version), is redacted and chunked again (preparation.py).
   Its chunks are matched to the stored ones by hash: a match keeps its row and is moved only if
   its place changed, so a run that changes nothing writes no row (ADR-0005). A new key alone
   does not give the document a new version: its runbook did not change.
6. The audit entry, knowledge.ingested, holds counts only, and is saved with the documents.

A source the fetcher refuses for good (a wrong licence, a hash that does not match) is recorded
as knowledge.refused in a transaction of its own, then the error is raised again. An error that
may pass (a timeout, a rate limit) records nothing: the task tries again, and one entry per
attempt would only be noise.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from psycopg.errors import LockNotAvailable
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from remitops.audit.log import append
from remitops.knowledge.github import Fetched, FetchedFile, FetchError, Limits, fetch_source
from remitops.knowledge.preparation import Prepared, Preparer, StoredChunk, reconcile, stale
from remitops.knowledge.sources import Source, load_sources

LOCK_TIMEOUT_MS = 60_000


class IngestError(Exception):
    """A run cannot write the source. temporary says whether trying again later may help."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class Plan:
    """What a run writes. Each list is in path order."""

    added: tuple[FetchedFile, ...] = ()
    changed: tuple[FetchedFile, ...] = ()
    removed: tuple[str, ...] = ()  # paths
    unchanged: tuple[str, ...] = ()  # paths


@dataclass(frozen=True)
class Summary:
    source_name: str
    commit: str
    added: int
    changed: int
    removed: int
    unchanged: int
    skipped: dict[str, int] = field(default_factory=dict)  # files the fetcher skipped, by reason
    rechunked: int = 0  # unchanged files chunked again, for another chunking or redaction key
    # Chunks of the documents written; a removed document's chunks go with it, uncounted.
    chunks: dict[str, int] = field(default_factory=lambda: {"added": 0, "kept": 0, "removed": 0})
    redacted: dict[str, int] = field(default_factory=dict)  # by kind, in the files processed


def compare(files: Iterable[FetchedFile], stored: Mapping[str, str]) -> Plan:
    """Compare fetched files with stored documents, given as path -> content hash."""
    fetched = {file.path: file for file in files}
    kept = sorted(fetched.keys() & stored.keys())
    return Plan(
        added=tuple(fetched[path] for path in sorted(fetched.keys() - stored.keys())),
        changed=tuple(fetched[p] for p in kept if fetched[p].content_hash != stored[p]),
        removed=tuple(sorted(stored.keys() - fetched.keys())),
        unchanged=tuple(p for p in kept if fetched[p].content_hash == stored[p]),
    )


def load_source(path: Path, name: str) -> Source:
    """The source of that name in the sources file. Raises SourcesError if the file is wrong."""
    for source in load_sources(path):
        if source.name == name:
            return source
    raise IngestError(f"{name} is not declared in {path}")


def lock_key(source: Source) -> str:
    """The name of the source's lock, as Postgres's advisory locks take it (hashed to a number)."""
    return f"remitops.ingest:{source.name}"


_LOCK_TIMEOUT = text("SELECT set_config('lock_timeout', :timeout, true)")
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_REGISTERED = text(
    "SELECT id, kind, url, licence, revision, owner_team, classification"
    " FROM remitops.sources WHERE name = :name"
)
_READERS = text(
    "SELECT grantee_type, grantee FROM remitops.source_readers WHERE source_id = :source_id"
)
_STORED = text(
    "SELECT id, path, content_hash, chunking, redaction"
    " FROM remitops.documents WHERE source_id = :source_id"
)
_ADD = text(
    "INSERT INTO remitops.documents"
    " (source_id, path, title, classification, owner_team, content_hash, chunking, redaction)"
    " VALUES (:source_id, :path, :title, :classification, :owner_team, :content_hash,"
    " :chunking, :redaction)"
    " RETURNING id"
)
_GRANT = text(
    "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
    " VALUES (:document_id, :grantee_type, :grantee)"
)
_CHANGE = text(
    "UPDATE remitops.documents SET title = :title, content_hash = :content_hash,"
    " chunking = :chunking, redaction = :redaction, version = version + 1, updated_at = now()"
    " WHERE id = :id"
)
# The same runbook, chunked again: no new version.
_RECHUNK = text(
    "UPDATE remitops.documents SET title = :title, chunking = :chunking, redaction = :redaction,"
    " updated_at = now() WHERE id = :id"
)
_CHUNKS = text(
    "SELECT id, ordinal, content_hash FROM remitops.chunks WHERE document_id = :document_id"
)
# Kept chunks may swap places; their uniqueness is then checked when the transaction commits.
_DEFER = text("SET CONSTRAINTS remitops.chunks_document_ordinal DEFERRED")
_DROP_CHUNK = text("DELETE FROM remitops.chunks WHERE id = :id")
_MOVE_CHUNK = text("UPDATE remitops.chunks SET ordinal = :ordinal WHERE id = :id")
_ADD_CHUNK = text(
    "INSERT INTO remitops.chunks"
    " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
    " VALUES (:document_id, :ordinal, :heading_path, :heading_text, :content, :content_hash)"
)
# Removes the document's access entries too (ON DELETE CASCADE).
_REMOVE = text("DELETE FROM remitops.documents WHERE source_id = :source_id AND path = :path")


async def ingest(
    source: Source,
    engine: AsyncEngine,
    http: httpx2.AsyncClient,
    preparer: Preparer,
    *,
    limits: Limits | None = None,
    lock_timeout_ms: int = LOCK_TIMEOUT_MS,
) -> Summary:
    """Fetch the source and write what changed.

    Raises FetchError or IngestError with no document written; a refused fetch is still audited.
    """
    try:
        fetched = await fetch_source(source, http, limits or Limits())
    except FetchError as error:
        if not error.temporary:
            async with engine.begin() as connection:
                await append(
                    connection,
                    "knowledge.refused",
                    None,
                    source=source.name,
                    commit=source.commit,
                    reason=str(error),
                )
        raise
    async with engine.begin() as connection:
        return await write(connection, fetched, preparer, lock_timeout_ms=lock_timeout_ms)


async def write(
    connection: AsyncConnection,
    fetched: Fetched,
    preparer: Preparer,
    *,
    lock_timeout_ms: int = LOCK_TIMEOUT_MS,
) -> Summary:
    """Write the fetched source within the caller's transaction, under the source's lock."""
    source = fetched.source
    await _lock(connection, source, lock_timeout_ms)

    registered = (await connection.execute(_REGISTERED, {"name": source.name})).first()
    if registered is None:
        raise IngestError(f"{source.name} is not in the registry: setup writes it from the file")
    source_id = registered.id
    readers = {
        (grantee_type, grantee)
        for grantee_type, grantee in await connection.execute(_READERS, {"source_id": source_id})
    }
    _check(source, registered, readers)

    rows = (await connection.execute(_STORED, {"source_id": source_id})).all()
    stored = {row.path: row.content_hash for row in rows}
    document_ids = {row.path: row.id for row in rows}
    plan = compare(fetched.files, stored)
    by_path = {file.path: file for file in fetched.files}
    rechunk = stale(
        (by_path[path] for path in plan.unchanged),
        {row.path: (row.chunking, row.redaction) for row in rows},
        preparer.keys,
    )
    chunks = _ChunkWriter(connection)
    chunking, redaction = preparer.keys

    for file in plan.added:
        prepared = chunks.prepare(preparer, file)
        document_id = (
            await connection.execute(
                _ADD,
                {
                    "source_id": source_id,
                    "path": file.path,
                    "title": prepared.title,
                    # The registry's, never the file's: the database checks the same (0007).
                    "classification": registered.classification,
                    "owner_team": registered.owner_team,
                    "content_hash": file.content_hash,
                    "chunking": chunking,
                    "redaction": redaction,
                },
            )
        ).scalar_one()
        await connection.execute(
            _GRANT,
            [
                {"document_id": document_id, "grantee_type": grantee_type, "grantee": grantee}
                for grantee_type, grantee in sorted(readers)
            ],
        )
        await chunks.write(document_id, prepared, new=True)
    for statement, files in ((_CHANGE, plan.changed), (_RECHUNK, rechunk)):
        for file in files:
            prepared = chunks.prepare(preparer, file)
            document_id = document_ids[file.path]
            values = {"id": document_id, "title": prepared.title, "chunking": chunking}
            values["redaction"] = redaction
            if statement is _CHANGE:
                values["content_hash"] = file.content_hash
            await connection.execute(statement, values)
            await chunks.write(document_id, prepared, new=False)
    for path in plan.removed:  # with its access entries and chunks (ON DELETE CASCADE)
        await connection.execute(_REMOVE, {"source_id": source_id, "path": path})

    summary = Summary(
        source.name,
        source.commit,
        added=len(plan.added),
        changed=len(plan.changed),
        removed=len(plan.removed),
        unchanged=len(plan.unchanged) - len(rechunk),
        skipped=dict(fetched.skipped),
        rechunked=len(rechunk),
        chunks=dict(chunks.counts),
        redacted=dict(sorted(chunks.redacted.items())),
    )
    await append(
        connection,
        "knowledge.ingested",
        None,  # the system, not a person
        source=summary.source_name,
        commit=summary.commit,
        added=summary.added,
        changed=summary.changed,
        removed=summary.removed,
        unchanged=summary.unchanged,
        skipped=summary.skipped,
        rechunked=summary.rechunked,
        chunks=summary.chunks,
        redacted=summary.redacted,
    )
    return summary


class _ChunkWriter:
    """Writes a document's chunks, touching only the rows that change, and counts what it did."""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection
        self.counts = {"added": 0, "kept": 0, "removed": 0}
        self.redacted: Counter[str] = Counter()
        self.deferred = False

    def prepare(self, preparer: Preparer, file: FetchedFile) -> Prepared:
        prepared = preparer.prepare(file)
        self.redacted.update(prepared.redacted)
        return prepared

    async def write(self, document_id: Any, prepared: Prepared, *, new: bool) -> None:
        old: list[StoredChunk] = []
        if not new:
            result = await self.connection.execute(_CHUNKS, {"document_id": document_id})
            old = [StoredChunk(row.id, row.ordinal, row.content_hash) for row in result]
        change = reconcile(old, prepared.chunks)

        # No statement without rows: an empty one would still fire statement-level triggers.
        if change.removed:
            await self.connection.execute(_DROP_CHUNK, [{"id": i} for i in change.removed])
        if change.moved:
            if not self.deferred:
                await self.connection.execute(_DEFER)
                self.deferred = True
            await self.connection.execute(
                _MOVE_CHUNK, [{"id": i, "ordinal": ordinal} for i, ordinal in change.moved]
            )
        if change.added:
            await self.connection.execute(
                _ADD_CHUNK,
                [
                    {
                        "document_id": document_id,
                        "ordinal": chunk.ordinal,
                        "heading_path": list(chunk.heading_path),
                        "heading_text": chunk.heading_text,
                        "content": chunk.content,
                        "content_hash": chunk.content_hash,
                    }
                    for chunk in change.added
                ],
            )
        self.counts["added"] += len(change.added)
        self.counts["kept"] += change.kept
        self.counts["removed"] += len(change.removed)


async def _lock(connection: AsyncConnection, source: Source, timeout_ms: int) -> None:
    # Held until the transaction ends. The timeout lasts only until then too.
    await connection.execute(_LOCK_TIMEOUT, {"timeout": f"{timeout_ms}ms"})
    try:
        await connection.execute(_LOCK, {"key": lock_key(source)})
    except DBAPIError as error:
        if isinstance(error.orig, LockNotAvailable):
            raise IngestError(
                f"{source.name} is being ingested by another run", temporary=True
            ) from None
        raise


def _check(source: Source, registered: Any, readers: set[tuple[str, str]]) -> None:
    expected = (
        source.kind,
        source.url,
        source.licence,
        source.commit,
        source.owner_team,
        source.classification,
        source.acl,
    )
    found = (
        registered.kind,
        registered.url,
        registered.licence,
        registered.revision,
        registered.owner_team,
        registered.classification,
        frozenset(readers),
    )
    if found != expected:
        raise IngestError(
            f"{source.name} differs from the registry: the sources file in this image and the"
            " database disagree, so the deployment is incomplete"
        )
