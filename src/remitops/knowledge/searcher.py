"""What a process that answers questions keeps for search: one call per question (S2-8b).

    searcher = Searcher(engine=app_engine, provider_for=QueryProviders(settings.embeddings, http),
                        provider_kind=settings.embeddings.provider, redactor=..., settings=...)
    result = await searcher(user, question, capabilities=grant.capabilities)

QueryProviders opens the provider for a registered model the first time that model is active, set
to that model with the configured provider's address and key (query_settings), and keeps it. A
switch of the active model therefore takes effect at the next search, with no restart; a switch
back reuses what is open; and no provider is opened per question. An active model of another
provider than the configured one is refused: its address and key are not configured here. So is
OpenAI without its key: the process still starts, as the bulk worker does, and each search fails,
naming the variable.
"""

import asyncio
from collections.abc import Awaitable, Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

import httpx2
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db import Asker
from remitops.core.settings import EmbeddingSettings, RetrievalSettings
from remitops.harness.redaction import Redactor
from remitops.knowledge.embed import RegisteredModel
from remitops.knowledge.embedding_cache import CachedEmbeddings
from remitops.knowledge.embeddings import EmbeddingError, EmbeddingProvider, open_provider
from remitops.knowledge.retrieval_cache import RetrievalCache
from remitops.knowledge.search import SearchError, SearchResult, query_settings, search

Opener = Callable[[EmbeddingSettings, httpx2.AsyncClient], Awaitable[EmbeddingProvider]]
_Key = tuple[str, str, str | None, int]


class QueryProviders:
    """The provider for a registered model, opened once per model."""

    def __init__(
        self,
        embeddings: EmbeddingSettings,
        http: httpx2.AsyncClient,
        *,
        opener: Opener = open_provider,
        cache: Redis | None = None,  # the cache's own Redis: each question embedded once (S2-12)
    ) -> None:
        self._embeddings = embeddings
        self._http = http
        self._opener = opener
        self._cache = cache
        self._open: dict[_Key, EmbeddingProvider] = {}
        # One opening at a time: simultaneous first searches open one provider, not several.
        self._lock = asyncio.Lock()

    @property
    def kind(self) -> str:
        return self._embeddings.provider

    async def __call__(self, active: RegisteredModel) -> EmbeddingProvider:
        key = (active.provider, active.model, active.revision, active.dimensions)
        provider = self._open.get(key)
        if provider is not None:
            return provider
        settings = query_settings(active, self._embeddings)  # refuses another provider
        if settings.provider == "openai" and settings.openai_api_key is None:
            raise SearchError(
                "REMITOPS_EMBEDDINGS__OPENAI_API_KEY is not set: questions cannot be embedded"
            )
        async with self._lock:
            provider = self._open.get(key)
            if provider is None:
                try:
                    provider = await self._opener(settings, self._http)
                except EmbeddingError as error:
                    # Nothing is kept: the next search tries again.
                    raise SearchError(
                        f"the embedding provider could not be opened: {error}",
                        temporary=error.temporary,
                    ) from error
                if self._cache is not None:
                    provider = CachedEmbeddings(
                        provider, self._cache, provider_kind=active.provider
                    )
                self._open[key] = provider
        return provider


@dataclass(frozen=True)
class Searcher:
    engine: AsyncEngine  # as remitops_app: every row is read under row-level security
    provider_for: Callable[[RegisteredModel], Awaitable[EmbeddingProvider]]
    provider_kind: str
    redactor: Redactor
    settings: RetrievalSettings
    cache: RetrievalCache | None = None  # the cache's own Redis (S2-11)

    async def __call__(
        self,
        user: Asker,
        question: str,
        *,
        capabilities: AbstractSet[str],
        policy_version: str,
    ) -> SearchResult:
        return await search(
            self.engine,
            user,
            question,
            capabilities=capabilities,
            provider_for=self.provider_for,
            provider_kind=self.provider_kind,
            redactor=self.redactor,
            settings=self.settings,
            cache=self.cache,
            policy_version=policy_version,
        )
