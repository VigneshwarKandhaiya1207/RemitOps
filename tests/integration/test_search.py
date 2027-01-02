"""Hybrid search against a real Postgres, under row-level security (S2-8a, RAG-5).

The sample runbooks (tests/fixtures/runbooks) are ingested as two sources with different readers,
and embedded with the vectors the real model made for them (tests/fixtures/retrieval). A question
is redacted, embedded with the registry's active model, and searched in one statement as the
user: the nearest vectors and the best full-text matches, each list ranked, then fused by
weighted reciprocal rank fusion. Row-level security filters both lists, so a chunk the user
cannot read is never a candidate, let alone a result.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy
import yaml
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.db_bootstrap import APP_ROLE, MIGRATOR_ROLE, BootstrapSettings
from remitops.core.settings import RetrievalSettings
from remitops.harness.guardrails import Evidence, evidence_gate
from remitops.identity.principal import Principal
from remitops.knowledge.embed import RegisteredModel, embed_source
from remitops.knowledge.embeddings import EmbeddingError, EmbeddingProvider
from remitops.knowledge.registry import sync_registry
from remitops.knowledge.search import SearchError, SearchResult, search
from remitops.knowledge.sources import Source
from remitops.knowledge.text_query import TextQuery, text_query
from tests.fixtures.retrieval.record import GOLDEN, RUNBOOKS, chunk_texts, sha256
from tests.integration.conftest import APP_PASSWORD, MIGRATOR_PASSWORD, url_for
from tests.integration.test_ingest_write import (
    COMMIT,
    REDACTOR,
    SOURCE,
    Conn,
    engine,
    registered,
    run,
)
from tests.unit.knowledge.fake_github import FakeGitHub
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["engine", "registered"]  # fixtures, used by name

# The storefront team reads these; the payments team reads the rest.
STOREFRONT = ("alert-runbook.md", "hugo-page.md", "operator-runbook.md", "task-page.md")
PAYMENTS = ("large-manifest.md", "long-procedure.md", "no-headings.md")
PAYMENTS_SOURCE = Source.model_validate(
    {
        **SOURCE.model_dump(),
        "name": "payments-runbooks",
        "repository": "example-org/payments-runbooks",
        "owner_team": "payments",
        "readers": {"teams": ["payments"]},
    }
)

READ = frozenset({"runbook.read"})
QUESTIONS: list[dict[str, Any]] = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))["questions"]
PAGE = "Who do I page if the owning team does not acknowledge?"  # answered in no-headings.md
TARGET = "Prometheus says a scrape target is down and its metrics are missing"
# A threshold both copies reach, so only the count of sources can refuse (S2-9c).
RELEVANCE = {"text-embedding-3-small": 0.1}
# Text only: the vector list off, and every question searched by text. Since S2-14e a question
# that names nothing is not searched by text by default, so its weight is given here.
TEXT_ONLY = {"weight_vector": 0.0, "weight_text_without_names": 0.5}


def person(name: str, teams: set[str]) -> Principal:
    return Principal(
        subject=f"{name}-subject",
        roles=frozenset({"responder"}),
        teams=frozenset(teams),
        session_id="not-used",
    )


BOTH = person("bo", {"storefront", "payments"})
SAM = person("sam", {"storefront"})
VERA = person("vera", {"payments"})


def repository(source: Source, names: tuple[str, ...]) -> FakeGitHub:
    files = {f"runbooks/{name}": (RUNBOOKS / name).read_bytes() for name in names}
    return FakeGitHub(source.repository, COMMIT, {"README.md": b"# Runbooks\n", **files})


def register_both(settings: BootstrapSettings) -> None:
    # The registry is written as the sources file lists it: a source left out is removed, so both
    # are written together, as setup would.
    migrator = sqlalchemy.create_engine(
        url_for(settings, MIGRATOR_ROLE, MIGRATOR_PASSWORD), poolclass=sqlalchemy.NullPool
    )
    try:
        with migrator.begin() as connection:
            sync_registry(connection, [SOURCE, PAYMENTS_SOURCE])
    finally:
        migrator.dispose()


@pytest.fixture
async def corpus(
    admin: Conn, registered: BootstrapSettings, engine: AsyncEngine
) -> BootstrapSettings:
    """Both sources registered, ingested and embedded with the recorded vectors."""
    register_both(registered)
    for source, names in ((SOURCE, STOREFRONT), (PAYMENTS_SOURCE, PAYMENTS)):
        await run(engine, repository(source, names), source=source)
        await embed_source(
            source.name, engine, RecordedProvider(), provider_kind="openai", max_texts=5000
        )
    return registered


@pytest.fixture
async def app_engine(corpus: BootstrapSettings) -> AsyncIterator[AsyncEngine]:
    app = create_async_engine(
        url_for(corpus, APP_ROLE, APP_PASSWORD), poolclass=sqlalchemy.NullPool
    )
    yield app
    await app.dispose()


class Serving:
    """What the API passes as provider_for: here always the same provider, noting each model asked
    for."""

    def __init__(self, provider: EmbeddingProvider) -> None:
        self.provider = provider
        self.asked: list[RegisteredModel] = []

    async def __call__(self, active: RegisteredModel) -> EmbeddingProvider:
        self.asked.append(active)
        return self.provider


async def ask(
    app: AsyncEngine,
    question: str,
    user: Principal = BOTH,
    *,
    provider: EmbeddingProvider | Serving | None = None,
    capabilities: frozenset[str] = READ,
    **settings: Any,
) -> SearchResult:
    if not isinstance(provider, Serving):
        provider = Serving(provider or RecordedProvider())
    return await search(
        app,
        user,
        question,
        capabilities=capabilities,
        provider_for=provider,
        provider_kind="openai",
        redactor=REDACTOR,
        settings=RetrievalSettings(**settings),
    )


def files(result: SearchResult) -> list[str]:
    return [Path(hit.path).name for hit in result.hits]


# --- Golden questions: the model's own vectors rank the chunk that answers ------------------------


@pytest.mark.parametrize("golden", QUESTIONS, ids=[q["question"][:40] for q in QUESTIONS])
async def test_the_chunk_that_answers_a_golden_question_ranks_where_it_must(
    app_engine: AsyncEngine, golden: dict[str, Any]
) -> None:
    result = await ask(app_engine, golden["question"])

    ranked = [(Path(hit.path).name, hit.ordinal) for hit in result.hits]
    wanted = (golden["file"], golden["ordinal"])
    assert wanted in ranked[: golden["within"]], ranked


async def test_a_hit_carries_its_runbook_its_place_and_how_it_ranked(
    app_engine: AsyncEngine,
) -> None:
    # TARGET names nothing: since S2-14e it is searched by text only with a weight for that.
    result = await ask(app_engine, TARGET, weight_text_without_names=0.5)

    first = result.hits[0]
    assert (Path(first.path).name, first.ordinal, first.title) == (
        "operator-runbook.md",
        0,
        "Target Down",
    )
    assert first.heading_path == ("Target Down",)
    assert "scrape targets" in first.content
    assert first.vector_rank is not None and first.text_rank is not None  # found by both
    assert first.similarity is not None and 0 < first.similarity <= 1
    assert result.best_similarity == max(h.similarity for h in result.hits if h.similarity)
    assert (result.model, result.dimensions) == ("text-embedding-3-small", 1536)
    scores = [hit.score for hit in result.hits]
    assert scores == sorted(scores, reverse=True)
    # The hash of the text embedded for it, as ingestion stored it: the gate counts identical
    # text in two documents once (S2-9).
    assert {hit.content_hash for hit in result.hits} <= {sha256(text) for text in chunk_texts()}


async def test_the_evidence_is_each_hit_s_document_text_and_similarity(
    app_engine: AsyncEngine,
) -> None:
    result = await ask(app_engine, TARGET)

    # Keyed by the runbook text alone, without the heading embedded with it (S2-9c).
    assert result.evidence() == [
        Evidence(hit.document_id, sha256(hit.content), hit.similarity) for hit in result.hits
    ]


async def test_a_runbook_copied_under_another_title_supports_an_answer_once(
    admin: Conn, app_engine: AsyncEngine
) -> None:
    # As OpenShift publishes some of Prometheus Operator's runbooks: the same text under another
    # alert's name. Its embedded text holds that name, so its embedded hash differs.
    original = (await ask(app_engine, TARGET)).hits[0]
    copy = admin.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT source_id, 'runbooks/target-unreachable.md', 'Target Unreachable',"
        " classification, owner_team, content_hash FROM remitops.documents WHERE id = %s"
        " RETURNING id",
        (original.document_id,),
    ).fetchone()
    assert copy is not None
    admin.execute(
        "INSERT INTO remitops.document_acl (document_id, grantee_type, grantee)"
        " SELECT %s, grantee_type, grantee FROM remitops.document_acl WHERE document_id = %s",
        (copy[0], original.document_id),
    )
    chunk = admin.execute(
        "INSERT INTO remitops.chunks"
        " (document_id, ordinal, heading_path, heading_text, content, content_hash)"
        " SELECT %s, 0, ARRAY['Target Unreachable'], 'Target Unreachable', content,"
        " encode(sha256(('Target Unreachable' || content)::bytea), 'hex')"
        " FROM remitops.chunks WHERE id = %s RETURNING id",
        (copy[0], original.chunk_id),
    ).fetchone()
    assert chunk is not None
    admin.execute(
        "INSERT INTO remitops.embeddings_text_embedding_3_small (document_id, chunk_id, embedding)"
        " SELECT %s, %s, embedding FROM remitops.embeddings_text_embedding_3_small"
        " WHERE chunk_id = %s",
        (copy[0], chunk[0], original.chunk_id),
    )

    result = await ask(app_engine, TARGET)

    copies = {original.chunk_id, str(chunk[0])}
    pairs = [
        (hit, weighed)
        for hit, weighed in zip(result.hits, result.evidence(), strict=True)
        if hit.chunk_id in copies
    ]
    assert len(pairs) == 2
    (first, first_evidence), (second, second_evidence) = pairs
    assert first.document_id != second.document_id
    assert first.content_hash != second.content_hash  # embedded under different titles
    assert first_evidence.text_key == second_evidence.text_key
    evidence = [first_evidence, second_evidence]
    # Two documents, one text: not two sources.
    verdict = evidence_gate(evidence, model=result.model, min_relevance=RELEVANCE, min_sources=2)
    assert not verdict.passed
    assert "1 supporting document" in verdict.detail


async def test_the_question_is_embedded_once_as_a_query(app_engine: AsyncEngine) -> None:
    provider = RecordedProvider()

    await ask(app_engine, TARGET, provider=provider)

    assert provider.sent == [("query", [TARGET])]


# --- Nothing the user may not read --------------------------------------------------------------


async def test_a_forbidden_best_match_never_appears_and_readable_chunks_fill_its_place(
    app_engine: AsyncEngine,
) -> None:
    # The answer is in a payments runbook; Sam reads only storefront's. Every candidate is asked
    # for, so a forbidden chunk would show in either list.
    result = await ask(app_engine, PAGE, SAM, top_k=50, k_candidates=50)

    assert result.hits  # the readable chunks are still ranked
    assert set(files(result)) <= set(STOREFRONT)


@pytest.mark.parametrize(
    ("user", "readable"), [(SAM, STOREFRONT), (VERA, PAYMENTS)], ids=["storefront", "payments"]
)
async def test_every_golden_question_returns_only_what_the_user_reads(
    app_engine: AsyncEngine, user: Principal, readable: tuple[str, ...]
) -> None:
    for golden in QUESTIONS:
        result = await ask(app_engine, golden["question"], user, top_k=50, k_candidates=50)

        assert set(files(result)) <= set(readable), golden["question"]


async def test_without_runbook_read_nothing_is_returned_and_nothing_is_sent(
    app_engine: AsyncEngine,
) -> None:
    provider = RecordedProvider()

    result = await ask(app_engine, TARGET, provider=provider, capabilities=frozenset({"chat.use"}))

    assert result.hits == ()
    assert provider.sent == []


async def test_a_user_who_reads_little_still_gets_their_nearest_chunks(
    admin: Conn, app_engine: AsyncEngine
) -> None:
    # Six hundred unreadable chunks sit right around the question's vector, nearer than anything
    # Vera may read. The index must keep scanning past them, not stop at its first candidates
    # and leave her with nothing. Each decoy is nudged a little differently: six hundred exact
    # copies of one vector would form an island in the HNSW graph that no scan can leave,
    # iterative or not (a property of HNSW, measured on pgvector 1.0.0; design §7).
    query = RecordedProvider().vector_of(PAGE, "query")
    literal = "[" + ",".join(repr(value) for value in query) + "]"
    decoy = admin.execute(
        "INSERT INTO remitops.documents"
        " (source_id, path, title, classification, owner_team, content_hash)"
        " SELECT source_id, 'runbooks/decoys.md', 'Decoys', classification, owner_team,"
        " content_hash FROM remitops.documents WHERE path = 'runbooks/alert-runbook.md'"
        " RETURNING id"
    ).fetchone()
    assert decoy is not None  # no access entry: nobody reads it
    admin.execute(
        "INSERT INTO remitops.chunks (document_id, ordinal, heading_text, content, content_hash)"
        " SELECT %s, n, '', 'decoy ' || n, encode(sha256(('decoy ' || n)::bytea), 'hex')"
        " FROM generate_series(1, 600) n",
        (decoy[0],),
    )
    admin.execute(
        "INSERT INTO remitops.embeddings_text_embedding_3_small (document_id, chunk_id, embedding)"
        " SELECT c.document_id, c.id, CAST(ARRAY("
        "   SELECT q.value + 0.001 * sin(c.ordinal * q.dimension)"
        "   FROM unnest(CAST(CAST(%s AS extensions.vector) AS real[]))"
        "     WITH ORDINALITY AS q (value, dimension)"
        "   ORDER BY q.dimension"
        " ) AS extensions.vector) FROM remitops.chunks c WHERE c.document_id = %s",
        (literal, decoy[0]),
    )

    result = await ask(app_engine, PAGE, VERA, top_k=5, k_candidates=5, weight_text=0.0)

    assert len(result.hits) == 5
    assert set(files(result)) <= set(PAYMENTS)


# --- The settings -----------------------------------------------------------------------------


async def test_with_the_vector_list_weighted_zero_no_question_is_sent(
    app_engine: AsyncEngine,
) -> None:
    provider = RecordedProvider()

    result = await ask(app_engine, TARGET, provider=provider, **TEXT_ONLY)

    assert provider.sent == []
    assert result.hits and all(hit.vector_rank is None for hit in result.hits)
    assert result.best_similarity is None


async def test_with_the_text_list_weighted_zero_only_vectors_rank(app_engine: AsyncEngine) -> None:
    # Both text weights (S2-14e): TARGET names nothing, so weight_text alone does not apply to it.
    result = await ask(app_engine, TARGET, weight_text=0.0, weight_text_without_names=0.0)

    assert result.hits and all(hit.text_rank is None for hit in result.hits)


async def test_a_chunk_matches_by_text_on_any_of_the_questions_words(
    app_engine: AsyncEngine,
) -> None:
    # "zzyzx" is in no runbook: requiring every word would find nothing. Text only, so no
    # question is embedded and the recording is not needed.
    result = await ask(app_engine, "scrape target zzyzx", **TEXT_ONLY)

    assert (Path(result.hits[0].path).name, result.hits[0].ordinal) == ("operator-runbook.md", 0)


async def test_a_question_of_stop_words_only_finds_nothing_by_text(
    app_engine: AsyncEngine,
) -> None:
    result = await ask(app_engine, "what is it and how", **TEXT_ONLY)

    assert result.hits == ()


# --- Names and the order of text matches (S2-14c) ------------------------------------------------
# Text only (the vector list weighted 0): no question is embedded, so no recording is needed.


async def test_a_name_asked_as_one_word_finds_a_runbook_that_writes_it_as_words(
    app_engine: AsyncEngine,
) -> None:
    # No runbook holds "ScrapeTargetsUnreachable"; operator-runbook.md says "scrape targets have
    # been unreachable". Matched as one word only, the question found nothing.
    result = await ask(app_engine, "What is ScrapeTargetsUnreachable?", **TEXT_ONLY)

    assert result.hits
    assert Path(result.hits[0].path).name == "operator-runbook.md"
    assert "scrape targets" in result.hits[0].content


def tier(admin: Conn, chunk_id: str, query: TextQuery) -> int:
    """0: matches every term; 1: every name; 2: only some term. As the administrator, who reads
    every chunk: the tier depends on the chunk's text alone."""
    row = admin.execute(
        "SELECT tsv @@ to_tsquery('english', %s), tsv @@ to_tsquery('english', %s)"
        " FROM remitops.chunks WHERE id = %s",
        (query.every, query.names or query.every, chunk_id),
    ).fetchone()
    assert row is not None
    every, names = row
    return 0 if every else 1 if names else 2


