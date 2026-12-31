"""POST /api/v1/runbooks/search: what the route itself does, with the search replaced.

The search, under row-level security with recorded vectors: tests/integration/test_search.py.
The route through a real session, CSRF included: tests/integration/test_search_route.py.
Who may call it: test_route_declarations.py.
"""

from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from structlog.testing import capture_logs

from remitops.api.app import create_app
from remitops.api.session import signed_in
from remitops.core.settings import RetrievalSettings, Settings
from remitops.identity.principal import Principal
from remitops.knowledge.search import Hit, SearchError, SearchResult
from tests.unit.audit.recorder import Recorder
from tests.unit.harness.test_decisions import CAPABILITIES

PATH = "/api/v1/runbooks/search"
# The gate's threshold here, whatever the default calibration says.
GATE = RetrievalSettings(min_relevance={"text-embedding-3-small": 0.5})
QUESTION = "Prometheus says a scrape target is down and its metrics are missing"
HIT = Hit(
    chunk_id="c-1",
    document_id="d-1",
    path="alerts/TargetDown.md",
    title="Target Down",
    ordinal=0,
    heading_path=("Target Down", "Meaning"),
    content="One or more scrape targets are down.",
    content_hash="1f" * 32,
    score=0.0325,
    vector_rank=1,
    text_rank=2,
    similarity=0.61,
)
FOUND = SearchResult(
    hits=(HIT,),
    model="text-embedding-3-small",
    dimensions=1536,
    best_similarity=0.61,
    vector_candidates=29,
    text_candidates=15,
)


class Searcher:
    """Stands in for the real one: notes every call, and answers or fails as told."""

    def __init__(self, answer: SearchResult | Exception = FOUND) -> None:
        self.answer = answer
        self.calls: list[tuple[Principal, str, AbstractSet[str], str]] = []

    async def __call__(
        self,
        user: Principal,
        question: str,
        *,
        capabilities: AbstractSet[str],
        policy_version: str,
    ) -> SearchResult:
        self.calls.append((user, question, capabilities, policy_version))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Site:
    def __init__(self, settings: Settings, searcher: Searcher | None) -> None:
        self.audit = Recorder()
        gated = settings.model_copy(update={"retrieval": GATE})
        self.app = create_app(gated, checks={}, audit=self.audit, searcher=searcher)
        self.sign_in("responder")

    def sign_in(self, *roles: str) -> Principal:
        person = Principal("user-1", frozenset(roles), frozenset({"storefront"}), session_id="s")
        self.app.dependency_overrides[signed_in] = lambda: person
        return person

    async def ask(self, body: Any) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(PATH, json=body)


@pytest.fixture
def searcher() -> Searcher:
    return Searcher()


@pytest.fixture
def site(settings: Settings, searcher: Searcher) -> Site:
    return Site(settings, searcher)


# --- An answer ---------------------------------------------------------------------------------


