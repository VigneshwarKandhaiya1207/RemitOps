"""Embedding providers (ADR-0008), against fakes that answer as each API documents.

A provider gives exactly one vector per text, in order, each of the length it states, or it
raises; it never stores or returns a shortened vector. An input over the model's limit is
embedded not at all: its place holds None, and the other texts of its batch are still embedded.
Whether trying again may help is decided in code from the status, as the GitHub fetcher does.
"""

import json
import math
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from remitops.core.settings import EmbeddingSettings, KnowledgeSettings
from remitops.knowledge.embeddings import EmbeddingError, check_fits, open_provider
from tests.unit.knowledge.fake_embedders import (
    KEY,
    NOMIC,
    NOMIC_SHA,
    OPENAI,
    TEI,
    FakeOpenAI,
    FakeTEI,
    vector,
)

DOCUMENT = "search_document: "
QUERY = "search_query: "


def tei(**changes: Any) -> EmbeddingSettings:
    fields = {"provider": "tei", "model": NOMIC, "dimensions": 768, **changes}
    return EmbeddingSettings.model_validate(fields)


def openai(**changes: Any) -> EmbeddingSettings:
    fields = {
        "provider": "openai",
        "model": "text-embedding-3-small",
        "dimensions": 1536,
        "openai_api_key": KEY,
        **changes,
    }
    return EmbeddingSettings.model_validate(fields)


def answer(status: int, body: Any = None) -> Callable[[httpx2.Request], httpx2.Response]:
    return lambda _: httpx2.Response(status, content=json.dumps(body or {}).encode())


# --- Text Embeddings Inference (the default) ---------------------------------------------------


async def test_the_local_provider_states_its_model_revision_and_limits_from_the_server() -> None:
    async with FakeTEI(max_input_length=8192).client() as http:
        provider = await open_provider(tei(), http)

    assert (provider.model, provider.revision) == (NOMIC, NOMIC_SHA)
    assert (provider.dimensions, provider.max_input_tokens) == (768, 8192)


async def test_a_server_running_another_model_is_refused() -> None:
    with pytest.raises(EmbeddingError, match=r"serves BAAI/bge-small-en-v1\.5") as refused:
        async with FakeTEI(model="BAAI/bge-small-en-v1.5").client() as http:
            await open_provider(tei(), http)

    assert refused.value.temporary is False


async def test_a_pinned_revision_must_be_the_one_served() -> None:
    with pytest.raises(EmbeddingError, match="revision"):
        async with FakeTEI().client() as http:
            await open_provider(tei(revision="0" * 40), http)

    async with FakeTEI().client() as http:
        assert (await open_provider(tei(revision=NOMIC_SHA), http)).revision == NOMIC_SHA


@pytest.mark.parametrize("pooling", ["cls", "splade", "last_token"])
async def test_a_server_pooling_otherwise_than_the_model_was_trained_is_refused(
    pooling: str,
) -> None:
    # The server picks CLS pooling when it cannot download the model's own pooling file, and
    # says so only in its log: the vectors would come back the right length and wrong.
    with pytest.raises(EmbeddingError, match=f"pools by {pooling}, not mean") as refused:
        async with FakeTEI(pooling=pooling).client() as http:
            await open_provider(tei(), http)

    assert refused.value.temporary is False


async def test_a_model_whose_pooling_and_prefixes_are_not_known_here_is_refused() -> None:
    with pytest.raises(EmbeddingError, match="BAAI/bge-m3 is not a model this code knows"):
        async with FakeTEI(model="BAAI/bge-m3").client() as http:
            await open_provider(tei(model="BAAI/bge-m3", dimensions=1024), http)


@pytest.mark.parametrize(("purpose", "prefix"), [("document", DOCUMENT), ("query", QUERY)])
async def test_texts_are_prefixed_as_the_model_requires(purpose: Any, prefix: str) -> None:
    fake = FakeTEI()
    async with fake.client() as http:
        provider = await open_provider(tei(), http)
        vectors = await provider.embed(["Restart the pod.", "Check the node."], purpose)

    assert fake.embedded() == [[f"{prefix}Restart the pod.", f"{prefix}Check the node."]]
    assert vectors == [
        tuple(vector(f"{prefix}Restart the pod.", 768)),
        tuple(vector(f"{prefix}Check the node.", 768)),
    ]


async def test_every_request_asks_for_no_truncation() -> None:
    fake = FakeTEI()
    async with fake.client() as http:
        await (await open_provider(tei(), http)).embed(["text"], "document")

    (request,) = [r for r in fake.requests if r.url.path == "/embed"]
    assert json.loads(request.content)["truncate"] is False