@pytest.mark.parametrize(
    "question",
    [
        "What is ScrapeTargetsUnreachable?",
        "How do I see pod logs in an ephemeral container?",
        "KubeNodeUnreachable kubelet logs",
        "Is KubeNodeUnreachable caused by ScrapeTargetsUnreachable?",
    ],
)
async def test_a_chunk_with_every_word_ranks_above_one_with_every_name_above_one_with_some(
    app_engine: AsyncEngine, admin: Conn, question: str
) -> None:
    query = text_query(question)
    assert query is not None

    result = await ask(app_engine, question, top_k=20, **TEXT_ONLY)

    ranked = sorted(result.hits, key=lambda hit: hit.text_rank or 0)
    assert ranked and all(hit.text_rank is not None for hit in ranked)
    tiers = [tier(admin, hit.chunk_id, query) for hit in ranked]
    assert tiers == sorted(tiers), tiers


async def test_a_name_never_reaches_a_runbook_the_user_cannot_read(
    app_engine: AsyncEngine,
) -> None:
    # large-manifest.md is the payments team's. Its name, asked whole or in parts, finds it for
    # Vera and nothing of it for Sam.
    for question in ("What is ExampleWebRolloutStuck?", "example web rollout stuck"):
        vera = await ask(app_engine, question, VERA, **TEXT_ONLY)
        sam = await ask(app_engine, question, SAM, **TEXT_ONLY)

        assert files(vera)[0] == "large-manifest.md"
        assert set(files(sam)) <= set(STOREFRONT)


