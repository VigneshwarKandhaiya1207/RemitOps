"""Retrieval and abstention metrics (S2-14a, PRD §8.1), on examples worked out by hand.

A question's rank is where the first chunk holding its answer appears in the results, from 1;
None when none of the results holds it. Hit@k is the share of questions ranked within k; MRR the
mean of 1/rank, 0 for an unranked question. nDCG@k gives each relevant result 1/log2(rank + 1),
divided by the best score possible with that many relevant chunks.
"""

import math

import pytest

from remitops.evaluation.metrics import (
    abstention_scores,
    first_relevant_rank,
    hit_rate,
    mean_reciprocal_rank,
    ndcg,
)

RELEVANT = frozenset({"b", "d"})


@pytest.mark.parametrize(
    ("ranked", "expected"),
    [
        (["b", "a", "c"], 1),
        (["a", "c", "d", "b"], 3),
        (["a", "c", "e"], None),
        ([], None),
    ],
)
def test_the_rank_is_where_the_first_relevant_result_appears(
    ranked: list[str], expected: int | None
) -> None:
    assert first_relevant_rank(ranked, RELEVANT) == expected


def test_hit_rate_is_the_share_of_questions_ranked_within_k() -> None:
    ranks = [1, 3, None, 6]

    assert hit_rate(ranks, 1) == 0.25
    assert hit_rate(ranks, 3) == 0.5
    assert hit_rate(ranks, 5) == 0.5
    assert hit_rate(ranks, 8) == 0.75


def test_mrr_counts_an_unranked_question_as_zero() -> None:
    # (1/1 + 1/4 + 0) / 3
    assert mean_reciprocal_rank([1, 4, None]) == pytest.approx(1.25 / 3)


@pytest.mark.parametrize("metric", [lambda r: hit_rate(r, 1), mean_reciprocal_rank])
def test_no_questions_is_refused_rather_than_scored(metric: object) -> None:
    with pytest.raises(ValueError, match="no questions"):
        metric([])  # type: ignore[operator]


def test_ndcg_is_one_when_every_relevant_chunk_leads() -> None:
    assert ndcg(["b", "d", "a"], RELEVANT, k=3) == 1.0


def test_ndcg_discounts_a_relevant_chunk_by_its_rank() -> None:
    # Relevant at ranks 2 and 3; the best possible puts them at 1 and 2.
    dcg = 1 / math.log2(3) + 1 / math.log2(4)
    ideal = 1 / math.log2(2) + 1 / math.log2(3)

    assert ndcg(["a", "b", "d"], RELEVANT, k=3) == pytest.approx(dcg / ideal)


def test_ndcg_looks_no_further_than_k() -> None:
    dcg = 1 / math.log2(3)  # only "b", at rank 2, is within k=2
    ideal = 1 / math.log2(2) + 1 / math.log2(3)

    assert ndcg(["a", "b", "d"], RELEVANT, k=2) == pytest.approx(dcg / ideal)


def test_ndcg_is_zero_when_nothing_relevant_is_found() -> None:
    assert ndcg(["a", "c"], RELEVANT, k=3) == 0.0


def test_ndcg_needs_at_least_one_relevant_chunk() -> None:
    with pytest.raises(ValueError, match="no relevant chunk"):
        ndcg(["a"], frozenset(), k=3)


# --- Abstention ------------------------------------------------------------------------------


def test_abstention_precision_and_recall() -> None:
    # Four should be refused, of which three were; one answerable question was refused too.
    expected = [True, True, True, True, False, False]
    abstained = [True, True, True, False, True, False]

    scores = abstention_scores(expected, abstained)

    assert (scores.should_abstain, scores.abstained, scores.correct) == (4, 4, 3)
    assert scores.precision == 0.75  # of the refusals, the share that should have been
    assert scores.recall == 0.75  # of those that should be refused, the share that were
    assert scores.answered == 1  # answerable questions answered
    assert scores.answerable == 2


def test_no_refusal_at_all_has_no_precision_rather_than_a_made_up_one() -> None:
    scores = abstention_scores([True, False], [False, False])

    assert scores.precision is None
    assert scores.recall == 0.0


def test_nothing_that_should_be_refused_has_no_recall() -> None:
    scores = abstention_scores([False, False], [False, True])

    assert scores.recall is None
    assert scores.precision == 0.0


def test_the_two_lists_must_pair_up() -> None:
    with pytest.raises(ValueError, match="same length"):
        abstention_scores([True], [True, False])
