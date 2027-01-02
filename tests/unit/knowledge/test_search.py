"""Hybrid search without a database (S2-8a): the fusion, the query's model, and what is never sent.

Weighted reciprocal rank fusion: a chunk scores the sum, over the lists it is in, of the list's
weight divided by rrf_k plus its rank there. The search itself, under row-level security, is
tested against Postgres in tests/integration/test_search.py.
"""

import hashlib
from typing import Any

import pytest

from remitops.core.settings import EmbeddingSettings, RetrievalSettings
from remitops.identity.principal import Principal
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.search import (
    Hit,
    SearchError,
    SearchResult,
    fuse,
    query_settings,
    search,
    text_weight,
)
from remitops.knowledge.text_query import text_query
from tests.unit.knowledge.fake_embedders import KEY

RRF = {"rrf_k": 60, "weight_vector": 1.0, "weight_text": 1.0, "top_k": 10}
ACTIVE = RegisteredModel(
    "openai", "text-embedding-3-large", None, 1536, "embeddings_text_embedding_3_large_1536", True
)
USER = Principal(
    subject="sam-subject",
    roles=frozenset({"responder"}),
    teams=frozenset({"storefront"}),
    session_id="not-used",
)


# --- The text list's weight, chosen per question (S2-14e) ------------------------------------

WEIGHTS = RetrievalSettings(weight_text=0.5, weight_text_without_names=0.25)


def test_a_question_with_a_name_weighs_the_text_list_at_weight_text() -> None:
    assert text_weight(text_query("What does KubePodCrashLooping mean?"), WEIGHTS) == 0.5


@pytest.mark.parametrize(
    "question",
    [
        "A node runs so many pods that it is getting slow",
        "Pods asking for dedicated CPUs are rejected",  # a plural is not a name
        "How do I check that kube-proxy is running?",  # hyphenated: not a name either
    ],
)
def test_a_question_without_a_name_weighs_it_at_weight_text_without_names(question: str) -> None:
    # On questions that describe a symptom, the text list found the answer a third of the time
    # and pushed the nearest vectors' answer down (S2-14c).
    assert text_weight(text_query(question), WEIGHTS) == 0.25


def test_a_question_without_a_word_is_not_searched_by_text() -> None:
    assert text_weight(text_query("?!"), WEIGHTS) == 0.0


# --- What the evidence gate is given (S2-9c) ---------------------------------------------------

RUNBOOK_TEXT = "Check the scrape target's endpoint and the network policy in front of it."


def found(document: str, content: str, embedded_hash: str) -> Hit:
    return Hit(
        chunk_id=f"chunk-{document}",
        document_id=document,
        path=f"runbooks/{document}.md",
        title=document,
        ordinal=0,
        heading_path=(document,),
        content=content,
        content_hash=embedded_hash,
        score=0.5,
        vector_rank=1,
        text_rank=None,
        similarity=0.6,
    )


def test_a_copy_under_another_title_gives_the_gate_the_same_text_key() -> None:
    # The embedded text holds the heading, so the copy's embedded hash differs; its text does not.
    result = SearchResult(
        hits=(
            found("original", RUNBOOK_TEXT, "embedded-with-title-a"),
            found("copy", RUNBOOK_TEXT, "embedded-with-title-b"),
        )
    )

    original, copy = result.evidence()

    assert original.text_key == copy.text_key
    assert (original.document_id, copy.document_id) == ("original", "copy")


def test_different_text_gives_different_keys() -> None:
    result = SearchResult(
        hits=(
            found("a", RUNBOOK_TEXT, "same-embedded-hash"),
            found("b", RUNBOOK_TEXT + " Then restart it.", "same-embedded-hash"),
        )
    )

    first, second = result.evidence()

    assert first.text_key != second.text_key


def test_the_text_key_is_a_hash_never_the_text() -> None:
    [evidence] = SearchResult(hits=(found("a", RUNBOOK_TEXT, "h"),)).evidence()

    assert evidence.text_key == hashlib.sha256(RUNBOOK_TEXT.encode()).hexdigest()
    assert RUNBOOK_TEXT not in repr(evidence)


# --- Fusion -----------------------------------------------------------------------------------


