"""Guardrails: checks in code that a model can neither see nor talk its way past.

Each is a pure function returning a GuardrailResult(rule_id, passed, detail). The detail holds
numbers and names of settings only, never text from a hit or a question, so it can be logged,
returned and audited as it is.

EV-GATE (S2-9, GRD-3), the evidence gate:

    verdict = evidence_gate(result.evidence(), model=result.model,
                            min_relevance=settings.min_relevance, min_sources=settings.min_sources)

It passes only when both hold:

1. Relevance: the best cosine similarity among the hits reaches the active model's threshold.
   Similarity, not the fused score: fusion ranks, so its top score is the same whether the
   question is answered or not. A model without a calibrated threshold fails: another model's
   similarities are on another scale.
2. Support: at least min_sources distinct documents among the hits that reach the threshold
   themselves. A document counts once however many of its chunks are hits, and text found word
   for word in several documents (a runbook vendored into two repositories) counts once: a copy
   corroborates nothing. Text is compared by its key, a hash of the runbook text alone, so a copy
   published under another title counts once too (S2-9c); a copy that differs by a word does not.

It fails closed: with no hits, or no similarity to weigh (the vector list off), it fails.

gated() is how code reaches a model with evidence: it weighs the evidence itself and calls the
model only when the gate passes. Below it the status is insufficient_evidence and no model call
is made. It takes the evidence, not a verdict, so no caller can hand it a verdict of its own.
"""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

EVIDENCE_GATE = "EV-GATE"


@dataclass(frozen=True)
class GuardrailResult:
    rule_id: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class Evidence:
    """One hit as the gate weighs it."""

    document_id: str
    # A hash of the runbook text alone, without the heading embedded with it: identical text under
    # any title, identical key (S2-9c). Never the text itself.
    text_key: str
    similarity: float | None  # cosine similarity to the question; None: found by text only


def evidence_gate(
    evidence: Sequence[Evidence],
    *,
    model: str | None,
    min_relevance: Mapping[str, float],
    min_sources: int,
) -> GuardrailResult:
    def refused(detail: str) -> GuardrailResult:
        return GuardrailResult(EVIDENCE_GATE, False, detail)

    if not evidence:
        return refused("no evidence")
    measured = [hit for hit in evidence if hit.similarity is not None]
    if not measured:
        return refused("no relevance measure")
    threshold = min_relevance.get(model) if model is not None else None
    if threshold is None:
        return refused(f"no relevance threshold for {model}")
    best = max(hit.similarity for hit in measured if hit.similarity is not None)
    if best < threshold:
        return refused(f"best similarity {best:.4f} is below {threshold:.4f} for {model}")
    supporting = _distinct_documents(
        hit for hit in measured if hit.similarity is not None and hit.similarity >= threshold
    )
    plural = "" if supporting == 1 else "s"
    found = f"{supporting} supporting document{plural}, {min_sources} needed"
    if supporting < min_sources:
        return refused(found)
    relevant = f"best similarity {best:.4f} meets {threshold:.4f} for {model}"
    return GuardrailResult(EVIDENCE_GATE, True, f"{relevant}; {found}")


def _distinct_documents(hits: Iterable[Evidence]) -> int:
    """Documents counted once each, and a text found in several documents credited to one only.

    Each text is credited to the first document it is seen in; a document counts when at least
    one of its texts is credited to it.
    """
    credited: dict[str, str] = {}
    for hit in hits:
        credited.setdefault(hit.text_key, hit.document_id)
    return len(set(credited.values()))


@dataclass(frozen=True)
class Gated[T]:
    status: Literal["answered", "insufficient_evidence"]
    verdict: GuardrailResult
    answer: T | None


async def gated[T](
    evidence: Sequence[Evidence],
    *,
    model: str | None,
    min_relevance: Mapping[str, float],
    min_sources: int,
    ask_model: Callable[[], Awaitable[T]],
) -> Gated[T]:
    verdict = evidence_gate(
        evidence, model=model, min_relevance=min_relevance, min_sources=min_sources
    )
    if not verdict.passed:
        return Gated("insufficient_evidence", verdict, None)
    return Gated("answered", verdict, await ask_model())
