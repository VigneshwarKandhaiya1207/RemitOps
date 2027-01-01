"""Retrieval and abstention metrics (S2-14a, PRD §8.1). Pure functions over plain values.

- A question's rank: where the first chunk holding its answer appears, from 1; None if none does.
- Hit@k: the share of questions ranked within k (the recall of the answering passage at k).
- MRR: the mean of 1/rank, an unranked question counting 0.
- nDCG@k, binary: each relevant result within k gains 1/log2(rank + 1), divided by the best
  score possible, with every relevant chunk (up to k) leading.
- Abstention: precision is the share of refusals that should have been; recall the share of
  questions that should be refused that were. A share of nothing has no value (None), never 0.
"""

import math
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass


def first_relevant_rank(ranked: Sequence[str], relevant: AbstractSet[str]) -> int | None:
    return next((rank for rank, found in enumerate(ranked, start=1) if found in relevant), None)


def hit_rate(ranks: Sequence[int | None], k: int) -> float:
    _some(ranks)
    return sum(1 for rank in ranks if rank is not None and rank <= k) / len(ranks)


def mean_reciprocal_rank(ranks: Sequence[int | None]) -> float:
    _some(ranks)
    return sum(1 / rank for rank in ranks if rank is not None) / len(ranks)


def ndcg(ranked: Sequence[str], relevant: AbstractSet[str], *, k: int) -> float:
    if not relevant:
        raise ValueError("a question with no relevant chunk cannot be scored")
    gained = sum(
        1 / math.log2(rank + 1)
        for rank, found in enumerate(ranked[:k], start=1)
        if found in relevant
    )
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(len(relevant), k) + 1))
    return gained / ideal


@dataclass(frozen=True)
class AbstentionScores:
    should_abstain: int
    abstained: int
    correct: int  # refused, and should have been
    answerable: int
    answered: int  # answerable, and answered
    precision: float | None
    recall: float | None


def abstention_scores(expected: Sequence[bool], abstained: Sequence[bool]) -> AbstentionScores:
    """expected[i]: question i should be refused; abstained[i]: it was."""
    if len(expected) != len(abstained):
        raise ValueError("the expected and the actual refusals must be the same length")
    should = sum(expected)
    refused = sum(abstained)
    correct = sum(1 for e, a in zip(expected, abstained, strict=True) if e and a)
    answerable = len(expected) - should
    answered = sum(1 for e, a in zip(expected, abstained, strict=True) if not e and not a)
    return AbstentionScores(
        should_abstain=should,
        abstained=refused,
        correct=correct,
        answerable=answerable,
        answered=answered,
        precision=correct / refused if refused else None,
        recall=correct / should if should else None,
    )


def _some(ranks: Sequence[int | None]) -> None:
    if not ranks:
        raise ValueError("no questions to score")
