"""Embedding one source's chunks with a registered model (S2-7b, S2-7c, ADR-0008).

    summary = await embed_source(name, engine, provider, provider_kind="openai", max_texts=5000)

The engine connects as remitops_ingest. A chunk's text is never rewritten (a change is a removal
and an addition) and a kept chunk keeps its ID (ADR-0005), so a vector stored for a chunk ID
never goes stale. The job therefore needs no lock, and running it twice is harmless:

1. In a read-only transaction: the registry must list the provider's model (provider, model,
   revision, dimensions), or the run is refused before any text is sent. It may be the active
   model, or one being filled before a switch (S2-7c): each model has its own table, and search
   reads only the active one's. Then the source's chunks without a vector in the model's table
   are read, with their heading path and hash.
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
6. The audit entry, knowledge.embedded, holds the model, whether it is active, and counts only.

A failure keeps the batches already stored; the next run sends only the rest. A database error
is raised as EmbedError, temporary or not by its SQLSTATE (core/db_errors.py); a provider's
EmbeddingError is raised as it is, temporary or not by its status.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.audit.log import append
from remitops.core.db_errors import sqlstate, temporary
from remitops.knowledge.chunking import NO_PREFIX
from remitops.knowledge.embeddings import EmbeddingProvider, Vector
from remitops.knowledge.vector_tables import checked

BATCH_SIZE = 256  # texts per model call; the provider batches further within its own limits


class EmbedError(Exception):
    """The source cannot be embedded as it stands. Nothing of the refused batch is stored."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class RegisteredModel:
    provider: str
    model: str
    revision: str | None
    dimensions: int
    table: str
    active: bool


@dataclass(frozen=True)
class EmbedSummary:
    source_name: str
    model: str
    embedded: int  # vectors stored by this run
    too_long: int  # chunks the model refused as over its limit: no vector
    already: int  # chunks that had a vector before this run
    dimensions: int
    active: bool  # False: filled before a switch, not yet read by search


class _Described(Protocol):
    """What pick_model reads of a provider."""

    model: str
    revision: str | None
    dimensions: int


def prefixed(chunking: str) -> bool:
    """Whether a document's chunks were hashed with their heading path: its key says if not."""
    return NO_PREFIX not in chunking.split(";")


def text_to_embed(
    heading_text: str, content: str, content_hash: str, *, prefixed: bool = True
) -> str:
    """The chunk's text as ingestion hashed it, or EmbedError if it does not match the hash."""
    embedded = f"{heading_text}\n\n{content}" if prefixed else content
    if hashlib.sha256(embedded.encode()).hexdigest() != content_hash:
        raise EmbedError("a chunk's text does not match its hash: nothing is embedded")
    return embedded


def pick_model(
    registered: Sequence[RegisteredModel], provider_kind: str, provider: _Described
) -> RegisteredModel:
    """The registered model the provider serves, or EmbedError if the registry lists none."""
    wanted = (provider_kind, provider.model, provider.revision, provider.dimensions)
    for model in registered:
        if (model.provider, model.model, model.revision, model.dimensions) == wanted:
            try:
                checked(model.table)  # it goes into SQL as an identifier
            except ValueError as error:
                raise EmbedError(f"the registered table: {error}") from None
            return model
    revision = f" at revision {provider.revision}" if provider.revision else ""
    raise EmbedError(
        f"{provider_kind}'s {provider.model}{revision} at {provider.dimensions} dimensions"
        " is not registered: a migration registers each model with its table"
    )


def check_budget(pending: int, limit: int) -> None:
    if pending > limit:
        raise EmbedError(
            f"{pending} chunks to embed, over embeddings.max_texts_per_run ({limit}):"
            " nothing is sent"
        )


_READ_ONLY = text("SET TRANSACTION READ ONLY")
_REGISTERED = text(
    "SELECT provider, model, revision, dimensions, table_name, is_active"
    " FROM remitops.embedding_models"
)
# The table name is checked by pick_model before either is formatted.
_PENDING = (
    "SELECT c.id::text, c.heading_text, c.content, c.content_hash, d.chunking"
    " FROM remitops.chunks c"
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
    """Embed the source's chunks that have no vector for the provider's registered model."""
    try:
        async with engine.begin() as connection:
            await connection.execute(_READ_ONLY)
            rows = (await connection.execute(_REGISTERED)).all()
            model = pick_model([RegisteredModel(*row) for row in rows], provider_kind, provider)
            values = {"name": source_name}
            pending = (
                await connection.execute(text(_PENDING.format(table=model.table)), values)
            ).all()
            already = (
                await connection.execute(text(_ALREADY.format(table=model.table)), values)
            ).scalar_one()
    except DBAPIError as error:
        raise _database_error(source_name, error) from error

    check_budget(len(pending), max_texts)
    texts = [
        (chunk_id, text_to_embed(heading, content, digest, prefixed=prefixed(chunking)))
        for chunk_id, heading, content, digest, chunking in pending
    ]
    insert = text(_INSERT.format(table=model.table))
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

    summary = EmbedSummary(
        source_name,
        model.model,
        embedded,
        too_long,
        int(already),
        dimensions=model.dimensions,
        active=model.active,
    )
    try:
        async with engine.begin() as connection:
            await append(
                connection,
                "knowledge.embedded",
                None,
                source=summary.source_name,
                model=summary.model,
                dimensions=summary.dimensions,
                active=summary.active,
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
