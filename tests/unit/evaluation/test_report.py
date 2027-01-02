"""The committed report (S2-14a): what a reader needs to trust the numbers and to reproduce them.

It says when it was run (UTC), with which model, chunker version, corpus generation, source
commits and retrieval settings; what the question sets are and who wrote them; each mode's
numbers overall, by source and by style; which questions were not found; and the abstention
scores. A value that cannot be computed is written n/a, never 0.
"""

from datetime import UTC, datetime

from remitops.core.settings import RetrievalSettings
from remitops.evaluation.metrics import abstention_scores
from remitops.evaluation.report import RunInfo, render
from remitops.evaluation.runner import (
    AbstentionOutcome,
    AbstentionReport,
    QuestionResult,
    RetrievalReport,
    Summary,
)

INFO = RunInfo(
    date=datetime(2027, 1, 1, 10, 0, tzinfo=UTC),
    model="text-embedding-3-small",
    dimensions=1536,
    chunker_version="5",
    generation=4,
    commits={"openshift-runbooks": "0123456789abcdef0123456789abcdef01234567"},
    settings=RetrievalSettings(),
    reader="viewer",
)


def summary(count: int, hits: tuple[float, float, float, float], mrr: float) -> Summary:
    return Summary(
        count=count, hit_at=dict(zip((1, 3, 5, 8), hits, strict=True)), mrr=mrr, ndcg=0.7
    )


MISSED = QuestionResult(
    question="Why is etcd slow?", source="openshift-runbooks", style="symptom", rank=None, ndcg=0.0
)
FOUND = QuestionResult(
    question="What is KubePodCrashLooping?",
    source="openshift-runbooks",
    style="name",
    rank=1,
    ndcg=1.0,
)
HYBRID = RetrievalReport(
    mode="hybrid",
    overall=summary(2, (0.5, 0.5, 0.5, 0.5), 0.5),
    by_source={"openshift-runbooks": summary(2, (0.5, 0.5, 0.5, 0.5), 0.5)},
    by_style={"name": summary(1, (1, 1, 1, 1), 1.0), "symptom": summary(1, (0, 0, 0, 0), 0.0)},
    questions=(FOUND, MISSED),
)
ABSTENTION = AbstentionReport(
    scores=abstention_scores([False, True], [False, False]),
    outcomes=(
        AbstentionOutcome("What is KubePodCrashLooping?", False, False, 0.71),
        AbstentionOutcome("How do I reduce Kafka lag?", True, False, 0.52),
    ),
)


def rendered() -> str:
    return render(
        INFO,
        retrieval_description="Written by a model from the runbooks, reviewed by a person.",
        retrieval=[HYBRID],
        abstention_description="Near-domain questions the corpus does not answer.",
        abstention=ABSTENTION,
    )


def test_the_report_says_when_in_utc_and_with_what() -> None:
    text = rendered()

    assert "2027-01-01T10:00:00Z" in text
    assert "text-embedding-3-small" in text
    assert "| Chunker version | 5 |" in text
    assert "| Corpus generation | 4 |" in text
    assert "0123456789abcdef0123456789abcdef01234567" in text
    assert "top_k=8" in text
    assert "weight_vector=1.0" in text
    assert "weight_text=0.5" in text
    assert "weight_text_without_names=0.0" in text  # S2-14e: the text weight without a name


def test_the_report_says_what_the_sets_are_and_who_wrote_them() -> None:
    text = rendered()

    assert "Written by a model from the runbooks, reviewed by a person." in text
    assert "Near-domain questions the corpus does not answer." in text


def test_each_mode_has_a_row_of_numbers_to_three_places() -> None:
    assert "| hybrid | 2 | 0.500 | 0.500 | 0.500 | 0.500 | 0.500 | 0.700 |" in rendered()


def test_the_numbers_are_split_by_source_and_by_style() -> None:
    text = rendered()

    assert "| hybrid | openshift-runbooks | 2 | 0.500 |" in text
    assert "| hybrid | name | 1 | 1.000 |" in text
    assert "| hybrid | symptom | 1 | 0.000 |" in text


def test_only_the_mistakes_are_listed_question_by_question() -> None:
    text = rendered()

    assert "Why is etcd slow?" in text  # not found in the top 8
    assert "How do I reduce Kafka lag?" in text  # answered, though it should have been refused
    assert "What is KubePodCrashLooping?" not in text  # found at 1, and answered: nothing to say


def test_abstention_scores_write_what_cannot_be_computed_as_n_a() -> None:
    text = rendered()

    # One should be refused and was not; nothing was refused, so precision has no value.
    assert "| Precision | n/a |" in text
    assert "| Recall | 0.000 |" in text
    assert "| 0.520 |" in text  # the best similarity of the question wrongly answered
