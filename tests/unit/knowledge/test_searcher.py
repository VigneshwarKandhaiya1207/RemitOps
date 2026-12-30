"""QueryProviders: the provider that embeds a question, always for the registry's active model.

The API opens one per model, the first time that model is active, and keeps it: a switch takes
effect at the next search, with no restart, and no provider is opened per question.
"""

import asyncio
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from remitops.core.settings import EmbeddingSettings
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.embeddings import EmbeddingError
from remitops.knowledge.search import SearchError
from remitops.knowledge.searcher import QueryProviders
from tests.unit.knowledge.fake_embedders import KEY

SMALL = RegisteredModel(
    "openai", "text-embedding-3-small", None, 1536, "embeddings_text_embedding_3_small", True
)
LARGE = RegisteredModel(
    "openai", "text-embedding-3-large", None, 1536, "embeddings_text_embedding_3_large_1536", True
)
NOMIC = RegisteredModel(
    "tei", "nomic-ai/nomic-embed-text-v1.5", "abc", 768, "embeddings_nomic", True
)
CONFIGURED = EmbeddingSettings(provider="openai", openai_api_key=SecretStr(KEY))


class Opener:
    """Stands in for open_provider: notes the settings of every provider it opens."""

    def __init__(self) -> None:
        self.opened: list[EmbeddingSettings] = []
        self.failure: EmbeddingError | None = None

    async def __call__(self, settings: EmbeddingSettings, http: httpx2.AsyncClient) -> Any:
        self.opened.append(settings)
        if self.failure is not None:
            raise self.failure
        await asyncio.sleep(0)  # lets a second caller in, as a real open (TEI's /info) would
        return object()


@pytest.fixture
def opener() -> Opener:
    return Opener()


@pytest.fixture
async def providers(opener: Opener) -> Any:
    async with httpx2.AsyncClient() as http:
        yield QueryProviders(CONFIGURED, http, opener=opener)


async def test_the_provider_is_opened_for_the_active_model_with_the_configured_key(
    providers: QueryProviders, opener: Opener
) -> None:
    await providers(LARGE)

    [opened] = opener.opened
    assert (opened.model, opened.revision, opened.dimensions) == (
        LARGE.model,
        LARGE.revision,
        LARGE.dimensions,
    )
    assert opened.openai_api_key == CONFIGURED.openai_api_key
    assert providers.kind == "openai"


async def test_a_model_s_provider_is_opened_once_and_reused(
    providers: QueryProviders, opener: Opener
) -> None:
    first = await providers(SMALL)
    second = await providers(SMALL)

    assert first is second
    assert len(opener.opened) == 1


async def test_after_a_switch_the_next_search_gets_the_new_model_s_provider(
    providers: QueryProviders, opener: Opener
) -> None:
    small = await providers(SMALL)
    large = await providers(LARGE)
    back = await providers(SMALL)  # a switch back reuses what is open

    assert large is not small
    assert back is small
    assert [settings.model for settings in opener.opened] == [
        "text-embedding-3-small",
        "text-embedding-3-large",
    ]


async def test_simultaneous_first_searches_open_one_provider(
    providers: QueryProviders, opener: Opener
) -> None:
    results = await asyncio.gather(*(providers(SMALL) for _ in range(5)))

    assert len(opener.opened) == 1
    assert all(result is results[0] for result in results)


async def test_an_active_model_of_another_provider_is_refused_before_anything_is_opened(
    providers: QueryProviders, opener: Opener
) -> None:
    with pytest.raises(SearchError, match="tei") as raised:
        await providers(NOMIC)

    assert raised.value.temporary is False
    assert opener.opened == []


@pytest.mark.parametrize("temporary", [True, False])
async def test_a_provider_that_cannot_be_opened_fails_the_search_and_is_tried_again_next_time(
    providers: QueryProviders, opener: Opener, temporary: bool
) -> None:
    # A local server whose /info cannot be reached, for example: nothing is kept open for it.
    opener.failure = EmbeddingError("GET http://tei:80/info: ConnectError", temporary=temporary)

    with pytest.raises(SearchError, match="ConnectError") as raised:
        await providers(SMALL)
    opener.failure = None
    await providers(SMALL)

    assert raised.value.temporary is temporary
    assert len(opener.opened) == 2


async def test_without_the_openai_key_a_search_fails_naming_it_and_nothing_is_opened(
    opener: Opener,
) -> None:
    # The API starts without it, as the bulk worker does; every search fails until it is set.
    async with httpx2.AsyncClient() as http:
        providers = QueryProviders(EmbeddingSettings(provider="openai"), http, opener=opener)

        with pytest.raises(SearchError, match="REMITOPS_EMBEDDINGS__OPENAI_API_KEY") as raised:
            await providers(SMALL)

    assert raised.value.temporary is False
    assert opener.opened == []
