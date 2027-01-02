"""The evaluation sets' shape (S2-14a): what a question must say, and the committed sets.

eval/datasets/retrieval.yaml holds questions over the real corpus, each naming its source, its
document and the anchors that answer it, and tagged by style: asked by the alert's or tool's name,
or by the symptom someone sees. eval/datasets/abstention.yaml holds near-domain questions the
corpus does not answer. Both are read as strictly as any other input.

eval/datasets/retrieval-holdout.yaml (S2-14e) is held out: it only confirms a change chosen on
retrieval.yaml, so it shares no question with it, and its runbook sources share no runbook.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from remitops.evaluation.datasets import (
    AbstentionSet,
    RetrievalQuestion,
    RetrievalSet,
    load_abstention_set,
    load_retrieval_set,
)

ROOT = Path(__file__).resolve().parents[3]
DATASETS = ROOT / "eval" / "datasets"
SOURCES = {
    source["name"]
    for source in yaml.safe_load((ROOT / "sources" / "sources.yaml").read_text(encoding="utf-8"))[
        "sources"
    ]
}

VALID: dict[str, Any] = {
    "question": "My pods keep restarting every few minutes",
    "source": "prometheus-operator-runbooks",
    "path": "content/runbooks/kubernetes/KubePodCrashLooping.md",
    "anchors": ["Pod is in CrashLoopBackOff state"],
    "style": "symptom",
}


def test_a_valid_question_is_read() -> None:
    question = RetrievalQuestion.model_validate(VALID)

    assert question.anchors == ("Pod is in CrashLoopBackOff state",)


@pytest.mark.parametrize(
    "changes",
    [
        {"anchors": []},
        {"anchors": ["  "]},
        {"question": ""},
        {"source": ""},
        {"path": ""},
        {"style": "vague"},
        {"rank": 1},
    ],
    ids=["no-anchor", "blank-anchor", "no-question", "no-source", "no-path", "style", "extra"],
)
def test_a_question_missing_what_it_needs_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RetrievalQuestion.model_validate({**VALID, **changes})


def test_a_set_may_not_ask_the_same_question_twice() -> None:
    with pytest.raises(ValidationError, match="asked twice"):
        RetrievalSet.model_validate({"description": "d", "questions": [VALID, VALID]})


def test_an_abstention_set_may_not_ask_the_same_question_twice() -> None:
    with pytest.raises(ValidationError, match="asked twice"):
        AbstentionSet.model_validate({"description": "d", "no_source": ["a?", "a?"]})


# --- The committed sets ----------------------------------------------------------------------


def test_the_retrieval_set_covers_every_real_source_in_both_styles() -> None:
    dataset = load_retrieval_set(DATASETS / "retrieval.yaml")

    assert len(dataset.questions) >= 50
    assert {question.source for question in dataset.questions} == SOURCES
    for source in SOURCES:
        styles = {q.style for q in dataset.questions if q.source == source}
        assert styles == {"name", "symptom"}, source


def test_the_abstention_set_asks_enough_near_domain_questions() -> None:
    dataset = load_abstention_set(DATASETS / "abstention.yaml")

    assert len(dataset.no_source) >= 20


def test_no_question_is_in_both_sets() -> None:
    answerable = {q.question for q in load_retrieval_set(DATASETS / "retrieval.yaml").questions}
    unanswerable = set(load_abstention_set(DATASETS / "abstention.yaml").no_source)

    assert not answerable & unanswerable


# --- The held-out set (S2-14e) ------------------------------------------------------------------

HOLDOUT = DATASETS / "retrieval-holdout.yaml"
# Sources with one runbook per alert: the held-out set asks about runbooks the main set never uses.
# kubernetes-debugging has few documents, so its held-out questions use other sections instead.
RUNBOOK_SOURCES = {"prometheus-operator-runbooks", "openshift-runbooks"}


def test_the_held_out_set_asks_mostly_by_symptom_over_every_real_source() -> None:
    dataset = load_retrieval_set(HOLDOUT)

    assert len(dataset.questions) == 40
    assert {question.source for question in dataset.questions} == SOURCES
    for source in SOURCES:
        styles = [q.style for q in dataset.questions if q.source == source]
        assert styles.count("symptom") == 10, source
        assert "name" in styles, source


def test_the_held_out_set_shares_no_question_with_the_other_sets() -> None:
    held_out = {q.question for q in load_retrieval_set(HOLDOUT).questions}
    main = {q.question for q in load_retrieval_set(DATASETS / "retrieval.yaml").questions}
    unanswerable = set(load_abstention_set(DATASETS / "abstention.yaml").no_source)

    assert not held_out & main
    assert not held_out & unanswerable


def test_the_held_out_set_asks_about_runbooks_the_main_set_never_uses() -> None:
    def runbooks(path: Path) -> set[tuple[str, str]]:
        return {
            (q.source, q.path)
            for q in load_retrieval_set(path).questions
            if q.source in RUNBOOK_SOURCES
        }

    assert not runbooks(HOLDOUT) & runbooks(DATASETS / "retrieval.yaml")
