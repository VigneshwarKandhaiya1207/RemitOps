"""The chunk-limit sweep against a real Postgres (S2-14b).

Each setting re-chunks the swept sources in place, through the real ingestion, embeds the new
chunks through the real embed job, and evaluates as a reader under row-level security. The
documents are the storefront fixture runbooks, served by a fake GitHub; the vectors come from a
local hashed provider, since the recording holds only the 500-token chunks. So these tests show
the mechanics, not how well any setting ranks: the real numbers come from the real corpus.
"""

from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db_bootstrap import APP_ROLE, BootstrapSettings
from remitops.core.settings import KnowledgeSettings, RetrievalSettings
from remitops.evaluation.datasets import AbstentionSet, RetrievalSet, load_retrieval_set
from remitops.evaluation.sweep import Setting, SettingResult, Sweep
from remitops.knowledge.embeddings import Purpose, Vector
from tests.integration.conftest import APP_PASSWORD, url_for
from tests.integration.test_ingest_write import REDACTOR, SOURCE, Conn, engine, registered
from tests.integration.test_search import BOTH, READ, STOREFRONT, Serving, repository
from tests.unit.knowledge.fake_embedders import vector
from tests.unit.knowledge.fake_github import RAW, FakeGitHub

pytestmark = pytest.mark.integration

__all__ = ["engine", "registered"]  # fixtures, used by name

FIXTURE_SET = load_retrieval_set(Path(__file__).parents[1] / "fixtures/retrieval/eval_set.yaml")
# The storefront questions only: the sweep re-chunks the storefront source alone.
STOREFRONT_SET = RetrievalSet(
    description="the fixture set's storefront questions",
    questions=tuple(q for q in FIXTURE_SET.questions if q.source == SOURCE.name),
)
OFF_CORPUS = AbstentionSet(
    description="one question the fixtures do not answer",
    no_source=("How do I rotate the TLS certificates of the Kafka brokers?",),
)


class Hashed:
    """text-embedding-3-small as the registry names it, a vector from each text's hash."""

    def __init__(self) -> None:
        self.model = "text-embedding-3-small"
        self.revision: str | None = None
        self.dimensions = 1536
        self.max_input_tokens = 8192
        self.sent: list[tuple[Purpose, list[str]]] = []

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        self.sent.append((purpose, list(texts)))
        return [tuple(vector(t, self.dimensions)) for t in texts]

    def documents(self) -> list[str]:
        return [t for purpose, texts in self.sent if purpose == "document" for t in texts]


@pytest.fixture
async def app_engine(registered: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    app = create_async_engine(
        url_for(registered, APP_ROLE, APP_PASSWORD), poolclass=sqlalchemy.NullPool
    )
    yield app
    await app.dispose()


async def sweep(
    ingest: AsyncEngine,
    app: AsyncEngine,
    provider: Hashed,
    *settings: Setting,
    github: FakeGitHub | None = None,
) -> list[SettingResult]:
    results = []
    async with (github or repository(SOURCE, STOREFRONT)).client() as http:
        run = Sweep(
            sources=(SOURCE,),
            ingest_engine=ingest,
            app_engine=app,
            http=http,
            redactor=REDACTOR,
            provider=provider,
            provider_for=Serving(provider),
            provider_kind="openai",
            reader=BOTH,
            capabilities=READ,
            knowledge=KnowledgeSettings(),
            retrieval=RetrievalSettings(),
            retrieval_set=STOREFRONT_SET,
            abstention_set=OFF_CORPUS,
        )
        for setting in settings:
            results.append(await run.run(setting))
    return results


def stored(admin: Conn) -> list[tuple[str, str, str]]:
    # As the test administrator, not subject to row-level security: what is really there.
    rows = admin.execute(
        "SELECT d.chunking, c.content, c.content_hash FROM remitops.chunks c"
        " JOIN remitops.documents d ON d.id = c.document_id ORDER BY d.path, c.ordinal"
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def vectors(admin: Conn) -> int:
    row = admin.execute(
        "SELECT count(*) FROM remitops.embeddings_text_embedding_3_small"
    ).fetchone()
    assert row is not None
    return int(row[0])


async def test_each_setting_chunks_the_corpus_again_and_embeds_every_chunk(
    admin: Conn, engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    small, large = await sweep(
        engine, app_engine, Hashed(), Setting(300, heading_prefix=True), Setting(800, True)
    )

    # 5 + 3 + 2 + 3 chunks at 300 tokens, 3 + 3 + 2 + 3 at 800 (chunk_document on the fixtures).
    assert (small.chunks, large.chunks) == (13, 11)
    assert len(stored(admin)) == 11  # chunked again in place: the 300-token chunks are gone
    assert {chunking for chunking, _, _ in stored(admin)} == {
        "chunker=5;target=800;overlap=0.15;merge=100;code=1500;tokens=estimate"
    }
    assert vectors(admin) == 11  # each chunk has its vector, and the removed chunks' are gone


async def test_without_the_prefix_each_chunk_is_embedded_as_its_content_alone(
    admin: Conn, engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    provider = Hashed()

    await sweep(engine, app_engine, provider, Setting(500, heading_prefix=False))

    rows = stored(admin)
    assert {chunking.endswith(";prefix=off") for chunking, _, _ in rows} == {True}
    assert sorted(provider.documents()) == sorted(content for _, content, _ in rows)


async def test_a_setting_is_evaluated_in_every_mode_and_for_abstention(
    engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    (result,) = await sweep(engine, app_engine, Hashed(), Setting(500, heading_prefix=True))

    assert result.setting == Setting(500, heading_prefix=True)
    assert [report.mode for report in result.retrieval] == ["hybrid", "vector", "text"]
    assert {report.overall.count for report in result.retrieval} == {7}
    assert len(result.abstention.outcomes) == 7 + 1  # the answerable ones and the off-corpus one


async def test_coming_back_to_a_setting_gives_the_same_chunks(
    admin: Conn, engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    provider = Hashed()
    await sweep(engine, app_engine, provider, Setting(500, heading_prefix=True))
    first = stored(admin)

    await sweep(
        engine, app_engine, provider, Setting(300, heading_prefix=False), Setting(500, True)
    )

    assert stored(admin) == first


async def test_each_source_is_downloaded_once_for_the_whole_sweep(
    engine: AsyncEngine, app_engine: AsyncEngine
) -> None:
    # The commits are pinned, so every setting chunks the same files: fetching them again would
    # only spend GitHub's hourly allowance (60 unauthenticated requests), which six settings of
    # the real sources overran.
    github = repository(SOURCE, STOREFRONT)

    await sweep(
        engine,
        app_engine,
        Hashed(),
        Setting(500, heading_prefix=True),
        Setting(300, heading_prefix=False),
        Setting(800, heading_prefix=True),
        github=github,
    )

    requested = github.requested()
    assert len(requested) == len(set(requested))  # no tree and no file asked for twice
    downloads = sorted(url.rsplit("/", 1)[1] for url in requested if url.startswith(RAW))
    assert downloads == sorted(STOREFRONT)
