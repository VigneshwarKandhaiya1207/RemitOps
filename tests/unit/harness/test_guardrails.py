"""EV-GATE (S2-9, GRD-3): the evidence gate, and the only way to a model with evidence.

The gate is code, never a model: it passes only when the best hit is relevant enough for the
active model and enough distinct documents support the answer. Below either, no model is called.
"""

import pytest

from remitops.harness.guardrails import Evidence, GuardrailResult, evidence_gate, gated

SMALL = "text-embedding-3-small"
THRESHOLDS = {SMALL: 0.45}
SECRET = "kubectl get secret prod-db -o yaml"  # what a hit's text could hold: never in a reason


def hit(document: str, similarity: float | None, content: str | None = None) -> Evidence:
    """A hit as the gate sees it: its document, its runbook text's key, its similarity."""
    return Evidence(
        document_id=document,
        text_key=content or f"hash-of-{document}",
        similarity=similarity,
    )


def gate(
    hits: list[Evidence],
    *,
    model: str | None = SMALL,
    thresholds: dict[str, float] | None = None,
    min_sources: int = 1,
) -> GuardrailResult:
    return evidence_gate(
        hits,
        model=model,
        min_relevance=THRESHOLDS if thresholds is None else thresholds,
        min_sources=min_sources,
    )


# --- Relevance -----------------------------------------------------------------------------------


def test_a_hit_at_exactly_the_threshold_passes() -> None:
    verdict = gate([hit("d1", 0.45)])

    assert verdict == GuardrailResult(
        rule_id="EV-GATE",
        passed=True,
        detail=(
            f"best similarity 0.4500 meets 0.4500 for {SMALL}; 1 supporting document, 1 needed"
        ),
    )


def test_just_below_the_threshold_fails() -> None:
    verdict = gate([hit("d1", 0.4499), hit("d2", 0.30)])

    assert not verdict.passed
    assert verdict.rule_id == "EV-GATE"
    assert verdict.detail == f"best similarity 0.4499 is below 0.4500 for {SMALL}"


def test_the_best_hit_decides_wherever_it_ranks() -> None:
    # Fusion may rank a weaker match first; relevance is the best similarity among the hits.
    assert gate([hit("d1", 0.20), hit("d2", 0.31), hit("d3", 0.62)]).passed


# --- Failing closed ------------------------------------------------------------------------------


def test_no_hits_is_no_evidence() -> None:
    assert gate([]) == GuardrailResult("EV-GATE", False, "no evidence")


def test_hits_without_a_similarity_have_no_relevance_measure() -> None:
    # The vector list weighted 0: full text found something, but nothing measures how relevant.
    verdict = gate([hit("d1", None), hit("d2", None)])

    assert verdict == GuardrailResult("EV-GATE", False, "no relevance measure")


@pytest.mark.parametrize("model", ["text-embedding-3-large", None], ids=["uncalibrated", "none"])
def test_a_model_without_a_calibrated_threshold_fails(model: str | None) -> None:
    # Similarity scales differ between models: another model's threshold means nothing here.
    verdict = gate([hit("d1", 0.99)], model=model)

    assert not verdict.passed
    assert verdict.detail == f"no relevance threshold for {model}"


def test_with_no_thresholds_at_all_everything_fails() -> None:
    assert not gate([hit("d1", 0.99)], thresholds={}).passed


# --- Distinct sources ----------------------------------------------------------------------------


def test_only_hits_that_are_relevant_themselves_count_as_support() -> None:
    # One strong document and three weak ones: one supporting document, not four.
    hits = [hit("d1", 0.70), hit("d2", 0.20), hit("d3", 0.30), hit("d4", 0.44)]

    verdict = gate(hits, min_sources=2)

    assert not verdict.passed
    assert verdict.detail == "1 supporting document, 2 needed"


def test_two_relevant_documents_meet_two_sources() -> None:
    verdict = gate([hit("d1", 0.70), hit("d2", 0.50)], min_sources=2)

    assert verdict.passed
    assert verdict.detail.endswith("2 supporting documents, 2 needed")


def test_two_chunks_of_one_document_are_one_source() -> None:
    hits = [hit("d1", 0.70, "a"), hit("d1", 0.65, "b")]

    assert not gate(hits, min_sources=2).passed


def test_the_same_text_in_two_documents_is_one_source() -> None:
    # A runbook vendored into two repositories, word for word: one source, not two.
    hits = [hit("openshift", 0.61, "same-text"), hit("prometheus", 0.61, "same-text")]

    verdict = gate(hits, min_sources=2)

    assert not verdict.passed
    assert verdict.detail == "1 supporting document, 2 needed"


def test_a_document_counts_once_even_if_one_of_its_texts_is_also_elsewhere() -> None:
    # d2 holds a copy of d1's chunk and a chunk of its own: two documents support the answer.
    hits = [hit("d1", 0.61, "shared"), hit("d2", 0.61, "shared"), hit("d2", 0.55, "own")]

    assert gate(hits, min_sources=2).passed


# --- What a verdict says -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "hits",
    [[hit("d1", 0.9, SECRET)], [hit("d1", 0.1, SECRET)], [hit("d1", None, SECRET)]],
    ids=["passed", "below", "no-measure"],
)
def test_a_verdict_holds_numbers_never_a_hit_s_text_or_hash(hits: list[Evidence]) -> None:
    verdict = gate(hits)

    assert SECRET not in verdict.detail
    assert "d1" not in verdict.detail


# --- No model without evidence -------------------------------------------------------------------


class Model:
    """Stands in for a model call: notes each one."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        return "an answer"


@pytest.mark.parametrize(
    ("hits", "thresholds"),
    [
        ([], THRESHOLDS),
        ([hit("d1", 0.2)], THRESHOLDS),
        ([hit("d1", None)], THRESHOLDS),
        ([hit("d1", 0.9)], {}),
    ],
    ids=["no-hits", "below", "no-measure", "uncalibrated-model"],
)
async def test_below_the_gate_the_model_is_never_called(
    hits: list[Evidence], thresholds: dict[str, float]
) -> None:
    model = Model()

    outcome = await gated(
        hits, model=SMALL, min_relevance=thresholds, min_sources=1, ask_model=model
    )

    assert model.calls == 0
    assert outcome.status == "insufficient_evidence"
    assert outcome.answer is None
    assert not outcome.verdict.passed


async def test_at_or_above_the_gate_the_model_is_called_once_and_its_answer_kept() -> None:
    model = Model()

    outcome = await gated(
        [hit("d1", 0.45)], model=SMALL, min_relevance=THRESHOLDS, min_sources=1, ask_model=model
    )

    assert model.calls == 1
    assert outcome.status == "answered"
    assert outcome.answer == "an answer"
    assert outcome.verdict.passed
