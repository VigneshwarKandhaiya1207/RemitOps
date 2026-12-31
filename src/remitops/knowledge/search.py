"""Hybrid search under row-level security (S2-8a, RAG-5).

    result = await search(app_engine, user, question, capabilities=..., provider_for=...,
                          provider_kind="openai", redactor=..., settings=RetrievalSettings())

provider_for gives the provider for a registered model: the API's QueryProviders (searcher.py)
opens one per model, so a switch takes effect at the next search.

The engine connects as remitops_app. Every database read runs in as_user(), so Postgres filters
each row by the user's teams, roles and capabilities before the code sees it (S2-3):

1. Nothing is read or sent without runbook.read, or for a blank question.
2. The question is redacted, as runbooks are before storage: no secret or personal data reaches
   the embedding provider, and the redacted text is what full text searches.
3. In a first transaction: the registry's active model. The provider given for it must serve
   exactly it (provider, model, revision, dimensions), or the search is refused before anything
   is sent: a question embedded by one model cannot be compared with another's vectors.
4. With no transaction open, the question is embedded once, as a query. A provider that fails
   fails the search, saying whether asking again may work.
5. In a second transaction: the active model is read again (a switch meanwhile is refused as
   temporary: ask again), then one statement takes the nearest vectors from the active model's
   table and the best full-text matches from chunks.tsv, k_candidates from each, both under
   row-level security. HNSW scans iteratively in strict order, so rows the user cannot read do
   not use up the candidates: the index keeps going until it has enough readable ones.
6. The two ranked lists are fused here by weighted reciprocal rank fusion (fuse()), and the
   top_k returned with how each ranked. A tie goes to the chunk nearer in meaning, never to a
   random ID: chunk IDs are made at ingestion, so the same corpus ingested twice would otherwise
   rank its ties differently.

Full text matches any of the question's words (each stemmed, stop words dropped) and ranks with
ts_rank_cd, headings weighing more than content (migration 0009). A list weighted 0 is not
searched: with the vector list off, no question is embedded at all.

The log line `search` holds counts and the model, never the question.
"""

import math
import time
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from remitops.core.db import Asker, as_user
from remitops.core.db_errors import sqlstate, temporary
from remitops.core.settings import EmbeddingSettings, RetrievalSettings
from remitops.harness.guardrails import Evidence
from remitops.harness.redaction import Redactor
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.embeddings import EmbeddingError, EmbeddingProvider
from remitops.knowledge.vector_tables import checked

READ = "runbook.read"

log = structlog.get_logger(__name__)


class SearchError(Exception):
    """The search could not run as asked. Nothing partial is returned."""

    def __init__(self, message: str, *, temporary: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary


@dataclass(frozen=True)
class Hit:
    chunk_id: str
    document_id: str
    path: str
    title: str
    ordinal: int
    heading_path: tuple[str, ...]
    content: str
    content_hash: str  # of the text embedded for the chunk, as ingestion stored it
    score: float  # the fused score
    vector_rank: int | None  # 1 is nearest; None: not among the vector candidates
    text_rank: int | None  # 1 is the best match; None: not among the text candidates
    similarity: float | None  # cosine similarity to the question, if a vector candidate


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[Hit, ...]
    model: str | None = None
    dimensions: int | None = None
    # The nearest readable vector's similarity, among the hits or not. The evidence gate weighs
    # the hits' own (evidence()): they are what a model would be given.
    best_similarity: float | None = None
    vector_candidates: int = 0
    text_candidates: int = 0

    def evidence(self) -> list[Evidence]:
        """The hits as the evidence gate weighs them (harness/guardrails.py)."""
        return [Evidence(hit.document_id, hit.content_hash, hit.similarity) for hit in self.hits]


NOTHING = SearchResult(hits=())


def fuse(
    vector: Sequence[str],
    text: Sequence[str],
    *,
    rrf_k: int,
    weight_vector: float,
    weight_text: float,
    top_k: int,
) -> list[tuple[str, float]]:
    """Each list's chunk IDs, best first, fused: the top_k by score.

    A tie goes to the better vector rank (nearer in meaning), then the better text rank, of the
    lists that count. Ranks within a list are unique, so two different chunks always differ
    there; the chunk ID is a last resort that a well-formed input never reaches.
    """
    scores: dict[str, float] = {}
    ranks: dict[str, list[float]] = {}
    for place, (ranked, weight) in enumerate(((vector, weight_vector), (text, weight_text))):
        if weight <= 0:
            continue
        for rank, chunk_id in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (rrf_k + rank)
            ranks.setdefault(chunk_id, [math.inf, math.inf])[place] = rank
    order = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], *ranks[chunk_id], chunk_id))
    return [(chunk_id, scores[chunk_id]) for chunk_id in order[:top_k]]