async def test_texts_are_sent_in_batches_and_come_back_in_order() -> None:
    fake = FakeTEI()
    texts = [f"chunk {n}" for n in range(5)]
    async with fake.client() as http:
        vectors = await (await open_provider(tei(batch_size=2), http)).embed(texts, "document")

    assert [len(batch) for batch in fake.embedded()] == [2, 2, 1]
    assert vectors == [tuple(vector(f"{DOCUMENT}{text}", 768)) for text in texts]


async def test_the_batch_is_never_larger_than_the_server_takes() -> None:
    fake = FakeTEI(max_client_batch_size=3)
    async with fake.client() as http:
        await (await open_provider(tei(batch_size=32), http)).embed(["a"] * 7, "document")

    assert [len(batch) for batch in fake.embedded()] == [3, 3, 1]


async def test_an_input_over_the_limit_is_not_embedded_and_the_rest_are() -> None:
    # The server refuses the whole batch (413), so the texts are sent again one by one: the one
    # over the limit gets None, never a vector of part of it.
    fake = FakeTEI(max_input_length=40)
    texts = ["short one", "x" * 60, "short two"]
    async with fake.client() as http:
        vectors = await (await open_provider(tei(), http)).embed(texts, "document")

    assert vectors[1] is None
    assert vectors[0] == tuple(vector(f"{DOCUMENT}short one", 768))
    assert vectors[2] == tuple(vector(f"{DOCUMENT}short two", 768))
    assert fake.embedded()[1:] == [[f"{DOCUMENT}{text}"] for text in texts]


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ([[0.1] * 768], "1 vectors for 2 texts"),
        ([[0.1] * 768, [0.1] * 767], "767 numbers, not 768"),
        ([[0.1] * 768, [math.nan] * 768], "not a finite number"),
        ({"error": "unexpected"}, "not a list"),
    ],
    ids=["too-few", "too-short", "not-finite", "not-a-list"],
)
async def test_an_answer_of_the_wrong_shape_is_refused(body: Any, problem: str) -> None:
    fake = FakeTEI(replies={"/embed": answer(200, body)})

    with pytest.raises(EmbeddingError, match=problem) as refused:
        async with fake.client() as http:
            await (await open_provider(tei(), http)).embed(["a", "b"], "document")

    assert refused.value.temporary is False


@pytest.mark.parametrize(
    ("status", "temporary"),
    [(429, True), (500, True), (502, True), (503, True), (504, True), (400, False), (422, False)],
)
async def test_failures_say_whether_trying_again_may_help(status: int, temporary: bool) -> None:
    fake = FakeTEI(replies={"/embed": answer(status, {"error": "x", "error_type": "Backend"})})

    with pytest.raises(EmbeddingError, match=str(status)) as failed:
        async with fake.client() as http:
            await (await open_provider(tei(), http)).embed(["a"], "document")

    assert failed.value.temporary is temporary


async def test_a_timeout_or_lost_connection_may_be_tried_again() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    with pytest.raises(EmbeddingError) as failed:
        async with FakeTEI(replies={"/embed": timeout}).client() as http:
            await (await open_provider(tei(), http)).embed(["a"], "document")

    assert failed.value.temporary is True


async def test_a_redirect_is_never_followed() -> None:
    fake = FakeTEI(replies={"/embed": lambda _: httpx2.Response(302, headers={"location": "/x"})})

    with pytest.raises(EmbeddingError, match="302"):
        async with fake.client() as http:
            await (await open_provider(tei(), http)).embed(["a"], "document")

    assert [r.url.path for r in fake.requests] == ["/info", "/embed"]


async def test_an_empty_text_is_a_mistake_in_the_caller() -> None:
    async with FakeTEI().client() as http:
        provider = await open_provider(tei(), http)
        with pytest.raises(ValueError, match="empty"):
            await provider.embed(["a", "  "], "document")


async def test_nothing_to_embed_sends_nothing() -> None:
    fake = FakeTEI()
    async with fake.client() as http:
        assert await (await open_provider(tei(), http)).embed([], "document") == []

    assert fake.embedded() == []


# --- OpenAI ------------------------------------------------------------------------------------


async def test_openai_is_sent_the_key_model_and_float_format_and_sorted_by_index() -> None:
    fake = FakeOpenAI(shuffle=True)
    texts = [f"chunk {n}" for n in range(4)]
    async with fake.client() as http:
        provider = await open_provider(openai(), http)
        vectors = await provider.embed(texts, "document")

    assert (provider.model, provider.dimensions, provider.max_input_tokens) == (
        "text-embedding-3-small",
        1536,
        8192,
    )
    assert provider.revision is None  # OpenAI publishes no revision of a model
    (request,) = fake.requests
    assert str(request.url) == f"{OPENAI}/embeddings"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {
        "model": "text-embedding-3-small",
        "input": texts,  # no prefix: the same text for documents and questions
        "encoding_format": "float",
    }
    assert vectors == [tuple(vector(text, 1536)) for text in texts]