def test_a_chunk_in_both_lists_scores_the_sum_of_its_weighted_reciprocal_ranks() -> None:
    fused = fuse(["a", "b"], ["b", "c"], **RRF)

    assert fused == [
        ("b", pytest.approx(1 / 62 + 1 / 61)),
        ("a", pytest.approx(1 / 61)),
        ("c", pytest.approx(1 / 62)),
    ]


def test_each_lists_weight_scales_its_share() -> None:
    fused = fuse(["a"], ["b"], **{**RRF, "weight_vector": 0.5, "weight_text": 2.0})

    assert fused == [("b", pytest.approx(2 / 61)), ("a", pytest.approx(0.5 / 61))]


def test_a_list_weighted_zero_counts_for_nothing_and_adds_no_chunk() -> None:
    fused = fuse(["a", "b"], ["c"], **{**RRF, "weight_text": 0.0})

    assert [chunk for chunk, _ in fused] == ["a", "b"]


def test_equal_scores_go_to_the_nearer_in_meaning() -> None:
    # "z" first by vector and "a" first by text score exactly the same; the nearer in meaning
    # wins, whatever their IDs.
    fused = fuse(["z"], ["a"], **RRF)

    assert [chunk for chunk, _ in fused] == ["z", "a"]


def test_a_tie_never_depends_on_chunk_ids_which_ingestion_makes_at_random() -> None:
    # The first golden question's case: the Meaning is 1st by vector and 2nd by text, the
    # Diagnosis the other way round, so both score 1/61 + 1/62. Whichever ID either chunk gets,
    # the Meaning ranks first.
    for meaning, diagnosis in (("a", "b"), ("b", "a")):
        fused = fuse([meaning, diagnosis], [diagnosis, meaning], **RRF)

        assert [chunk for chunk, _ in fused] == [meaning, diagnosis]


def test_only_the_top_k_are_kept() -> None:
    fused = fuse([str(n) for n in range(20)], [], **{**RRF, "top_k": 3})

    assert [chunk for chunk, _ in fused] == ["0", "1", "2"]


def test_empty_lists_give_nothing() -> None:
    assert fuse([], [], **RRF) == []


# --- The question's model: the registry's active one ------------------------------------------


def test_the_question_is_embedded_with_the_active_model_not_the_configured_one() -> None:
    # The settings name small, as while large is being filled; search reads large's table, so it
    # must embed the question with large.
    configured = EmbeddingSettings(openai_api_key=KEY)

    chosen = query_settings(ACTIVE, configured)

    assert (chosen.model, chosen.dimensions) == ("text-embedding-3-large", 1536)
    assert chosen.revision is None
    assert chosen.openai_api_key == configured.openai_api_key  # the rest stays configured


def test_an_active_model_of_another_provider_than_the_configured_one_is_refused() -> None:
    # The local server serves one model; the key and address for another provider are not
    # configured, so the question cannot be embedded as the table was.
    configured = EmbeddingSettings(
        provider="tei", model="nomic-ai/nomic-embed-text-v1.5", dimensions=768
    )

    with pytest.raises(SearchError, match="openai") as refused:
        query_settings(ACTIVE, configured)

    assert refused.value.temporary is False


# --- What is never sent ------------------------------------------------------------------------


class Unused:
    """An engine or a provider that fails the test if anything uses it."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"{name} was used")


async def call(question: str, capabilities: frozenset[str]) -> Any:
    return await search(
        Unused(),  # type: ignore[arg-type]
        USER,
        question,
        capabilities=capabilities,
        provider_for=Unused(),  # type: ignore[arg-type]
        provider_kind="openai",
        redactor=Unused(),  # type: ignore[arg-type]
        settings=RetrievalSettings(),
    )


async def test_without_runbook_read_nothing_is_searched_or_sent() -> None:
    result = await call("why is the target down", frozenset({"chat.use"}))

    assert result.hits == ()


@pytest.mark.parametrize("question", ["", "   ", "\n\t"])
async def test_a_blank_question_is_not_searched_or_sent(question: str) -> None:
    result = await call(question, frozenset({"runbook.read"}))

    assert result.hits == ()