@pytest.mark.parametrize(
    "question",
    [
        "'); DROP TABLE remitops.chunks; --",
        "kube & !pod | (node) <-> crash:* 'quoted'",
        "((((((((((KubeNodeUnreachable))))))))))",
    ],
)
async def test_a_question_written_as_query_syntax_is_searched_as_words(
    app_engine: AsyncEngine, admin: Conn, question: str
) -> None:
    before = admin.execute("SELECT count(*) FROM remitops.chunks").fetchone()

    result = await ask(app_engine, question, **TEXT_ONLY)

    assert admin.execute("SELECT count(*) FROM remitops.chunks").fetchone() == before
    assert all(hit.text_rank is not None for hit in result.hits)


# --- The text list's weight, chosen per question (S2-14e) ------------------------------------


async def test_a_question_without_a_name_is_not_searched_by_text_at_weight_zero(
    app_engine: AsyncEngine,
) -> None:
    result = await ask(app_engine, TARGET, weight_text_without_names=0.0)

    assert result.hits and all(hit.text_rank is None for hit in result.hits)
    assert result.text_candidates == 0
    assert result.text_weight == 0.0


async def test_a_question_with_a_name_is_still_searched_by_text(app_engine: AsyncEngine) -> None:
    # Text only, so no question is embedded (no recorded question names anything). Both lists
    # cannot be off for a question without a name, so that weight is 0.25 here: the name keeps
    # the text list at weight_text, 0.5.
    result = await ask(
        app_engine,
        "What is ScrapeTargetsUnreachable?",
        weight_vector=0.0,
        weight_text_without_names=0.25,
    )

    assert Path(result.hits[0].path).name == "operator-runbook.md"
    assert result.text_weight == 0.5


