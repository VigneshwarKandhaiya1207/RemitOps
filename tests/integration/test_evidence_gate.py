"""The evidence gate with its default settings, over the sample runbooks and the vectors the real
model made (S2-9).

The default threshold is calibrated on these questions (design §7): every golden question, which
a sample runbook answers, passes; every off-topic question, which none answers, fails. A reader
who cannot see the runbook that answers fails too: row-level security removes the evidence
before the gate ever weighs it.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.settings import RetrievalSettings
from remitops.harness.guardrails import GuardrailResult, evidence_gate
from remitops.identity.principal import Principal
from remitops.knowledge.search import SearchResult
from tests.fixtures.retrieval.record import golden_questions, off_topic_questions
from tests.integration.test_ingest_write import engine, registered
from tests.integration.test_search import (
    BOTH,
    PAGE,
    SAM,
    TARGET,
    VERA,
    app_engine,
    ask,
    corpus,
)

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "registered"]  # fixtures, used by name

DEFAULTS = RetrievalSettings()


def verdict(result: SearchResult) -> GuardrailResult:
    return evidence_gate(
        result.evidence(),
        model=result.model,
        min_relevance=DEFAULTS.min_relevance,
        min_sources=DEFAULTS.min_sources,
    )


async def gate(app: AsyncEngine, question: str, user: Principal = BOTH) -> GuardrailResult:
    return verdict(await ask(app, question, user))


@pytest.mark.parametrize("question", golden_questions(), ids=lambda q: q[:40])
async def test_every_question_a_runbook_answers_passes(
    app_engine: AsyncEngine, question: str
) -> None:
    result = await gate(app_engine, question)

    assert result.passed, result.detail


@pytest.mark.parametrize("question", off_topic_questions(), ids=lambda q: q[:40])
async def test_every_question_no_runbook_answers_fails(
    app_engine: AsyncEngine, question: str
) -> None:
    result = await gate(app_engine, question)

    assert not result.passed, result.detail


@pytest.mark.parametrize(
    ("question", "user"),
    [(TARGET, VERA), (PAGE, SAM)],
    ids=["storefront-answer-payments-reader", "payments-answer-storefront-reader"],
)
async def test_a_reader_who_cannot_see_the_answer_fails_the_gate(
    app_engine: AsyncEngine, question: str, user: Principal
) -> None:
    # Each question passes for a reader of both teams' runbooks.
    assert (await gate(app_engine, question)).passed

    result = await gate(app_engine, question, user)

    assert not result.passed, result.detail
