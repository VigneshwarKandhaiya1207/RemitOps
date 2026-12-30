"""Ingesting one source: fetch it at its pinned commit, then write what changed, as one change.

    summary = await ingest(source, engine, http, preparer)

The engine connects as remitops_ingest, the only role that writes runbooks. The database checks
every row it writes against the registry that setup wrote (migration 0007), so this module
cannot grant a runbook to an extra reader even by mistake; it copies owner team, classification
and readers from the registry so that the code and the check agree.

1. Read the blob hashes of the source's documents made with the current keys, in a short
   read-only transaction. Then fetch, outside any transaction: the network may take minutes, and
   no lock is held meanwhile. A file whose blob hash is the stored one is not downloaded
   (ADR-0005, decision 3). A pinned commit makes the fetch repeatable, so a second delivery
   fetches the same files.
2. One transaction, under one lock per source: every change is saved, or none is, and two runs
   of the same source never write at once. Waiting for the lock is bounded; a run that waits too
   long is tried again later.
3. Inside it, the source must still be the registry's: same commit, address, licence, owner
   team, classification and readers. If not, the image's sources file and the database disagree,
   a broken deployment: the run is refused, not guessed. Each file not downloaded must still be
   stored with the same blob hash and keys; if another run changed it meanwhile, this run has
   not read the file, so it stores nothing and is tried again.
4. Each file is compared with the stored document of the same path: new ones are added with the
   registry's readers, changed ones get a new version, documents whose file is gone are removed
   with their access entries and chunks, and the rest is not touched. A file not downloaded is
   unchanged. Each document records its file's blob hash; a downloaded file found unchanged
   whose hash is missing or different (stored before migration 0012) gets it, with no new
   version.
5. A new or changed file, or one whose chunks were made with other keys (another chunker,
   other limits, another redaction version), is redacted and split again into sections, chunks
   and code units (preparation.py). Each kind is matched to the stored rows by hash: a match
   keeps its row and is moved only if its place changed, so a run that changes nothing writes no
   row (ADR-0005). A new key alone does not give the document a new version: its runbook did
   not change.
6. The links from each chunk to the sections it covers and the code it holds are compared with
   the stored ones, and only the difference is written (ADR-0007). The order keeps every link
   whole: new sections and code units first, then chunks, then links, and only then are the old
   sections and code units removed, once nothing names them.
7. The audit entry, knowledge.ingested, holds counts only, and is saved with the documents.

A source the fetcher refuses for good (a wrong licence, a hash that does not match) is recorded
as knowledge.refused in a transaction of its own, then the error is raised again. An error that
may pass (a timeout, a rate limit) records nothing: the task tries again, and one entry per
attempt would only be noise.

A database error is raised as IngestError, temporary or not by its SQLSTATE (core/db_errors.py):
an outage is tried again later, anything else fails at once. The message names the error's type
and SQLSTATE only, never the database's words, which may quote data. Nothing is half written:
the transaction is rolled back whole, and the run is safe to repeat. A refusal that cannot be
recorded because the database is down is tried again, so that it is recorded, not lost.
"""

import uuid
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
from remitops.core.db_errors import sqlstate, temporary
from remitops.knowledge.github import Fetched, FetchedFile, FetchError, Limits, fetch_source
from remitops.knowledge.preparation import (
    Links,
    Prepared,
    Preparer,
    Stored,
    reconcile,
    stale,
    wanted_links,
)
from remitops.knowledge.sources import Source, load_sources

LOCK_TIMEOUT_MS = 60_000