async def test_a_question_without_a_name_uses_its_own_weight_when_it_is_not_zero(
    app_engine: AsyncEngine,
) -> None:
    result = await ask(app_engine, TARGET, weight_text_without_names=0.25)

    assert result.text_weight == 0.25
    assert any(hit.text_rank is not None for hit in result.hits)


async def test_a_reader_never_sees_another_team_s_runbook_whatever_the_weights(
    app_engine: AsyncEngine,
) -> None:
    for weight in (0.0, 0.25):
        result = await ask(app_engine, PAGE, SAM, weight_text_without_names=weight)

        assert set(files(result)) <= set(STOREFRONT)


# --- What reaches the model ---------------------------------------------------------------------


async def test_the_question_is_redacted_before_it_is_sent_or_searched(
    app_engine: AsyncEngine,
) -> None:
    provider = RecordedProvider(fallback=TARGET)
    # A real-looking address: addresses at domains reserved for examples are kept on purpose.
    question = "Page jane.doe@acme-payments.io: the scrape target is down"

    result = await ask(app_engine, question, provider=provider)

    [(purpose, [sent])] = provider.sent
    assert purpose == "query"
    assert "jane.doe@acme-payments.io" not in sent
    assert sent == REDACTOR.redact(question).text
    assert result.hits