async def test_openai_is_asked_for_fewer_dimensions_only_when_set_below_the_models() -> None:
    fake = FakeOpenAI()
    async with fake.client() as http:
        settings = openai(model="text-embedding-3-large", dimensions=1024)
        provider = await open_provider(settings, http)
        vectors = await provider.embed(["a"], "query")

    assert fake.bodies()[0]["dimensions"] == 1024
    assert len(vectors[0] or ()) == 1024


@pytest.mark.parametrize(
    "data",
    [
        [{"index": 0, "embedding": [0.1] * 1536}],
        [{"index": 0, "embedding": [0.1] * 1536}, {"index": 0, "embedding": [0.1] * 1536}],
        [{"index": 0, "embedding": [0.1] * 1536}, {"index": 2, "embedding": [0.1] * 1536}],
    ],
    ids=["missing", "repeated", "out-of-range"],
)
async def test_openai_data_that_does_not_cover_every_text_once_is_refused(
    data: list[dict[str, Any]],
) -> None:
    fake = FakeOpenAI(replies={"/v1/embeddings": answer(200, {"data": data})})

    with pytest.raises(EmbeddingError, match="index"):
        async with fake.client() as http:
            await (await open_provider(openai(), http)).embed(["a", "b"], "document")


@pytest.mark.parametrize(
    ("status", "temporary"), [(429, True), (500, True), (503, True), (400, False), (401, False)]
)
async def test_openai_failures_say_whether_trying_again_may_help(
    status: int, temporary: bool
) -> None:
    body = {"error": {"message": f"key {KEY} refused", "type": "x"}}
    fake = FakeOpenAI(replies={"/v1/embeddings": answer(status, body)})

    with pytest.raises(EmbeddingError) as failed:
        async with fake.client() as http:
            await (await open_provider(openai(), http)).embed(["a"], "document")

    assert failed.value.temporary is temporary
    assert KEY not in str(failed.value)  # neither the key nor the provider's words


async def test_openai_without_a_key_is_refused_before_any_request() -> None:
    fake = FakeOpenAI()

    with pytest.raises(RuntimeError, match="REMITOPS_EMBEDDINGS__OPENAI_API_KEY"):
        async with fake.client() as http:
            await open_provider(openai(openai_api_key=None), http)

    assert fake.requests == []


async def test_openai_texts_are_sent_in_batches() -> None:
    fake = FakeOpenAI()
    async with fake.client() as http:
        await (await open_provider(openai(batch_size=3), http)).embed(["a"] * 7, "document")

    assert [len(body["input"]) for body in fake.bodies()] == [3, 3, 1]


# --- Whole or not at all: the model must hold the largest chunk --------------------------------


@pytest.mark.parametrize(
    ("max_input_tokens", "knowledge", "fits"),
    [
        (8192, KnowledgeSettings(), True),  # 3 x (1,500 + 500) + 32 = 6,032
        (6032, KnowledgeSettings(), True),
        (6031, KnowledgeSettings(), False),
        (512, KnowledgeSettings(), False),  # all-MiniLM-L6-v2, bge-small-en-v1.5
        (8192, KnowledgeSettings(chunk_code_max_tokens=2300), False),  # 8,432
    ],
    ids=["nomic", "exactly", "one-short", "small-model", "higher-ceiling"],
)
def test_the_model_must_hold_the_largest_chunk_the_chunker_can_make(
    max_input_tokens: int, knowledge: KnowledgeSettings, fits: bool
) -> None:
    # The chunker's estimate is one token per three bytes, and no tokenizer makes more than one
    # token of a byte, so three times the estimate bounds the real count: the code ceiling, plus
    # a target's worth for the heading path, lead-in and output, plus the prefix and the
    # tokenizer's own markers.
    if fits:
        check_fits(max_input_tokens, knowledge)
    else:
        with pytest.raises(EmbeddingError, match="chunk_code_max_tokens") as refused:
            check_fits(max_input_tokens, knowledge)
        assert refused.value.temporary is False


# --- Where the providers' addresses come from --------------------------------------------------


async def test_the_local_server_is_reached_at_its_configured_address() -> None:
    fake = FakeTEI()
    async with fake.client() as http:
        await (await open_provider(tei(tei_url="http://embedder:8080"), http)).embed(["a"], "query")

    assert {str(r.url).rsplit("/", 1)[0] for r in fake.requests} == {"http://embedder:8080"}
    assert TEI == tei().tei_url
