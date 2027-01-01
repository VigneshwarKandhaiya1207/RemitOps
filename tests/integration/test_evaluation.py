"""The evaluation runner against a real Postgres, under row-level security (S2-14a, PRD §8.1).

The sample runbooks are ingested as two sources with different readers and embedded with the
real model's recorded vectors; the golden questions, anchored (tests/fixtures/retrieval/
eval_set.yaml), are searched through the real search() and weighed by the real evidence gate.

- Retrieval: every golden question's answer is found where the golden set says it must be.
- Abstention, no source: the off-topic questions are refused and the golden ones answered, at
  the threshold calibrated on them (S2-9).
- Abstention, a source the person cannot see: storefront questions asked by a payments responder.
  The real corpus has no such runbooks (every role reads all three sources), so this category
  is measured here.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.settings import RetrievalSettings
from remitops.evaluation.anchors import UnresolvedAnchor
from remitops.evaluation.datasets import RetrievalQuestion, RetrievalSet, load_retrieval_set
from remitops.evaluation.runner import run_abstention, run_retrieval
from remitops.identity.principal import Principal
from tests.fixtures.retrieval.record import GOLDEN
from tests.integration.test_ingest_write import REDACTOR, engine, registered
from tests.integration.test_search import (
    BOTH,
    READ,
    STOREFRONT,
    VERA,
    Serving,
    app_engine,
    corpus,
)
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "registered"]  # fixtures, used by name

EVAL_SET = load_retrieval_set(Path(__file__).parents[1] / "fixtures/retrieval/eval_set.yaml")
GOLDEN_SET: dict[str, Any] = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
WITHIN = {entry["question"]: entry["within"] for entry in GOLDEN_SET["questions"]}
OFF_TOPIC: list[str] = GOLDEN_SET["off_topic"]


def searching() -> dict[str, Any]:
    return {
        "capabilities": READ,
        "provider_for": Serving(RecordedProvider()),
        "provider_kind": "openai",
        "redactor": REDACTOR,
        "settings": RetrievalSettings(),
    }


async def retrieval(
    app: AsyncEngine, dataset: RetrievalSet = EVAL_SET, reader: Principal = BOTH, **changes: Any
) -> Any:
    return await run_retrieval(app, reader, dataset, **{**searching(), **changes})


# --- Retrieval -------------------------------------------------------------------------------


async def test_every_golden_answer_is_found_where_the_golden_set_says(
    app_engine: AsyncEngine,
) -> None:
    report = await retrieval(app_engine)

    assert report.mode == "hybrid"
    assert report.overall.count == len(EVAL_SET.questions)
    for result in report.questions:
        assert result.rank is not None, result.question
        assert result.rank <= WITHIN[result.question], result
    assert report.overall.hit_at[8] == 1.0


async def test_the_numbers_are_split_by_source_and_by_style(app_engine: AsyncEngine) -> None:
    report = await retrieval(app_engine)

    assert set(report.by_source) == {"storefront-runbooks", "payments-runbooks"}
    assert sum(summary.count for summary in report.by_source.values()) == 10
    assert set(report.by_style) == {"name", "symptom"}
    assert sum(summary.count for summary in report.by_style.values()) == 10


@pytest.mark.parametrize("mode", ["vector", "text"])
async def test_each_half_of_hybrid_search_is_scored_alone(
    app_engine: AsyncEngine, mode: str
) -> None:
    report = await retrieval(app_engine, mode=mode)

    assert report.mode == mode
    assert report.overall.count == 10
    assert 0.0 <= report.overall.mrr <= 1.0
    for value in report.overall.hit_at.values():
        assert 0.0 <= value <= 1.0


async def test_an_anchor_found_in_no_chunk_stops_the_run(app_engine: AsyncEngine) -> None:
    wrong = RetrievalQuestion.model_validate(
        {**EVAL_SET.questions[0].model_dump(), "anchors": ["This sentence is in no runbook."]}
    )

    with pytest.raises(UnresolvedAnchor, match=re.escape("This sentence is in no runbook.")):
        await retrieval(app_engine, RetrievalSet(description="d", questions=(wrong,)))


async def test_a_document_the_reader_cannot_see_stops_the_run(app_engine: AsyncEngine) -> None:
    # Vera reads the payments runbooks only: a storefront label cannot be resolved for her, and a
    # run as her must not score it as a miss.
    with pytest.raises(UnresolvedAnchor, match=re.escape("runbooks/alert-runbook.md")):
        await retrieval(app_engine, reader=VERA)


# --- Abstention ------------------------------------------------------------------------------


async def test_off_topic_questions_are_refused_and_golden_ones_answered(
    app_engine: AsyncEngine,
) -> None:
    answerable = [question.question for question in EVAL_SET.questions]

    report = await run_abstention(
        app_engine, BOTH, answerable=answerable, no_source=OFF_TOPIC, **searching()
    )

    assert report.scores.precision == 1.0
    assert report.scores.recall == 1.0
    assert report.scores.answered == report.scores.answerable == 10
    assert len(report.outcomes) == 10 + len(OFF_TOPIC)


async def test_a_question_whose_only_source_the_person_cannot_see_is_measured(
    app_engine: AsyncEngine,
) -> None:
    # Storefront questions asked by Vera, who reads only the payments runbooks. Each must be
    # refused; the report counts how many were, and says which were not.
    unseen = [
        question.question
        for question in EVAL_SET.questions
        if question.path.rpartition("/")[2] in STOREFRONT
    ]

    report = await run_abstention(app_engine, VERA, answerable=[], no_source=unseen, **searching())

    assert report.scores.should_abstain == len(unseen) == 7
    assert report.scores.recall is not None
    assert [o.expected_abstain for o in report.outcomes] == [True] * 7