# --- The model searched is the active one -------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [{"model": "text-embedding-3-large"}, {"dimensions": 768}],
    ids=["other-model", "other-dimensions"],
)
async def test_a_provider_that_does_not_serve_the_active_model_is_refused_before_sending(
    app_engine: AsyncEngine, changes: dict[str, Any]
) -> None:
    provider = RecordedProvider(**changes)

    with pytest.raises(SearchError, match="active") as refused:
        await ask(app_engine, TARGET, provider=provider)

    assert refused.value.temporary is False
    assert provider.sent == []


async def test_a_switch_while_the_question_is_embedded_is_refused_as_temporary(
    admin: Conn, app_engine: AsyncEngine
) -> None:
    # The vector would be compared with another model's: never. Asking again embeds it anew.
    provider = RecordedProvider()

    def switch() -> None:
        admin.execute("UPDATE remitops.embedding_models SET is_active = false WHERE is_active")
        admin.execute(
            "UPDATE remitops.embedding_models SET is_active = true"
            " WHERE model = 'text-embedding-3-large'"
        )

    provider.meanwhile = switch

    with pytest.raises(SearchError, match="switched") as refused:
        await ask(app_engine, TARGET, provider=provider)

    assert refused.value.temporary is True


# --- The provider the search is given (S2-8b) ----------------------------------------------------


