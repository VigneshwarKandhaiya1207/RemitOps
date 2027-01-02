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

Full text matches any of the question's terms (each stemmed, stop words dropped), a name as
itself or as all its parts, and ranks the chunks matching every term first, then those matching
every name, each tier by ts_rank_cd, headings weighing more than content (text_query.py, migration
0009). The text list weighs weight_text for a question that names something and
weight_text_without_names for one that does not (S2-14e, text_weight()). A list weighted 0 is not
searched: with the vector list off, no question is embedded at all.

With a retrieval cache (S2-11, retrieval_cache.py), the first transaction also reads the corpus
generation and the active model's registry ID, and the cache is asked for that key before any
model call. On a hit nothing is embedded: the second transaction loads the cached chunk IDs as
the user, under row-level security, in the cached order. A chunk the user may no longer read, or
that is gone, is left out, and nothing takes its place. On a miss the second transaction reads
the generation again, and the result is stored under that one: the key and the result describe
the same snapshot (ADR-0006, decision 4). Without Redis the search goes on as without a cache.

The question searched, embedded and matched is the redacted text with its spaces trimmed and
collapsed, as the cache's key names it.

The log line `search` holds counts, the model and the cache's part (hit, miss, unavailable or
off), never the question.
"""

import contextlib
import hashlib
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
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
from remitops.knowledge.cache_metrics import Lookup, count_dropped, count_lookup
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.embeddings import EmbeddingError, EmbeddingProvider
from remitops.knowledge.retrieval_cache import (
    Cached,
    CacheUnavailable,
    RetrievalCache,
    key,
    normalized,
)
from remitops.knowledge.text_query import TextQuery, text_query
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
    # The text list's weight for this question (text_weight()); None: nothing was searched.
    text_weight: float | None = None

    def evidence(self) -> list[Evidence]:
        """The hits as the evidence gate weighs them (harness/guardrails.py), each text keyed by
        a hash of its content alone. content_hash covers the embedded text, heading included, so
        a runbook copied under another title would count as a second source (S2-9c)."""
        return [
            Evidence(hit.document_id, _text_key(hit.content), hit.similarity) for hit in self.hits
        ]


def _text_key(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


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
_CACHE_STATE = text(
    "SELECT (SELECT generation FROM remitops.corpus_state),"
    " (SELECT id::text FROM remitops.embedding_models WHERE is_active)"
)
# A cache hit's chunks, read again as the user: row-level security filters each one.
_BY_ID = text(
    "SELECT c.id::text, c.document_id::text, d.path, d.title, c.ordinal, c.heading_path,"
    " c.content, c.content_hash"
    " FROM remitops.chunks c JOIN remitops.documents d ON d.id = c.document_id"
    " WHERE c.id = ANY(CAST(:ids AS uuid[]))"
)
_ITERATIVE = text(
    "SELECT set_config('hnsw.iterative_scan', 'strict_order', true),"
    " set_config('hnsw.ef_search', :ef_search, true)"
)
# The table name is checked by vector_tables.checked() before it is formatted in. The question's
# vector and the three text queries (text_query.py) are parameters. Each inner query orders by
# the index's own expression, so HNSW and the GIN index can serve it; row-level security filters
# every row either reads. Text candidates are any term's matches, in tiers: every term, then
# every name, then the rest, each by ts_rank_cd, so the 50 kept are the closest matches.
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
    SELECT id AS chunk_id, row_number() OVER (ORDER BY tier, rank DESC, id) AS r
    FROM (
        SELECT c.id, ts_rank_cd(c.tsv, q.either) AS rank,
               CASE WHEN c.tsv @@ q.every THEN 0 WHEN c.tsv @@ q.names THEN 1 ELSE 2 END AS tier
        FROM remitops.chunks c,
             (SELECT to_tsquery('english', :either) AS either,
                     to_tsquery('english', :every) AS every,
                     to_tsquery('english', :names) AS names) q
        WHERE c.tsv @@ q.either
        ORDER BY tier, rank DESC, c.id
        LIMIT :text_limit
    ) matched
)
SELECT c.id::text, c.document_id::text, d.path, d.title, c.ordinal, c.heading_path, c.content,
       v.r, v.similarity, t.r, c.content_hash
FROM v FULL JOIN t ON t.chunk_id = v.chunk_id
JOIN remitops.chunks c ON c.id = COALESCE(v.chunk_id, t.chunk_id)
JOIN remitops.documents d ON d.id = c.document_id
"""


def text_weight(query: TextQuery | None, settings: RetrievalSettings) -> float:
    """The text list's weight for a question (S2-14e): weight_text if it names something,
    weight_text_without_names if not, and 0 if it has no word to search by."""
    if query is None:
        return 0.0
    return settings.weight_text if query.names else settings.weight_text_without_names


