"""Embedding a source's chunks against a real Postgres, as remitops_ingest (S2-7b, ADR-0008).

A chunk's text is never rewritten (a change is a removal and an addition), and a kept chunk keeps
its ID (ADR-0005), so a vector stored for a chunk ID never goes stale. The job therefore needs no
lock: it reads the chunks that have no vector for the active model, embeds them with no
transaction open, and inserts the vectors of the chunks that still exist. A second run sends no
text, and a chunk removed meanwhile is simply skipped.

The provider here computes its vectors from each text's hash, and checks at every call that the
ingest role holds no transaction open: no model call is ever made inside one.
"""

import hashlib
from collections.abc import Sequence
from typing import Any

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.knowledge.embed import EmbedError, EmbedSummary, embed_source
from remitops.knowledge.embeddings import EmbeddingError, Purpose, Vector
from tests.integration.test_ingest_write import (
    CHECKOUT,
    EACH_SECTION,
    PATH,
    SOURCE,
    Conn,
    audit,
    checkout,
    engine,
    registered,
    run,
)
from tests.unit.knowledge.fake_embedders import vector

pytestmark = pytest.mark.integration

__all__ = ["engine", "registered"]  # fixtures, used by name

TABLE = "remitops.embeddings_text_embedding_3_small"
# Registered by migration 0014, inactive: filled before a switch (S2-7c).
LARGE_TABLE = "remitops.embeddings_text_embedding_3_large_1536"
LARGE = {"model": "text-embedding-3-large", "dimensions": 1536}
TOO_LONG = "TOO-LONG"  # a chunk holding this is refused by the provider as over its limit


class Provider:
    """text-embedding-3-small as the registry names it, computing its vectors locally."""

    def __init__(self, admin: Conn, **changes: Any) -> None:
        self.admin = admin
        self.model = changes.get("model", "text-embedding-3-small")
        self.revision: str | None = changes.get("revision")
        self.dimensions = changes.get("dimensions", 1536)
        self.max_input_tokens = 8192
        self.sent: list[list[str]] = []
        self.open_transactions: list[int] = []
        self.meanwhile: Any = None  # run once, before the first batch is answered
        self.fail_after: int | None = None  # batches answered before a temporary failure

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        assert purpose == "document"
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise EmbeddingError("POST /embeddings answered 503", temporary=True)
        self.sent.append(list(texts))
        self.open_transactions.append(open_ingest_transactions(self.admin))
        if self.meanwhile is not None:
            self.meanwhile, meanwhile = None, self.meanwhile
            meanwhile()
        return [None if TOO_LONG in t else tuple(vector(t, self.dimensions)) for t in texts]


def open_ingest_transactions(admin: Conn) -> int:
    row = admin.execute(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE usename = 'remitops_ingest' AND xact_start IS NOT NULL"
    ).fetchone()
    assert row is not None
    return int(row[0])


async def embed(engine: AsyncEngine, provider: Provider, **options: Any) -> EmbedSummary:
    options.setdefault("provider_kind", "openai")
    options.setdefault("max_texts", 5000)
    return await embed_source(SOURCE.name, engine, provider, **options)


def stored(admin: Conn, table: str = TABLE) -> dict[str, tuple[str, list[float]]]:
    """Each vector by its chunk's ID: the row's version (xmin) and the vector."""
    rows = admin.execute(
        f"SELECT chunk_id::text, xmin::text, embedding::text FROM {table}"  # noqa: S608
    ).fetchall()
    return {
        chunk: (xmin, [float(value) for value in values.strip("[]").split(",")])
        for chunk, xmin, values in rows
    }


def sent(provider: Provider) -> list[str]:
    return sorted(t for batch in provider.sent for t in batch)


def chunk_texts(admin: Conn) -> dict[str, tuple[str, str]]:
    """Each chunk's embedded text, as ingestion hashed it, and the stored hash, by ID."""
    rows = admin.execute(
        "SELECT id::text, heading_text, content, content_hash FROM remitops.chunks"
    ).fetchall()
    return {id_: (f"{heading}\n\n{content}", digest) for id_, heading, content, digest in rows}


# --- Every chunk gets one vector, of exactly its hashed text ------------------------------------