class IngestError(Exception):
    """A run cannot write the source. temporary says whether trying again later may help."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


_NONE = {"added": 0, "kept": 0, "removed": 0}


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
    downloaded: int = 0  # Markdown files read from GitHub; the others were stored unchanged
    skipped: dict[str, int] = field(default_factory=dict)  # files the fetcher skipped, by reason
    rechunked: int = 0  # unchanged files chunked again, for another chunking or redaction key
    # Rows of the documents written; a removed document's go with it, uncounted.
    sections: dict[str, int] = field(default_factory=lambda: dict(_NONE))
    chunks: dict[str, int] = field(default_factory=lambda: dict(_NONE))
    code_units: dict[str, int] = field(default_factory=lambda: dict(_NONE))
    redacted: dict[str, int] = field(default_factory=dict)  # by kind, in the files processed


def compare(
    files: Iterable[FetchedFile], stored: Mapping[str, str], not_downloaded: Iterable[str] = ()
) -> Plan:
    """Compare fetched files with stored documents, given as path -> content hash.

    A file not downloaded, because its blob hash is the stored one, is unchanged: its document is
    never removed for it.
    """
    fetched = {file.path: file for file in files}
    held = set(not_downloaded) & stored.keys()
    kept = sorted(fetched.keys() & stored.keys())
    return Plan(
        added=tuple(fetched[path] for path in sorted(fetched.keys() - stored.keys())),
        changed=tuple(fetched[p] for p in kept if fetched[p].content_hash != stored[p]),
        removed=tuple(sorted(stored.keys() - fetched.keys() - held)),
        unchanged=tuple(
            sorted([p for p in kept if fetched[p].content_hash == stored[p]] + list(held))
        ),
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
    "SELECT id, path, content_hash, chunking, redaction, git_blob_sha"
    " FROM remitops.documents WHERE source_id = :source_id"
)
# Before the fetch: the files that need not be downloaded, if nothing changes meanwhile.
_READ_ONLY = text("SET TRANSACTION READ ONLY")
_KNOWN = text(
    "SELECT d.path, d.git_blob_sha FROM remitops.documents d"
    " JOIN remitops.sources s ON s.id = d.source_id"
    " WHERE s.name = :name AND d.chunking = :chunking AND d.redaction = :redaction"
    " AND d.git_blob_sha IS NOT NULL"
)
_SET_BLOB = text("UPDATE remitops.documents SET git_blob_sha = :git_blob_sha WHERE id = :id")
_ADD = text(
    "INSERT INTO remitops.documents (source_id, path, title, classification, owner_team,"
    " content_hash, git_blob_sha, chunking, redaction)"
    " VALUES (:source_id, :path, :title, :classification, :owner_team, :content_hash,"
    " :git_blob_sha, :chunking, :redaction)"
    " RETURNING id"
)
_GRANT = text(
    "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
    " VALUES (:document_id, :grantee_type, :grantee)"
)
_CHANGE = text(
    "UPDATE remitops.documents SET title = :title, content_hash = :content_hash,"
    " git_blob_sha = :git_blob_sha, chunking = :chunking, redaction = :redaction,"
    " version = version + 1, updated_at = now() WHERE id = :id"
)
# The same runbook, chunked again: no new version.
_RECHUNK = text(
    "UPDATE remitops.documents SET title = :title, git_blob_sha = :git_blob_sha,"
    " chunking = :chunking, redaction = :redaction, updated_at = now() WHERE id = :id"
)
_SECTIONS = text(
    "SELECT id, ordinal, content_hash FROM remitops.sections WHERE document_id = :document_id"
)
_CHUNKS = text(
    "SELECT id, ordinal, content_hash FROM remitops.chunks WHERE document_id = :document_id"
)
_CODE_UNITS = text(
    "SELECT id, ordinal, content_hash, section_id FROM remitops.code_units"
    " WHERE document_id = :document_id"
)
_SECTION_LINKS = text(
    "SELECT chunk_id, section_id FROM remitops.chunk_sections WHERE document_id = :document_id"
)
_CODE_LINKS = text(
    "SELECT chunk_id, code_unit_id, part, parts FROM remitops.chunk_code_units"
    " WHERE document_id = :document_id"
)
# Kept rows may swap places, and a new row may take the place of one removed at the end; their
# uniqueness is then checked when the transaction commits.
_DEFER = {
    table: text(f"SET CONSTRAINTS remitops.{table}_document_ordinal DEFERRED")
    for table in ("sections", "chunks", "code_units")
}
_MOVE = {
    table: text(f"UPDATE remitops.{table} SET ordinal = :ordinal WHERE id = :id")  # noqa: S608
    for table in ("sections", "chunks")
}
_DROP = {
    table: text(f"DELETE FROM remitops.{table} WHERE id = :id")  # noqa: S608
    for table in ("sections", "chunks", "code_units")
}
_ADD_SECTION = text(
    "INSERT INTO remitops.sections"
    " (id, document_id, ordinal, heading_path, heading_text, content, content_hash)"
    " VALUES (:id, :document_id, :ordinal, :heading_path, :heading_text, :content,"
    " :content_hash)"
)
_ADD_CHUNK = text(
    "INSERT INTO remitops.chunks"
    " (id, document_id, ordinal, heading_path, heading_text, content, content_hash)"
    " VALUES (:id, :document_id, :ordinal, :heading_path, :heading_text, :content,"
    " :content_hash)"
)
_ADD_CODE_UNIT = text(
    "INSERT INTO remitops.code_units"
    " (id, document_id, section_id, ordinal, steps, lead_in, code, output, content_hash)"
    " VALUES (:id, :document_id, :section_id, :ordinal, :steps, :lead_in, :code, :output,"
    " :content_hash)"
)
_PLACE_CODE_UNIT = text(
    "UPDATE remitops.code_units SET ordinal = :ordinal, section_id = :section_id WHERE id = :id"
)
_LINK_SECTION = text(
    "INSERT INTO remitops.chunk_sections (document_id, chunk_id, section_id)"
    " VALUES (:document_id, :chunk_id, :section_id)"
)
_UNLINK_SECTION = text(
    "DELETE FROM remitops.chunk_sections WHERE chunk_id = :chunk_id AND section_id = :section_id"
)
_LINK_CODE = text(
    "INSERT INTO remitops.chunk_code_units (document_id, chunk_id, code_unit_id, part, parts)"
    " VALUES (:document_id, :chunk_id, :code_unit_id, :part, :parts)"
)
_UNLINK_CODE = text(
    "DELETE FROM remitops.chunk_code_units"
    " WHERE chunk_id = :chunk_id AND code_unit_id = :code_unit_id"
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
        async with engine.begin() as connection:
            await connection.execute(_READ_ONLY)
            chunking, redaction = preparer.keys
            values = {"name": source.name, "chunking": chunking, "redaction": redaction}
            known = {row.path: row.git_blob_sha for row in await connection.execute(_KNOWN, values)}
    except DBAPIError as error:
        raise _database_error(source, error) from error
    try:
        fetched = await fetch_source(source, http, limits or Limits(), known=known)
    except FetchError as error:
        if not error.temporary:
            try:
                async with engine.begin() as connection:
                    await append(
                        connection,
                        "knowledge.refused",
                        None,
                        source=source.name,
                        commit=source.commit,
                        reason=str(error),
                    )
            except DBAPIError as failed:
                # Said in the error itself: an exception's context is lost when the database's
                # error is raised in one of SQLAlchemy's greenlets, so the chain cannot say it.
                unrecorded = "while recording that the fetcher refused the source"
                raise _database_error(source, failed, unrecorded) from failed
        raise
    try:
        async with engine.begin() as connection:
            return await write(connection, fetched, preparer, lock_timeout_ms=lock_timeout_ms)
    except DBAPIError as error:
        raise _database_error(source, error) from error


def _database_error(source: Source, error: DBAPIError, doing: str = "") -> IngestError:
    # The type and the code only: the database's message may quote a row or a name.
    found = type(error.orig).__name__ if error.orig is not None else type(error).__name__
    code = sqlstate(error) or "none"
    message = f"{source.name}: the database failed ({found}, SQLSTATE {code})"
    return IngestError(f"{message} {doing}" if doing else message, temporary=temporary(error))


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
    held = {row.path: (row.git_blob_sha, row.chunking, row.redaction) for row in rows}
    for path, blob_sha in fetched.not_downloaded.items():
        if held.get(path) != (blob_sha, *preparer.keys):
            raise IngestError(
                f"{source.name}: {path} changed while it was being fetched", temporary=True
            )
    plan = compare(fetched.files, stored, fetched.not_downloaded)
    by_path = {file.path: file for file in fetched.files}
    downloaded_unchanged = [by_path[path] for path in plan.unchanged if path in by_path]
    rechunk = stale(
        downloaded_unchanged,
        {row.path: (row.chunking, row.redaction) for row in rows},
        preparer.keys,
    )
    rows_of = _DocumentWriter(connection)
    chunking, redaction = preparer.keys

    for file in plan.added:
        prepared = rows_of.prepare(preparer, file)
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
                    "git_blob_sha": file.blob_sha,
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
        await rows_of.write(document_id, prepared, new=True)
    for statement, files in ((_CHANGE, plan.changed), (_RECHUNK, rechunk)):
        for file in files:
            prepared = rows_of.prepare(preparer, file)
            document_id = document_ids[file.path]
            values = {"id": document_id, "title": prepared.title, "chunking": chunking}
            values["redaction"] = redaction
            values["git_blob_sha"] = file.blob_sha
            if statement is _CHANGE:
                values["content_hash"] = file.content_hash
            await connection.execute(statement, values)
            await rows_of.write(document_id, prepared, new=False)
    # Downloaded, unchanged and not chunked again, but stored without this blob hash: as every
    # document before migration 0012. Only the hash is written; no new version.
    rechunked = {file.path for file in rechunk}
    missing = [
        {"id": document_ids[file.path], "git_blob_sha": file.blob_sha}
        for file in downloaded_unchanged
        if file.path not in rechunked and held[file.path][0] != file.blob_sha
    ]
    if missing:  # no statement without rows
        await connection.execute(_SET_BLOB, missing)
    for path in plan.removed:  # with its access entries and all its rows (ON DELETE CASCADE)
        await connection.execute(_REMOVE, {"source_id": source_id, "path": path})

    summary = Summary(
        source.name,
        source.commit,
        added=len(plan.added),
        changed=len(plan.changed),
        removed=len(plan.removed),
        unchanged=len(plan.unchanged) - len(rechunk),
        downloaded=fetched.downloaded,
        skipped=dict(fetched.skipped),
        rechunked=len(rechunk),
        sections=dict(rows_of.counts["sections"]),
        chunks=dict(rows_of.counts["chunks"]),
        code_units=dict(rows_of.counts["code_units"]),
        redacted=dict(sorted(rows_of.redacted.items())),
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
        downloaded=summary.downloaded,
        skipped=summary.skipped,
        rechunked=summary.rechunked,
        sections=summary.sections,
        chunks=summary.chunks,
        code_units=summary.code_units,
        redacted=summary.redacted,
    )
    return summary


@dataclass(frozen=True)
class _StoredRows:
    """What a document holds before the run: nothing, for a new one."""

    sections: list[Stored] = field(default_factory=list)
    chunks: list[Stored] = field(default_factory=list)
    code_units: list[Stored] = field(default_factory=list)
    unit_places: dict[uuid.UUID, tuple[int, uuid.UUID]] = field(default_factory=dict)
    links: Links = field(default_factory=lambda: Links(frozenset(), frozenset()))


def _ids(kept: Iterable[tuple[uuid.UUID, int]], added: Iterable[int]) -> dict[int, uuid.UUID]:
    """Each row's ID by its new place: a kept row's stored one, a new row's chosen now."""
    ids = {ordinal: row_id for row_id, ordinal in kept}
    ids.update((ordinal, uuid.uuid4()) for ordinal in added)
    return ids


