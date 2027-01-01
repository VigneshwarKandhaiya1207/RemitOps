"""Anchors: how a question names its answer so that the label survives re-chunking (S2-14a).

A question names its document and quotes one or more exact sentences from the passage that
answers it. The relevant chunks are those of that document holding an anchor, found afresh on
every run, so a chunker with other limits (S2-14b) is scored with the same labels. Whitespace is
compared collapsed, because a chunk keeps the source's line breaks. An anchor found in no chunk
stops the run: a wrong label must never score as a miss.
"""

import re

import pytest

from remitops.evaluation.anchors import ChunkText, UnresolvedAnchor, normalized, relevant_chunks
from remitops.evaluation.datasets import RetrievalQuestion

CHUNKS = (
    ChunkText(
        "c1",
        "## Meaning\n\nA node has not reported its status to the control plane for\n"
        "more than five minutes.",
    ),
    ChunkText("c2", "## Diagnosis\n\nRead the kubelet logs:\n\n```shell\noc adm node-logs\n```"),
    ChunkText("c3", "## Mitigation\n\nApprove the pending certificate."),
)


def asking(*anchors: str) -> RetrievalQuestion:
    return RetrievalQuestion(
        question="What does an unreachable node mean?",
        source="openshift-runbooks",
        path="alerts/node/NodeNotReady.md",
        anchors=anchors,
        style="symptom",
    )


def test_whitespace_is_compared_collapsed() -> None:
    assert normalized("a  node\n has\tnot ") == "a node has not"


def test_the_relevant_chunks_are_those_holding_an_anchor_across_a_line_break() -> None:
    found = relevant_chunks(asking("for more than five minutes"), CHUNKS)

    assert found == frozenset({"c1"})


def test_each_anchor_adds_the_chunks_holding_it() -> None:
    found = relevant_chunks(asking("five minutes", "oc adm node-logs"), CHUNKS)

    assert found == frozenset({"c1", "c2"})


def test_an_anchor_in_no_chunk_stops_the_run_naming_the_question_and_the_anchor() -> None:
    unanswered = r"What does an unreachable node mean\?.*ten minutes"
    with pytest.raises(UnresolvedAnchor, match=unanswered):
        relevant_chunks(asking("five minutes", "ten minutes"), CHUNKS)


def test_a_document_with_no_chunks_stops_the_run() -> None:
    with pytest.raises(UnresolvedAnchor, match=re.escape("alerts/node/NodeNotReady.md")):
        relevant_chunks(asking("five minutes"), ())


def test_an_anchor_is_matched_exactly_not_by_its_words() -> None:
    # Case and punctuation count: an anchor is a quotation.
    with pytest.raises(UnresolvedAnchor):
        relevant_chunks(asking("Approve The Pending Certificate"), CHUNKS)