async def test_every_chunk_gets_exactly_one_vector_of_its_hashed_text(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    provider = Provider(admin)

    summary = await embed(engine, provider)

    texts = chunk_texts(admin)
    vectors = stored(admin)
    assert vectors.keys() == texts.keys()
    for chunk_id, (embedded_text, digest) in texts.items():
        assert hashlib.sha256(embedded_text.encode()).hexdigest() == digest
        assert vectors[chunk_id][1] == pytest.approx(vector(embedded_text, 1536), abs=1e-6)
    assert sent(provider) == sorted(t for t, _ in texts.values())
    assert summary == EmbedSummary(
        SOURCE.name,
        "text-embedding-3-small",
        embedded=len(texts),
        too_long=0,
        already=0,
        dimensions=1536,
        active=True,
    )


async def test_no_model_call_is_made_while_a_transaction_is_open(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    provider = Provider(admin)

    await embed(engine, provider, batch_size=1)

    assert len(provider.open_transactions) > 1
    assert set(provider.open_transactions) == {0}


async def test_the_run_is_audited_with_counts_only(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout())

    summary = await embed(engine, Provider(admin))

    assert audit(admin)[-1] == (
        "knowledge.embedded",
        None,
        {
            "source": SOURCE.name,
            "model": "text-embedding-3-small",
            "dimensions": 1536,
            "active": True,
            "embedded": summary.embedded,
            "too_long": 0,
            "already": 0,
        },
    )


# --- Filling a model before a switch (S2-7c) ----------------------------------------------------


async def test_an_inactive_registered_model_is_filled_in_its_own_table(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    await embed(engine, Provider(admin))
    active_before = stored(admin)
    provider = Provider(admin, **LARGE)

    summary = await embed(engine, provider)

    assert stored(admin, LARGE_TABLE).keys() == chunk_texts(admin).keys()
    assert stored(admin) == active_before  # the table search reads is left as it is
    assert (summary.model, summary.dimensions, summary.active) == (
        "text-embedding-3-large",
        1536,
        False,
    )
    assert summary.embedded == len(chunk_texts(admin))
    assert audit(admin)[-1][2]["active"] is False


async def test_each_models_table_is_filled_on_its_own(admin: Conn, engine: AsyncEngine) -> None:
    # A vector in one model's table does not count for another's.
    await run(engine, checkout())
    await embed(engine, Provider(admin))
    provider = Provider(admin, **LARGE)

    summary = await embed(engine, provider)

    assert (summary.embedded, summary.already) == (len(chunk_texts(admin)), 0)
    assert sent(provider) == sorted(text for text, _ in chunk_texts(admin).values())


# --- Only what has no vector is sent -----------------------------------------------------------


async def test_a_second_run_sends_no_text_and_writes_no_row(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    first = await embed(engine, Provider(admin))
    before = stored(admin)
    provider = Provider(admin)

    second = await embed(engine, provider)

    assert provider.sent == []
    assert stored(admin) == before
    assert (second.embedded, second.already) == (0, first.embedded)


async def test_after_an_edit_only_new_chunks_are_embedded_and_kept_ones_keep_their_vector(
    admin: Conn, engine: AsyncEngine
) -> None:
    # A chunk per section, so editing one section leaves the others' chunks as they are.
    await run(engine, checkout(), preparer=EACH_SECTION)
    await embed(engine, Provider(admin))
    before = stored(admin)
    edited = CHECKOUT.replace(b"Restart the pods.", b"Restart the pods one at a time.")
    await run(engine, checkout(edited), preparer=EACH_SECTION)
    provider = Provider(admin)

    summary = await embed(engine, provider)

    after = stored(admin)
    kept = before.keys() & after.keys()
    assert kept and all(after[chunk] == before[chunk] for chunk in kept)  # never rewritten
    new = after.keys() - before.keys()
    assert sent(provider) == sorted(chunk_texts(admin)[chunk][0] for chunk in new)
    assert summary.embedded == len(new) == 1
    assert after.keys() == chunk_texts(admin).keys()  # removed chunks took their vectors along


async def test_a_chunk_removed_while_its_text_was_being_embedded_is_skipped(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    provider = Provider(admin)
    gone = admin.execute(
        "SELECT c.id::text FROM remitops.chunks c JOIN remitops.documents d"
        " ON d.id = c.document_id WHERE d.path = 'runbooks/scale.md'"
    ).fetchall()
    provider.meanwhile = lambda: admin.execute(
        "DELETE FROM remitops.documents WHERE path = 'runbooks/scale.md'"
    )

    summary = await embed(engine, provider)

    assert stored(admin).keys() == chunk_texts(admin).keys()
    assert not {chunk for (chunk,) in gone} & stored(admin).keys()
    assert summary.embedded == len(chunk_texts(admin))


async def test_a_temporary_failure_keeps_the_batches_already_stored(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    failing = Provider(admin)
    failing.fail_after = 1

    with pytest.raises(EmbeddingError) as failed:
        await embed(engine, failing, batch_size=1)

    assert failed.value.temporary is True
    assert len(stored(admin)) == 1  # the first batch was stored before the failure
    retry = Provider(admin)
    summary = await embed(engine, retry, batch_size=1)
    assert (summary.embedded, summary.already) == (len(chunk_texts(admin)) - 1, 1)


# --- What is refused ----------------------------------------------------------------------------


async def test_a_chunk_over_the_models_limit_gets_no_vector_and_is_counted(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout(CHECKOUT.replace(b"Read the logs.", b"Read the logs. TOO-LONG")))

    first = await embed(engine, Provider(admin))
    retry = Provider(admin)
    second = await embed(engine, retry)

    assert first.too_long == 1
    assert len(stored(admin)) == len(chunk_texts(admin)) - 1
    # Not embedded in part, and asked again next time: it may fit another model.
    assert [TOO_LONG in t for batch in retry.sent for t in batch] == [True]
    assert (second.embedded, second.too_long) == (0, 1)


async def test_a_run_over_its_budget_is_refused_before_any_text_is_sent(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())
    provider = Provider(admin)

    with pytest.raises(EmbedError, match="max_texts_per_run") as refused:
        await embed(engine, provider, max_texts=1)

    assert refused.value.temporary is False
    assert provider.sent == []
    assert stored(admin) == {}


@pytest.mark.parametrize(
    ("changes", "kind"),
    [
        ({"dimensions": 768}, "openai"),
        ({"model": "text-embedding-3-large", "dimensions": 3072}, "openai"),
        ({}, "tei"),
    ],
    ids=["other-dimensions", "unregistered-model", "other-provider"],
)
async def test_a_provider_the_registry_does_not_list_is_refused_before_any_text_is_sent(
    admin: Conn, engine: AsyncEngine, changes: dict[str, Any], kind: str
) -> None:
    await run(engine, checkout())
    provider = Provider(admin, **changes)

    with pytest.raises(EmbedError):
        await embed(engine, provider, provider_kind=kind)

    assert provider.sent == []


# --- What the database refuses, whatever the code does ------------------------------------------


def test_the_registry_names_each_model_its_table_and_the_active_one(
    admin: Conn, engine: AsyncEngine
) -> None:
    rows = admin.execute(
        "SELECT provider, model, revision, dimensions, table_name, is_active"
        " FROM remitops.embedding_models ORDER BY model"
    ).fetchall()

    assert rows == [
        (
            "openai",
            "text-embedding-3-large",
            None,
            1536,
            "embeddings_text_embedding_3_large_1536",
            False,
        ),
        ("openai", "text-embedding-3-small", None, 1536, "embeddings_text_embedding_3_small", True),
    ]


def test_a_second_active_model_is_refused(admin: Conn, engine: AsyncEngine) -> None:
    with pytest.raises(psycopg.errors.UniqueViolation):
        admin.execute(
            "INSERT INTO remitops.embedding_models"
            " (provider, model, dimensions, table_name, is_active)"
            " VALUES ('openai', 'text-embedding-3-large', 1024, 'embeddings_large', true)"
        )


async def test_a_vector_of_another_length_is_refused(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout())

    with pytest.raises(psycopg.errors.DataException):
        admin.execute(
            f"INSERT INTO {TABLE} (document_id, chunk_id, embedding)"  # noqa: S608
            " SELECT document_id, id, array_fill(0.1, ARRAY[768])::extensions.vector"
            " FROM remitops.chunks LIMIT 1"
        )


async def test_a_vector_cannot_name_a_chunk_of_another_document(
    admin: Conn, engine: AsyncEngine
) -> None:
    await run(engine, checkout())

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        admin.execute(
            f"INSERT INTO {TABLE} (document_id, chunk_id, embedding)"  # noqa: S608
            " SELECT d.id, c.id, array_fill(0.1, ARRAY[1536])::extensions.vector"
            " FROM remitops.chunks c JOIN remitops.documents d ON d.id <> c.document_id LIMIT 1"
        )


async def test_the_ingest_role_cannot_rewrite_a_vector(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout())
    await embed(engine, Provider(admin))

    with pytest.raises(ProgrammingError) as refused:
        async with engine.begin() as connection:
            await connection.execute(
                text(f"UPDATE {TABLE} SET embedding = embedding")  # noqa: S608
            )

    assert isinstance(refused.value.orig, psycopg.errors.InsufficientPrivilege)


async def test_removing_a_document_removes_its_vectors(admin: Conn, engine: AsyncEngine) -> None:
    await run(engine, checkout())
    await embed(engine, Provider(admin))

    admin.execute("DELETE FROM remitops.documents WHERE path = %s", (PATH,))

    assert stored(admin).keys() == chunk_texts(admin).keys()
