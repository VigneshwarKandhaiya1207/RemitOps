"""The evaluation runner (S2-14a): the real search and the real evidence gate, over a question set.

Every search goes through knowledge.search.search as the given reader, under row-level security,
with no cache, so the numbers describe retrieval and not Redis. The relevant chunks of each
question are read the same way, as the reader, and found by its anchors (anchors.py): a label
the reader cannot resolve stops the run.

- run_retrieval scores one mode: hybrid (the settings as given), vector (full text weighted 0)
  or text (vectors weighted 0). Search skips a list weighted 0.
- run_abstention weighs each question's hits with the evidence gate, at the settings' threshold,
  and compares the refusals with what was expected.
"""

from collections.abc import Awaitable, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db import Asker, as_user
from remitops.core.settings import RetrievalSettings
from remitops.evaluation.anchors import ChunkText, relevant_chunks
from remitops.evaluation.datasets import RetrievalQuestion, RetrievalSet
from remitops.evaluation.metrics import (
    AbstentionScores,
    abstention_scores,
    first_relevant_rank,
    hit_rate,
    mean_reciprocal_rank,
    ndcg,
)
from remitops.harness.guardrails import evidence_gate
from remitops.harness.redaction import Redactor
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.embeddings import EmbeddingProvider
from remitops.knowledge.search import SearchResult, search

type Mode = Literal["hybrid", "vector", "text"]
MODES: tuple[Mode, ...] = ("hybrid", "vector", "text")  # in the order reports list them
# What search takes to embed a question with the active model, as the API passes it.
type ProviderFor = Callable[[RegisteredModel], Awaitable[EmbeddingProvider]]

K = (1, 3, 5, 8)
NDCG_K = 8

_DOCUMENT_CHUNKS = text(
    """
    SELECT c.id::text, c.content
    FROM remitops.chunks c
    JOIN remitops.documents d ON d.id = c.document_id
    JOIN remitops.sources s ON s.id = d.source_id
    WHERE s.name = :source AND d.path = :path
    ORDER BY c.ordinal
    """
)


@dataclass(frozen=True)
class Summary:
    count: int
    hit_at: dict[int, float]
    mrr: float
    ndcg: float


@dataclass(frozen=True)
class QuestionResult:
    question: str
    source: str
    style: str
    rank: int | None
    ndcg: float


@dataclass(frozen=True)
class RetrievalReport:
    mode: Mode
    overall: Summary
    by_source: dict[str, Summary]
    by_style: dict[str, Summary]
    questions: tuple[QuestionResult, ...]


@dataclass(frozen=True)
class AbstentionOutcome:
    question: str
    expected_abstain: bool
    abstained: bool
    best_similarity: float | None


@dataclass(frozen=True)
class AbstentionReport:
    scores: AbstentionScores
    outcomes: tuple[AbstentionOutcome, ...]


@dataclass(frozen=True)
class _Searching:
    engine: AsyncEngine
    reader: Asker
    capabilities: AbstractSet[str]
    provider_for: ProviderFor
    provider_kind: str
    redactor: Redactor

    async def __call__(self, question: str, settings: RetrievalSettings) -> SearchResult:
        return await search(
            self.engine,
            self.reader,
            question,
            capabilities=self.capabilities,
            provider_for=self.provider_for,
            provider_kind=self.provider_kind,
            redactor=self.redactor,
            settings=settings,
        )


async def run_retrieval(
    engine: AsyncEngine,
    reader: Asker,
    dataset: RetrievalSet,
    *,
    capabilities: AbstractSet[str],
    provider_for: ProviderFor,
    provider_kind: str,
    redactor: Redactor,
    settings: RetrievalSettings,
    mode: Mode = "hybrid",
) -> RetrievalReport:
    if settings.top_k < NDCG_K:
        raise ValueError(f"retrieval.top_k must be at least {NDCG_K} to score Hit@{NDCG_K}")
    searching = _Searching(engine, reader, capabilities, provider_for, provider_kind, redactor)
    # Every label is resolved before the first search: a wrong one stops the run at once.
    relevant = [
        relevant_chunks(
            question, await _chunks_of(engine, reader, capabilities, question, settings)
        )
        for question in dataset.questions
    ]
    moded = settings_for(settings, mode)
    results: list[QuestionResult] = []
    for question, answers in zip(dataset.questions, relevant, strict=True):
        found = await searching(question.question, moded)
        ranked = [hit.chunk_id for hit in found.hits]
        results.append(
            QuestionResult(
                question=question.question,
                source=question.source,
                style=question.style,
                rank=first_relevant_rank(ranked, answers),
                ndcg=ndcg(ranked, answers, k=NDCG_K),
            )
        )
    return RetrievalReport(
        mode=mode,
        overall=_summary(results),
        by_source=_grouped(results, lambda result: result.source),
        by_style=_grouped(results, lambda result: result.style),
        questions=tuple(results),
    )