async def test_the_provider_is_asked_for_the_registry_s_active_model(
    app_engine: AsyncEngine,
) -> None:
    serving = Serving(RecordedProvider())

    await ask(app_engine, TARGET, provider=serving)

    [active] = serving.asked
    assert (active.provider, active.model, active.dimensions) == (
        "openai",
        "text-embedding-3-small",
        1536,
    )
    assert active.table == "embeddings_text_embedding_3_small"
    assert active.active


async def test_with_the_vector_list_off_no_provider_is_asked_for(app_engine: AsyncEngine) -> None:
    serving = Serving(RecordedProvider())

    await ask(app_engine, TARGET, provider=serving, **TEXT_ONLY)

    assert serving.asked == []


class Failing:
    """A provider for the active model whose every call fails."""

    model = "text-embedding-3-small"
    revision = None
    dimensions = 1536
    max_input_tokens = 8192

    def __init__(self, *, temporary: bool) -> None:
        self.temporary = temporary

    async def embed(self, texts: Any, purpose: Any) -> Any:
        raise EmbeddingError("the provider is unreachable", temporary=self.temporary)


@pytest.mark.parametrize("temporary", [True, False])
async def test_a_failing_provider_fails_the_search_and_says_whether_to_retry(
    app_engine: AsyncEngine, temporary: bool
) -> None:
    with pytest.raises(SearchError, match="embedding") as raised:
        await ask(app_engine, TARGET, provider=Failing(temporary=temporary))

    assert raised.value.temporary is temporary