class _DocumentWriter:
    """Writes a document's sections, chunks, code units and links, touching only the rows that
    change, and counts what it did."""

    def __init__(self, connection: AsyncConnection) -> None:
        self.connection = connection
        self.counts = {kind: dict(_NONE) for kind in ("sections", "chunks", "code_units")}
        self.redacted: Counter[str] = Counter()
        self.deferred: set[str] = set()

    def prepare(self, preparer: Preparer, file: FetchedFile) -> Prepared:
        prepared = preparer.prepare(file)
        self.redacted.update(prepared.redacted)
        return prepared

    async def write(self, document_id: Any, prepared: Prepared, *, new: bool) -> None:
        stored = await self._stored(document_id, new=new)
        sections = reconcile(stored.sections, prepared.sections)
        chunks = reconcile(stored.chunks, prepared.chunks)
        units = reconcile(stored.code_units, prepared.code_units)
        # Each new row's ID is chosen here, so links can name it before it is read back.
        section_ids = _ids(sections.kept, (s.ordinal for s in sections.added))
        chunk_ids = _ids(chunks.kept, (c.ordinal for c in chunks.added))
        unit_ids = _ids(units.kept, (u.ordinal for u in units.added))
        document = {"document_id": document_id}

        # 1. Sections: kept ones to their new place, then the new ones.
        await self._move("sections", sections.moved)
        if sections.added:
            await self._defer("sections")
        await self._run(
            _ADD_SECTION,
            [
                {
                    **document,
                    "id": section_ids[s.ordinal],
                    "ordinal": s.ordinal,
                    "heading_path": list(s.heading_path),
                    "heading_text": s.heading_text,
                    "content": s.content,
                    "content_hash": s.content_hash,
                }
                for s in sections.added
            ],
        )

        # 2. Code units: a kept one may change place or section (its section was replaced).
        by_ordinal = {u.ordinal: u for u in prepared.code_units}
        placed = [
            {"id": i, "ordinal": o, "section_id": section_ids[by_ordinal[o].section]}
            for i, o in units.kept
            if (o, section_ids[by_ordinal[o].section]) != stored.unit_places[i]
        ]
        if placed or units.added:
            await self._defer("code_units")
        await self._run(_PLACE_CODE_UNIT, placed)
        await self._run(
            _ADD_CODE_UNIT,
            [
                {
                    **document,
                    "id": unit_ids[u.ordinal],
                    "section_id": section_ids[u.section],
                    "ordinal": u.ordinal,
                    "steps": list(u.steps),
                    "lead_in": u.lead_in,
                    "code": u.code,
                    "output": u.output,
                    "content_hash": u.content_hash,
                }
                for u in units.added
            ],
        )

        # 3. Chunks: removed ones first (their links go with them), moved, then new.
        await self._run(_DROP["chunks"], [{"id": i} for i in chunks.removed])
        await self._move("chunks", chunks.moved)
        await self._run(
            _ADD_CHUNK,
            [
                {
                    **document,
                    "id": chunk_ids[c.ordinal],
                    "ordinal": c.ordinal,
                    "heading_path": list(c.heading_path),
                    "heading_text": c.heading_text,
                    "content": c.content,
                    "content_hash": c.content_hash,
                }
                for c in chunks.added
            ],
        )

        # 4. Links: only the difference. A removed chunk's links are already gone.
        wanted = wanted_links(
            prepared.links, chunks=chunk_ids, sections=section_ids, code_units=unit_ids
        )
        gone = set(chunks.removed)
        await self._run(
            _UNLINK_SECTION,
            [
                {"chunk_id": c, "section_id": s}
                for c, s in sorted(stored.links.sections - wanted.sections)
                if c not in gone
            ],
        )
        await self._run(
            _UNLINK_CODE,
            [
                {"chunk_id": c, "code_unit_id": u}
                for c, u, _, _ in sorted(stored.links.code - wanted.code)
                if c not in gone
            ],
        )
        await self._run(
            _LINK_SECTION,
            [
                {**document, "chunk_id": c, "section_id": s}
                for c, s in sorted(wanted.sections - stored.links.sections)
            ],
        )
        await self._run(
            _LINK_CODE,
            [
                {**document, "chunk_id": c, "code_unit_id": u, "part": part, "parts": parts}
                for c, u, part, parts in sorted(wanted.code - stored.links.code)
            ],
        )

        # 5. Only now, with nothing naming them, the old code units, then the old sections.
        await self._run(_DROP["code_units"], [{"id": i} for i in units.removed])
        await self._run(_DROP["sections"], [{"id": i} for i in sections.removed])

        for kind, change in (("sections", sections), ("chunks", chunks), ("code_units", units)):
            self.counts[kind]["added"] += len(change.added)
            self.counts[kind]["kept"] += len(change.kept)
            self.counts[kind]["removed"] += len(change.removed)

    async def _stored(self, document_id: Any, *, new: bool) -> _StoredRows:
        if new:
            return _StoredRows()
        values = {"document_id": document_id}

        async def rows(statement: Any) -> list[Any]:
            return list(await self.connection.execute(statement, values))

        units = await rows(_CODE_UNITS)
        return _StoredRows(
            sections=[Stored(r.id, r.ordinal, r.content_hash) for r in await rows(_SECTIONS)],
            chunks=[Stored(r.id, r.ordinal, r.content_hash) for r in await rows(_CHUNKS)],
            code_units=[Stored(r.id, r.ordinal, r.content_hash) for r in units],
            unit_places={r.id: (r.ordinal, r.section_id) for r in units},
            links=Links(
                frozenset((r.chunk_id, r.section_id) for r in await rows(_SECTION_LINKS)),
                frozenset(
                    (r.chunk_id, r.code_unit_id, r.part, r.parts) for r in await rows(_CODE_LINKS)
                ),
            ),
        )

    async def _run(self, statement: Any, rows: list[dict[str, Any]]) -> None:
        # No statement without rows: an empty one would still fire statement-level triggers.
        if rows:
            await self.connection.execute(statement, rows)

    async def _move(self, table: str, moved: Iterable[tuple[uuid.UUID, int]]) -> None:
        rows = [{"id": i, "ordinal": ordinal} for i, ordinal in moved]
        if rows:
            await self._defer(table)
        await self._run(_MOVE[table], rows)

    async def _defer(self, table: str) -> None:
        if table not in self.deferred:  # once per transaction is enough
            await self.connection.execute(_DEFER[table])
            self.deferred.add(table)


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