async def run_abstention(
    engine: AsyncEngine,
    reader: Asker,
    *,
    answerable: Sequence[str],
    no_source: Sequence[str],
    capabilities: AbstractSet[str],
    provider_for: ProviderFor,
    provider_kind: str,
    redactor: Redactor,
    settings: RetrievalSettings,
) -> AbstentionReport:
    searching = _Searching(engine, reader, capabilities, provider_for, provider_kind, redactor)
    asked = [(question, False) for question in answerable] + [(q, True) for q in no_source]
    outcomes: list[AbstentionOutcome] = []
    for question, expected in asked:
        found = await searching(question, settings)
        verdict = evidence_gate(
            found.evidence(),
            model=found.model,
            min_relevance=settings.min_relevance,
            min_sources=settings.min_sources,
        )
        similarities = [hit.similarity for hit in found.hits if hit.similarity is not None]
        outcomes.append(
            AbstentionOutcome(
                question=question,
                expected_abstain=expected,
                abstained=not verdict.passed,
                best_similarity=max(similarities) if similarities else None,
            )
        )
    scores = abstention_scores(
        [outcome.expected_abstain for outcome in outcomes],
        [outcome.abstained for outcome in outcomes],
    )
    return AbstentionReport(scores=scores, outcomes=tuple(outcomes))


async def run_sets(
    engine: AsyncEngine,
    reader: Asker,
    retrieval_set: RetrievalSet,
    no_source: Sequence[str],
    *,
    capabilities: AbstractSet[str],
    provider_for: ProviderFor,
    provider_kind: str,
    redactor: Redactor,
    settings: RetrievalSettings,
) -> tuple[tuple[RetrievalReport, ...], AbstentionReport]:
    """Retrieval in every mode, then abstention: the retrieval questions should be answered."""
    modes = tuple(
        [
            await run_retrieval(
                engine,
                reader,
                retrieval_set,
                capabilities=capabilities,
                provider_for=provider_for,
                provider_kind=provider_kind,
                redactor=redactor,
                settings=settings,
                mode=mode,
            )
            for mode in MODES
        ]
    )
    abstention = await run_abstention(
        engine,
        reader,
        answerable=[question.question for question in retrieval_set.questions],
        no_source=no_source,
        capabilities=capabilities,
        provider_for=provider_for,
        provider_kind=provider_kind,
        redactor=redactor,
        settings=settings,
    )
    return modes, abstention


async def _chunks_of(
    engine: AsyncEngine,
    reader: Asker,
    capabilities: AbstractSet[str],
    question: RetrievalQuestion,
    settings: RetrievalSettings,
) -> list[ChunkText]:
    async with as_user(
        engine,
        reader,
        capabilities=capabilities,
        statement_timeout_ms=settings.statement_timeout_ms,
    ) as connection:
        rows = await connection.execute(
            _DOCUMENT_CHUNKS, {"source": question.source, "path": question.path}
        )
        return [ChunkText(chunk_id=row[0], content=row[1]) for row in rows]


def settings_for(settings: RetrievalSettings, mode: Mode) -> RetrievalSettings:
    """The settings a mode searches with. Both text weights are set (S2-14e): vector only fuses
    no text for any question, and text only searches every question by text. With one list, its
    weight does not change the order, so text only weighs both kinds of question 1."""
    if mode == "vector":
        return settings.model_copy(update={"weight_text": 0.0, "weight_text_without_names": 0.0})
    if mode == "text":
        return settings.model_copy(
            update={"weight_vector": 0.0, "weight_text": 1.0, "weight_text_without_names": 1.0}
        )
    return settings


def _summary(results: Sequence[QuestionResult]) -> Summary:
    ranks = [result.rank for result in results]
    return Summary(
        count=len(results),
        hit_at={k: hit_rate(ranks, k) for k in K},
        mrr=mean_reciprocal_rank(ranks),
        ndcg=sum(result.ndcg for result in results) / len(results),
    )


def _grouped(
    results: Sequence[QuestionResult], key: Callable[[QuestionResult], str]
) -> dict[str, Summary]:
    groups: dict[str, list[QuestionResult]] = {}
    for result in results:
        groups.setdefault(key(result), []).append(result)
    return {name: _summary(group) for name, group in sorted(groups.items())}
