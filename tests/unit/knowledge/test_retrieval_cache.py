"""The retrieval cache's key and value (S2-11, ADR-0006).

A key holds everything a cached ranking depends on: the corpus generation, the active model's
registry ID, the settings that rank, who is asking (policy version, subject, roles, teams) and
the question as searched. A value holds chunk IDs and how each ranked, never a chunk's text, a
path, a title or the question. A value that does not parse as this format is not a result.
"""

import json
import re
from dataclasses import replace
from typing import Any

import pytest

from remitops.core.settings import RetrievalSettings
from remitops.identity.principal import Principal
from remitops.knowledge.retrieval_cache import FORMAT, Cached, CachedHit, key, normalized
from remitops.knowledge.search import Hit, SearchResult

QUESTION = "Prometheus says a scrape target is down"
SAM = Principal(
    subject="sam-subject",
    roles=frozenset({"responder"}),
    teams=frozenset({"storefront"}),
    session_id="not-used",
)
BASE: dict[str, Any] = {
    "generation": 7,
    "model_id": "6f1c1d3e-0000-4000-8000-000000000001",
    "settings": RetrievalSettings(),
    "user": SAM,
    "policy_version": "2026-12-01.1",
    "question": QUESTION,
}


def key_with(**changes: Any) -> str:
    return key(**{**BASE, **changes})


# --- Every part the ranking depends on changes the key --------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": 8},
        {"model_id": "6f1c1d3e-0000-4000-8000-000000000002"},
        {"settings": RetrievalSettings(top_k=5)},
        {"settings": RetrievalSettings(k_candidates=40)},
        {"settings": RetrievalSettings(rrf_k=30)},
        {"settings": RetrievalSettings(weight_vector=2.0)},
        {"settings": RetrievalSettings(weight_text=1.0)},
        {"settings": RetrievalSettings(weight_text_without_names=0.25)},
        {"policy_version": "2026-12-01.2"},
        {"user": replace(SAM, subject="sam-twin-subject")},  # same roles and teams (decision 3)
        {"user": replace(SAM, roles=frozenset({"responder", "service_owner"}))},
        {"user": replace(SAM, teams=frozenset({"storefront", "payments"}))},
        {"question": "Prometheus says a scrape target is up"},
        {"question": "prometheus says a scrape target is down"},  # case is kept: vectors differ
    ],
    ids=[
        "generation",
        "model",
        "top_k",
        "k_candidates",
        "rrf_k",
        "weight_vector",
        "weight_text",
        "weight_text_without_names",
        "policy",
        "subject",
        "roles",
        "teams",
        "question",
        "case",
    ],
)
def test_each_part_the_ranking_depends_on_changes_the_key(changes: dict[str, Any]) -> None:
    assert key_with(**changes) != key_with()


@pytest.mark.parametrize(
    "changes",
    [
        # The evidence gate is never cached: it weighs the hits on every request, so a new
        # threshold takes effect at once without throwing the cache away.
        {"settings": RetrievalSettings(min_relevance={"text-embedding-3-small": 0.6})},
        {"settings": RetrievalSettings(min_sources=2)},
        {"settings": RetrievalSettings(statement_timeout_ms=5000)},
        {"question": f"  {QUESTION} "},
        {"question": QUESTION.replace(" ", " \n\t ")},
        {"user": replace(SAM, session_id="another-session")},
    ],
    ids=[
        "min_relevance",
        "min_sources",
        "statement_timeout",
        "outer-space",
        "inner-space",
        "session",
    ],
)
def test_what_the_ranking_does_not_depend_on_leaves_the_key_alone(changes: dict[str, Any]) -> None:
    assert key_with(**changes) == key_with()


def test_spaces_are_trimmed_and_collapsed_and_nothing_else_changes() -> None:
    assert normalized("  Pod\t is \n CrashLoopBackOff  ") == "Pod is CrashLoopBackOff"


def test_the_key_names_its_format_and_holds_no_word_of_the_question_or_the_user() -> None:
    made = key_with()

    prefix, version, generation, model, *hashed = made.split(":")
    assert (prefix, version, generation, model) == (
        "ret",
        f"v{FORMAT}",
        "7",
        "6f1c1d3e-0000-4000-8000-000000000001",
    )
    # The settings, who is asking and the question: each a SHA-256, so no word of any of them.
    assert len(hashed) == 3
    assert all(re.fullmatch(r"[0-9a-f]{64}", part) for part in hashed)


# --- The value: IDs and ranks, nothing else -------------------------------------------------------


def hit(chunk: str, **changes: Any) -> Hit:
    fields: dict[str, Any] = {
        "chunk_id": chunk,
        "document_id": "d-" + chunk,
        "path": "runbooks/alerts/TargetDown.md",
        "title": "TargetDown",
        "ordinal": 2,
        "heading_path": ("TargetDown", "Mitigation"),
        "content": "kubectl -n monitoring get pods",
        "content_hash": "1f" * 32,
        "score": 0.0325,
        "vector_rank": 1,
        "text_rank": 2,
        "similarity": 0.6597,
    }
    return Hit(**{**fields, **changes})


RESULT = SearchResult(
    hits=(hit("c1"), hit("c2", score=0.0161, vector_rank=None, text_rank=1, similarity=None)),
    model="text-embedding-3-small",
    dimensions=1536,
    best_similarity=0.6597,
    vector_candidates=50,
    text_candidates=12,
)


def test_a_value_keeps_each_hits_id_and_how_it_ranked_and_comes_back_the_same() -> None:
    cached = Cached.of(RESULT)

    assert cached == Cached(
        hits=(
            CachedHit("c1", score=0.0325, vector_rank=1, text_rank=2, similarity=0.6597),
            CachedHit("c2", score=0.0161, vector_rank=None, text_rank=1, similarity=None),
        ),
        best_similarity=0.6597,
        vector_candidates=50,
        text_candidates=12,
    )
    assert Cached.decode(cached.encode()) == cached


def test_a_value_holds_no_text_path_title_or_hash_of_a_chunk() -> None:
    stored = Cached.of(RESULT).encode().decode()

    for hidden in ("kubectl", "TargetDown", "runbooks/", "Mitigation", "1f1f", "d-c1"):
        assert hidden not in stored, hidden
    assert set(json.loads(stored)) == {
        "format",
        "hits",
        "best_similarity",
        "vector_candidates",
        "text_candidates",
    }


def test_no_hits_is_a_result_worth_keeping() -> None:
    cached = Cached.of(SearchResult(hits=(), model="text-embedding-3-small", dimensions=1536))

    assert Cached.decode(cached.encode()) == cached


def good() -> dict[str, Any]:
    return dict(json.loads(Cached.of(RESULT).encode()))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[]",
        json.dumps({**good(), "format": FORMAT + 1}).encode(),
        json.dumps({k: v for k, v in good().items() if k != "hits"}).encode(),
        json.dumps({**good(), "hits": [{"chunk_id": "c1"}]}).encode(),
        json.dumps({**good(), "hits": [{**good()["hits"][0], "score": "high"}]}).encode(),
        json.dumps({**good(), "hits": [{**good()["hits"][0], "content": "kubectl"}]}).encode(),
        json.dumps({**good(), "vector_candidates": -1}).encode(),
    ],
    ids=[
        "empty",
        "not-json",
        "not-an-object",
        "another-format",
        "no-hits",
        "a-hit-missing-fields",
        "a-score-not-a-number",
        "a-field-not-in-the-format",
        "a-negative-count",
    ],
)
def test_a_value_that_is_not_this_format_is_not_a_result(raw: bytes) -> None:
    assert Cached.decode(raw) is None