def query_settings(active: RegisteredModel, embeddings: EmbeddingSettings) -> EmbeddingSettings:
    """The configured provider's settings, set to the active model: the question must be
    embedded by the model whose table is searched, whatever model is being filled meanwhile."""
    if active.provider != embeddings.provider:
        raise SearchError(
            f"the active model is {active.provider}'s {active.model}, but the configured"
            f" provider is {embeddings.provider}"
        )
    return embeddings.model_copy(
        update={
            "model": active.model,
            "revision": active.revision,
            "dimensions": active.dimensions,
        }
    )


def _check_serves(active: RegisteredModel, provider_kind: str, provider: EmbeddingProvider) -> None:
    served = (provider_kind, provider.model, provider.revision, provider.dimensions)
    wanted = (active.provider, active.model, active.revision, active.dimensions)
    if served != wanted:
        raise SearchError(
            f"the provider serves {provider.model} at {provider.dimensions} dimensions; the"
            f" active model is {active.model} at {active.dimensions}"
        )


_ACTIVE = text(
    "SELECT provider, model, revision, dimensions, table_name, is_active"
    " FROM remitops.embedding_models WHERE is_active"
)
_ITERATIVE = text(
    "SELECT set_config('hnsw.iterative_scan', 'strict_order', true),"
    " set_config('hnsw.ef_search', :ef_search, true)"
)
# The table name is checked by vector_tables.checked() before it is formatted in. The question's
# vector and words are parameters. Each inner query orders by the index's own expression, so
# HNSW and the GIN index can serve it; row-level security filters every row either reads.
_SEARCH = """
WITH v AS (
    SELECT chunk_id,
           row_number() OVER (ORDER BY distance, chunk_id) AS r,
           1 - distance AS similarity
    FROM (
        SELECT e.chunk_id, e.embedding <=> CAST(:vector AS extensions.vector) AS distance
        FROM remitops.{table} e
        WHERE CAST(:vector AS text) IS NOT NULL
        ORDER BY e.embedding <=> CAST(:vector AS extensions.vector)
        LIMIT :vector_limit
    ) nearest
), t AS (
    SELECT id AS chunk_id, row_number() OVER (ORDER BY rank DESC, id) AS r
    FROM (
        SELECT c.id, ts_rank_cd(c.tsv, q.words) AS rank
        FROM remitops.chunks c,
             (SELECT CAST(
                 replace(CAST(plainto_tsquery('english', :words) AS text), ' & ', ' | ')
                 AS tsquery) AS words) q
        WHERE c.tsv @@ q.words
        ORDER BY rank DESC, c.id
        LIMIT :text_limit
    ) matched
)
SELECT c.id::text, c.document_id::text, d.path, d.title, c.ordinal, c.heading_path, c.content,
       v.r, v.similarity, t.r, c.content_hash
FROM v FULL JOIN t ON t.chunk_id = v.chunk_id
JOIN remitops.chunks c ON c.id = COALESCE(v.chunk_id, t.chunk_id)
JOIN remitops.documents d ON d.id = c.document_id
"""


async def _active(connection: AsyncConnection) -> RegisteredModel | None:
    row = (await connection.execute(_ACTIVE)).first()
    return RegisteredModel(*row) if row is not None else None