async def test_the_hits_come_back_best_first_with_how_each_ranked(site: Site) -> None:
    response = await site.ask({"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {
        "model": "text-embedding-3-small",
        "dimensions": 1536,
        "best_similarity": 0.61,
        "hits": [
            {
                "chunk_id": "c-1",
                "path": "alerts/TargetDown.md",
                "title": "Target Down",
                "heading_path": ["Target Down", "Meaning"],
                "content": "One or more scrape targets are down.",
                "score": 0.0325,
                "vector_rank": 1,
                "text_rank": 2,
                "similarity": 0.61,
            }
        ],
        "evidence": {
            "passed": True,
            "rule": "EV-GATE",
            "reason": (
                "best similarity 0.6100 meets 0.5000 for text-embedding-3-small;"
                " 1 supporting document, 1 needed"
            ),
        },
    }
    assert response.headers["cache-control"] == "no-store"  # runbook text stays out of caches


async def test_the_search_gets_the_question_as_sent_and_the_policy_s_grant(
    site: Site, searcher: Searcher
) -> None:
    # Redacting is the search's own first step; the route passes the question on unchanged.
    person = site.sign_in("viewer", "auditor")

    await site.ask({"question": QUESTION})

    [(user, question, capabilities, policy_version)] = searcher.calls
    assert user == person
    assert question == QUESTION
    assert set(capabilities) == CAPABILITIES["viewer"] | CAPABILITIES["auditor"]
    # Part of the retrieval cache's key: a new policy makes every older entry unreachable.
    assert policy_version == site.app.state.policy.policy.version


async def test_nothing_found_is_an_empty_list(settings: Settings) -> None:
    site = Site(settings, Searcher(SearchResult(hits=())))

    response = await site.ask({"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {
        "model": None,
        "dimensions": None,
        "best_similarity": None,
        "hits": [],
        "evidence": {"passed": False, "rule": "EV-GATE", "reason": "no evidence"},
    }


async def test_weak_evidence_is_returned_with_the_gate_s_refusal(settings: Settings) -> None:
    # Search still shows what it found; the verdict is what decides whether a model may answer.
    weak = SearchResult(
        hits=(replace(HIT, similarity=0.3),),
        model="text-embedding-3-small",
        dimensions=1536,
        best_similarity=0.3,
    )
    site = Site(settings, Searcher(weak))

    response = await site.ask({"question": QUESTION})

    assert response.status_code == 200
    assert len(response.json()["hits"]) == 1
    assert response.json()["evidence"] == {
        "passed": False,
        "rule": "EV-GATE",
        "reason": "best similarity 0.3000 is below 0.5000 for text-embedding-3-small",
    }


async def test_a_question_of_the_longest_allowed_length_is_searched(
    site: Site, searcher: Searcher
) -> None:
    response = await site.ask({"question": "a" * 2000})

    assert response.status_code == 200
    assert len(searcher.calls) == 1


# --- What is refused before anything is read or sent ------------------------------------------


async def test_a_role_without_runbook_read_is_refused_and_the_refusal_recorded(
    site: Site, searcher: Searcher
) -> None:
    site.sign_in("admin")

    response = await site.ask({"question": QUESTION})

    assert response.status_code == 403
    assert searcher.calls == []
    [(event, subject, details)] = site.audit.entries
    assert (event, subject) == ("authz.refused", "user-1")
    assert details["capability"] == "runbook.read"
    assert details["path"] == PATH


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"question": ""},
        {"question": "   "},
        {"question": " \n\t "},
        {"question": "a" * 2001},
        {"question": 42},
        {"question": QUESTION, "top_k": 50},  # the caller cannot ask for more than the settings
        [QUESTION],
    ],
    ids=["none", "empty", "spaces", "whitespace", "too-long", "not-text", "extra-field", "list"],
)
async def test_a_question_that_cannot_be_searched_is_a_422(
    site: Site, searcher: Searcher, body: Any
) -> None:
    response = await site.ask(body)

    assert response.status_code == 422
    assert searcher.calls == []


# --- When the search fails ---------------------------------------------------------------------


async def test_a_temporary_failure_is_a_503_that_says_when_to_retry(settings: Settings) -> None:
    switched = SearchError("the model was switched: ask again", temporary=True)
    site = Site(settings, Searcher(switched))

    response = await site.ask({"question": QUESTION})

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json() == {"detail": "Search unavailable"}


async def test_any_other_failure_is_a_503_that_tells_the_caller_nothing_more(
    settings: Settings,
) -> None:
    site = Site(settings, Searcher(SearchError("the provider serves text-embedding-3-large")))

    with capture_logs() as logs:
        response = await site.ask({"question": QUESTION})

    assert response.status_code == 503
    assert "retry-after" not in response.headers
    assert response.json() == {"detail": "Search unavailable"}
    # The reason is for us, in the log.
    [failed] = [entry for entry in logs if entry["event"] == "search failed"]
    assert failed["reason"] == "the provider serves text-embedding-3-large"
    assert failed["temporary"] is False


async def test_without_a_searcher_the_search_is_unavailable(settings: Settings) -> None:
    site = Site(settings, None)

    response = await site.ask({"question": QUESTION})

    assert response.status_code == 503
    assert response.json() == {"detail": "Search unavailable"}


# --- What is never written down ----------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [FOUND, SearchError("the database failed (OperationalError, SQLSTATE 57P01)", temporary=True)],
    ids=["found", "failed"],
)
async def test_the_question_is_never_logged(settings: Settings, answer: Any) -> None:
    site = Site(settings, Searcher(answer))

    with capture_logs() as logs:
        await site.ask({"question": QUESTION})

    assert QUESTION not in repr(logs)
