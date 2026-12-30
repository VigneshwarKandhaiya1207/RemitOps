"""Embedding one source's chunks with the active model (S2-7b, ADR-0008).

    summary = await embed_source(name, engine, provider, provider_kind="openai", max_texts=5000)

The engine connects as remitops_ingest. A chunk's text is never rewritten (a change is a removal
and an addition) and a kept chunk keeps its ID (ADR-0005), so a vector stored for a chunk ID
never goes stale. The job therefore needs no lock, and running it twice is harmless:

1. In a read-only transaction: the registry's active model must be the provider's (provider,
   model, revision, dimensions), or the run is refused before any text is sent. Then the source's
   chunks without a vector in the model's table are read, with their heading path and hash.
2. The run is refused if more chunks wait than embeddings.max_texts_per_run, before any text is
   sent: a mistake or a huge source cannot run up a bill.
3. Each chunk's text is rebuilt as ingestion hashed it (heading path, blank line, content), and
   must match the stored hash, or the run is refused: only the text that was stored is embedded.
4. The texts are embedded in batches with no transaction open: a model call never holds a
   connection, a lock or a snapshot.
5. Each batch's vectors are inserted in a transaction of their own, for the chunks that still
   exist (one removed meanwhile is skipped) and have no vector yet (another run may have added
   it). A text the model refused as too long gets no vector, is counted, and is asked again next
   run; it is never embedded in part.
6. The audit entry, knowledge.embedded, holds counts only.

A failure keeps the batches already stored; the next run sends only the rest. A database error
is raised as EmbedError, temporary or not by its SQLSTATE (core/db_errors.py); a provider's
EmbeddingError is raised as it is, temporary or not by its status.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.audit.log import append
from remitops.core.db_errors import sqlstate, temporary
from remitops.knowledge.embeddings import EmbeddingProvider, Vector

BATCH_SIZE = 256  # texts per model call; the provider batches further within its own limits
# A registered table name goes into SQL as an identifier, so only this shape is taken, whatever
# the registry holds (the migration that writes it checks the same).
_TABLE = re.compile(r"embeddings_[a-z0-9_]+")


class EmbedError(Exception):
    """The source cannot be embedded as it stands. Nothing of the refused batch is stored."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class ActiveModel:
    provider: str
    model: str
    revision: str | None
    dimensions: int
    table: str


@dataclass(frozen=True)
class EmbedSummary:
    source_name: str
    model: str
    embedded: int  # vectors stored by this run
    too_long: int  # chunks the model refused as over its limit: no vector
    already: int  # chunks that had a vector before this run


class _Described(Protocol):
    """What check_active reads of a provider."""

    model: str
    revision: str | None
    dimensions: int


def text_to_embed(heading_text: str, content: str, content_hash: str) -> str:
    """The chunk's text as ingestion hashed it, or EmbedError if it does not match the hash."""
    embedded = f"{heading_text}\n\n{content}"
    if hashlib.sha256(embedded.encode()).hexdigest() != content_hash:
        raise EmbedError("a chunk's text does not match its hash: nothing is embedded")
    return embedded


def check_active(
    active: ActiveModel | None, provider_kind: str, provider: _Described
) -> ActiveModel:
    """The active model, or EmbedError if the provider is not it."""
    if active is None:
        raise EmbedError("no embedding model is active in the registry")
    if not _TABLE.fullmatch(active.table):
        raise EmbedError(f"the registered table name {active.table!r} is not an embeddings table")
    if active.provider != provider_kind:
        raise EmbedError(
            f"the active model is {active.provider}'s {active.model}, not provider {provider_kind}"
        )
    if active.model != provider.model:
        raise EmbedError(f"the active model is {active.model}, not {provider.model}")
    if active.dimensions != provider.dimensions:
        raise EmbedError(
            f"the active model has {active.dimensions} dimensions, not {provider.dimensions}"
        )
    if active.revision != provider.revision:
        raise EmbedError(
            f"the active model's revision is {active.revision}, not {provider.revision}"
        )
    return active


def check_budget(pending: int, limit: int) -> None:
    if pending > limit:
        raise EmbedError(
            f"{pending} chunks to embed, over embeddings.max_texts_per_run ({limit}):"
            " nothing is sent"
        )