async def search(
    engine: AsyncEngine,
    user: Asker,
    question: str,
    *,
    capabilities: AbstractSet[str],
    provider_for: Callable[[RegisteredModel], Awaitable[EmbeddingProvider]],
    provider_kind: str,
    redactor: Redactor,
    settings: RetrievalSettings,
) -> SearchResult:
    """The chunks the user may read that best answer the question, best first."""
    if READ not in capabilities or not question.strip():
        return NOTHING
    started = time.monotonic()
    words = redactor.redact(question).text

    try:
        async with as_user(
            engine,
            user,
            capabilities=capabilities,
            statement_timeout_ms=settings.statement_timeout_ms,
        ) as connection:
            active = await _active(connection)
    except DBAPIError as error:
        raise _database_error(error) from error
    if active is None:
        raise SearchError("no embedding model is active")
    table = checked(active.table)

    vector: str | None = None
    if settings.weight_vector > 0:
        provider = await provider_for(active)
        _check_serves(active, provider_kind, provider)
        # No transaction is open here: the model call holds no connection.
        try:
            [embedded] = await provider.embed([words], "query")
        except EmbeddingError as error:
            # The provider's message is ours (embeddings.py): it never quotes the question.
            raise SearchError(
                f"the embedding provider failed: {error}", temporary=error.temporary
            ) from error
        if embedded is None:
            raise SearchError("the question is too long for the active model")
        vector = "[" + ",".join(repr(value) for value in embedded) + "]"

    try:
        async with as_user(
            engine,
            user,
            capabilities=capabilities,
            statement_timeout_ms=settings.statement_timeout_ms,
        ) as connection:
            if await _active(connection) != active:
                raise SearchError(
                    "the active embedding model was switched during the search: ask again",
                    temporary=True,
                )
            await connection.execute(_ITERATIVE, {"ef_search": str(settings.k_candidates)})
            rows = (
                await connection.execute(
                    text(_SEARCH.format(table=table)),
                    {
                        "vector": vector,
                        "vector_limit": settings.k_candidates if vector is not None else 0,
                        "words": words,
                        "text_limit": settings.k_candidates if settings.weight_text > 0 else 0,
                    },
                )
            ).all()
    except DBAPIError as error:
        raise _database_error(error) from error

    by_id = {row[0]: row for row in rows}
    # Columns: 7 is the vector rank, 8 the similarity, 9 the text rank, 10 the content hash.
    vector_ranked = [row[0] for row in sorted(rows, key=lambda row: row[7] or 0) if row[7]]
    text_ranked = [row[0] for row in sorted(rows, key=lambda row: row[9] or 0) if row[9]]
    fused = fuse(
        vector_ranked,
        text_ranked,
        rrf_k=settings.rrf_k,
        weight_vector=settings.weight_vector,
        weight_text=settings.weight_text,
        top_k=settings.top_k,
    )
    hits = tuple(_hit(by_id[chunk_id], score) for chunk_id, score in fused)
    similarities = [float(row[8]) for row in rows if row[8] is not None]
    result = SearchResult(
        hits=hits,
        model=active.model,
        dimensions=active.dimensions,
        best_similarity=max(similarities) if similarities else None,
        vector_candidates=len(vector_ranked),
        text_candidates=len(text_ranked),
    )
    log.info(
        "search",
        subject=user.subject,
        model=result.model,
        vector_candidates=result.vector_candidates,
        text_candidates=result.text_candidates,
        hits=len(hits),
        milliseconds=round((time.monotonic() - started) * 1000),
    )
    return result


def _hit(row: Any, score: float) -> Hit:
    chunk_id, document_id, path, title, ordinal, heading_path, content = row[:7]
    vector_rank, similarity, text_rank, content_hash = row[7:]
    return Hit(
        chunk_id=chunk_id,
        document_id=document_id,
        path=path,
        title=title,
        ordinal=ordinal,
        heading_path=tuple(heading_path),
        content=content,
        content_hash=content_hash,
        score=score,
        vector_rank=vector_rank,
        text_rank=text_rank,
        similarity=float(similarity) if similarity is not None else None,
    )


def _database_error(error: DBAPIError) -> SearchError:
    # The type and the code only: the database's message may quote a row.
    found = type(error.orig).__name__ if error.orig is not None else type(error).__name__
    return SearchError(
        f"the database failed ({found}, SQLSTATE {sqlstate(error) or 'none'})",
        temporary=temporary(error),
    )