def _text_parameters(words: str) -> dict[str, str]:
    """The three text queries, bound as parameters. A question without a word gets empty ones,
    which match nothing (its text list is not searched: text_limit is 0)."""
    query = text_query(words)
    if query is None:
        return {"either": "", "every": "", "names": ""}
    return {"either": query.either, "every": query.every, "names": query.names or query.every}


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
    cache: RetrievalCache | None = None,
    policy_version: str | None = None,
) -> SearchResult:
    """The chunks the user may read that best answer the question, best first.

    With a cache, policy_version is required: it is part of who is asking.
    """
    if cache is not None and policy_version is None:
        raise ValueError("a cached search needs the policy version")
    # The cache, and the policy version its keys hold, or neither.
    caching = (cache, policy_version) if cache is not None and policy_version is not None else None
    if READ not in capabilities or not question.strip():
        return NOTHING
    started = time.monotonic()
    words = normalized(redactor.redact(question).text)
    weight = text_weight(text_query(words), settings)

    try:
        async with as_user(
            engine,
            user,
            capabilities=capabilities,
            statement_timeout_ms=settings.statement_timeout_ms,
        ) as connection:
            active = await _active(connection)
            state = await _cache_state(connection) if caching is not None else None
    except DBAPIError as error:
        raise _database_error(error) from error
    if active is None:
        raise SearchError("no embedding model is active")
    table = checked(active.table)

    part = "off"
    if caching is not None and state is not None:
        lookup: Lookup
        try:
            cached = await caching[0].get(_key(state, settings, user, caching[1], words))
        except CacheUnavailable:
            cached, lookup = None, "unavailable"
        else:
            lookup = "hit" if cached is not None else "miss"
        count_lookup(lookup)
        part = lookup
        if cached is not None:
            result = replace(
                await _reload(engine, user, capabilities, settings, active, cached),
                text_weight=weight,
            )
            _log(user, result, part, started)
            return result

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
            if caching is not None:
                state = await _cache_state(connection)
            await connection.execute(_ITERATIVE, {"ef_search": str(settings.k_candidates)})
            rows = (
                await connection.execute(
                    text(_SEARCH.format(table=table)),
                    {
                        "vector": vector,
                        "vector_limit": settings.k_candidates if vector is not None else 0,
                        **_text_parameters(words),
                        "text_limit": settings.k_candidates if weight > 0 else 0,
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
        weight_text=weight,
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
        text_weight=weight,
    )
    if caching is not None and state is not None and part == "miss":
        # Under the generation read with the search: the key and the result are one snapshot.
        where = _key(state, settings, user, caching[1], words)
        with contextlib.suppress(CacheUnavailable):  # warned in the cache; the answer stands
            await caching[0].put(where, Cached.of(result))
    _log(user, result, part, started)
    return result


async def _cache_state(connection: AsyncConnection) -> tuple[int, str] | None:
    """The corpus generation and the active model's registry ID, or None with no active model."""
    row = (await connection.execute(_CACHE_STATE)).first()
    if row is None or row[0] is None or row[1] is None:
        return None
    return int(row[0]), str(row[1])


def _key(
    state: tuple[int, str],
    settings: RetrievalSettings,
    user: Asker,
    policy_version: str,
    words: str,
) -> str:
    generation, model_id = state
    return key(
        generation=generation,
        model_id=model_id,
        settings=settings,
        user=user,
        policy_version=policy_version,
        question=words,
    )


async def _reload(
    engine: AsyncEngine,
    user: Asker,
    capabilities: AbstractSet[str],
    settings: RetrievalSettings,
    active: RegisteredModel,
    cached: Cached,
) -> SearchResult:
    """A cache hit, its chunks read again as the user, in the cached order."""
    # Only an ID that can name a chunk is asked for; any other names none.
    ids = [hit.chunk_id for hit in cached.hits if _is_uuid(hit.chunk_id)]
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
            rows = (await connection.execute(_BY_ID, {"ids": ids})).all() if ids else []
    except DBAPIError as error:
        raise _database_error(error) from error
    readable = {row[0]: row for row in rows}
    hits = tuple(
        Hit(
            chunk_id=hit.chunk_id,
            document_id=readable[hit.chunk_id][1],
            path=readable[hit.chunk_id][2],
            title=readable[hit.chunk_id][3],
            ordinal=readable[hit.chunk_id][4],
            heading_path=tuple(readable[hit.chunk_id][5]),
            content=readable[hit.chunk_id][6],
            content_hash=readable[hit.chunk_id][7],
            score=hit.score,
            vector_rank=hit.vector_rank,
            text_rank=hit.text_rank,
            similarity=hit.similarity,
        )
        for hit in cached.hits
        if hit.chunk_id in readable
    )
    # Withdrawn from this user, gone, or never a chunk: counted, never named.
    count_dropped(len(cached.hits) - len(hits))
    return SearchResult(
        hits=hits,
        model=active.model,
        dimensions=active.dimensions,
        best_similarity=cached.best_similarity,
        vector_candidates=cached.vector_candidates,
        text_candidates=cached.text_candidates,
    )


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _log(user: Asker, result: SearchResult, part: str, started: float) -> None:
    log.info(
        "search",
        subject=user.subject,
        model=result.model,
        cache=part,
        vector_candidates=result.vector_candidates,
        text_candidates=result.text_candidates,
        text_weight=result.text_weight,
        hits=len(result.hits),
        milliseconds=round((time.monotonic() - started) * 1000),
    )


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