_READ_ONLY = text("SET TRANSACTION READ ONLY")
_ACTIVE = text(
    "SELECT provider, model, revision, dimensions, table_name"
    " FROM remitops.embedding_models WHERE is_active"
)
# The table name is checked against _TABLE before either is formatted.
_PENDING = (
    "SELECT c.id::text, c.heading_text, c.content, c.content_hash FROM remitops.chunks c"
    " JOIN remitops.documents d ON d.id = c.document_id"
    " JOIN remitops.sources s ON s.id = d.source_id"
    " WHERE s.name = :name AND NOT EXISTS"
    " (SELECT 1 FROM remitops.{table} e WHERE e.chunk_id = c.id)"
    " ORDER BY d.path, c.ordinal"
)
_ALREADY = (
    "SELECT count(*) FROM remitops.{table} e"
    " JOIN remitops.documents d ON d.id = e.document_id"
    " JOIN remitops.sources s ON s.id = d.source_id WHERE s.name = :name"
)
# Only chunks that still exist, with their own document; one embedded meanwhile is left as it is.
_INSERT = (
    "INSERT INTO remitops.{table} (document_id, chunk_id, embedding)"
    " SELECT c.document_id, c.id, CAST(v.embedding AS extensions.vector)"
    " FROM unnest(CAST(:ids AS uuid[]), CAST(:vectors AS text[])) AS v (chunk_id, embedding)"
    " JOIN remitops.chunks c ON c.id = v.chunk_id"
    " ON CONFLICT (chunk_id) DO NOTHING RETURNING chunk_id"
)


async def embed_source(
    source_name: str,
    engine: AsyncEngine,
    provider: EmbeddingProvider,
    *,
    provider_kind: str,
    max_texts: int,
    batch_size: int = BATCH_SIZE,
) -> EmbedSummary:
    """Embed the source's chunks that have no vector for the active model."""
    try:
        async with engine.begin() as connection:
            await connection.execute(_READ_ONLY)
            row = (await connection.execute(_ACTIVE)).first()
            active = check_active(
                ActiveModel(*row) if row is not None else None, provider_kind, provider
            )
            values = {"name": source_name}
            pending = (
                await connection.execute(text(_PENDING.format(table=active.table)), values)
            ).all()
            already = (
                await connection.execute(text(_ALREADY.format(table=active.table)), values)
            ).scalar_one()
    except DBAPIError as error:
        raise _database_error(source_name, error) from error

    check_budget(len(pending), max_texts)
    texts = [(chunk_id, text_to_embed(*rest)) for chunk_id, *rest in pending]
    insert = text(_INSERT.format(table=active.table))
    embedded = too_long = 0
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        # No transaction is open here: the model call holds no connection.
        vectors = await provider.embed([embedded_text for _, embedded_text in batch], "document")
        if len(vectors) != len(batch):  # a provider checks this too
            raise EmbedError(f"{len(vectors)} vectors for {len(batch)} texts")
        kept = [
            (chunk_id, vector)
            for (chunk_id, _), vector in zip(batch, vectors, strict=True)
            if vector is not None
        ]
        too_long += len(batch) - len(kept)
        if not kept:
            continue
        try:
            async with engine.begin() as connection:
                stored = await connection.execute(
                    insert,
                    {
                        "ids": [chunk_id for chunk_id, _ in kept],
                        "vectors": [_literal(vector) for _, vector in kept],
                    },
                )
                embedded += len(stored.all())
        except DBAPIError as error:
            raise _database_error(source_name, error) from error

    summary = EmbedSummary(source_name, active.model, embedded, too_long, int(already))
    try:
        async with engine.begin() as connection:
            await append(
                connection,
                "knowledge.embedded",
                None,
                source=summary.source_name,
                model=summary.model,
                embedded=summary.embedded,
                too_long=summary.too_long,
                already=summary.already,
            )
    except DBAPIError as error:
        raise _database_error(source_name, error) from error
    return summary


def _literal(vector: Vector) -> str:
    """pgvector's text form: [x,y,...], every number as Python writes it back exactly."""
    return "[" + ",".join(repr(value) for value in vector) + "]"


def _database_error(source_name: str, error: DBAPIError) -> EmbedError:
    # The type and the code only: the database's message may quote a row.
    found = type(error.orig).__name__ if error.orig is not None else type(error).__name__
    return EmbedError(
        f"{source_name}: the database failed ({found}, SQLSTATE {sqlstate(error) or 'none'})",
        temporary=temporary(error),
    )
