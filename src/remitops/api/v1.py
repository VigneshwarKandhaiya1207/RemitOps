"""/api/v1: everything the web UI calls. No route here can be reached without a session.

Each route also says who may call it (api/permissions.py), or the API does not start.

GET routes skip the CSRF check (identity/csrf.py), so they must never change anything.
"""

import json
from collections.abc import Set as AbstractSet
from typing import Annotated, Any, Protocol

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from remitops.api.permissions import any_signed_in_user, requires
from remitops.api.session import SignedIn, csrf_token, signed_in
from remitops.audit.log import AuditTrail, AuditUnavailableError
from remitops.audit.verify import Verdict
from remitops.core.settings import RetrievalSettings
from remitops.harness.decisions import effective
from remitops.harness.guardrails import evidence_gate
from remitops.harness.policy import Capability
from remitops.harness.policy_file import LoadedPolicy
from remitops.identity.principal import Principal
from remitops.knowledge.search import SearchError, SearchResult

# Far under the embedding model's limit: a question is a sentence or two, never a document.
MAX_QUESTION_LENGTH = 2000
SEARCH_RETRY_AFTER_SECONDS = 1

log = structlog.get_logger(__name__)

# On the router, not on each route: a route added later cannot forget it.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(signed_in)])


class Me(BaseModel):
    subject: str
    roles: list[str]
    teams: list[str]
    # What the UI may offer. Only a convenience: every route checks again, with the same function.
    capabilities: list[Capability]
    policy_version: str
    csrf_token: str  # the UI keeps it in memory and sends it as X-CSRF-Token with every change


@router.get("/me", dependencies=[any_signed_in_user])
async def me(request: Request, user: SignedIn, token: Annotated[str, Depends(csrf_token)]) -> Me:
    """Who is signed in and what they may do, as of the last refresh and the active policy."""
    loaded: LoadedPolicy = request.app.state.policy
    grant = effective(user, None, loaded.policy)  # the person's own, never an agent's
    return Me(
        subject=user.subject,
        roles=sorted(user.roles),
        teams=sorted(user.teams),
        capabilities=sorted(grant.capabilities),
        policy_version=grant.policy_version,
        csrf_token=token,
    )


class ActivePolicy(BaseModel):
    version: str
    fingerprint: str  # the same as in the version history, so the two can be compared
    rules: dict[str, Any]


@router.get("/admin/policy", dependencies=[requires("admin.policy")])
async def admin_policy(request: Request) -> ActivePolicy:
    """The rules this process decides by. To read only: they change through a pull request."""
    loaded: LoadedPolicy = request.app.state.policy
    return ActivePolicy(
        version=loaded.policy.version,
        fingerprint=loaded.fingerprint,
        rules=json.loads(loaded.content),
    )


@router.get("/audit/verify", dependencies=[requires("audit.read")])
async def audit_verify(request: Request) -> Verdict:
    """The check of the audit log's chain. A broken log is a verdict (200), not an error."""
    trail: AuditTrail | None = request.app.state.audit
    try:
        if trail is None:
            raise AuditUnavailableError("no audit trail configured")
        return await trail.verify()
    except AuditUnavailableError:
        raise HTTPException(503, "Audit log unavailable") from None


# --- Runbook search (S2-8b) --------------------------------------------------------------------


class RunbookSearch(Protocol):
    """knowledge/searcher.py's Searcher, or a test's stand-in."""

    async def __call__(
        self,
        user: Principal,
        question: str,
        *,
        capabilities: AbstractSet[str],
        policy_version: str,  # part of the retrieval cache's key (S2-11)
    ) -> SearchResult: ...


class SearchQuestion(BaseModel):
    # Nothing but the question: how many results, and how they are ranked, are settings.
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION_LENGTH)

    @field_validator("question")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the question is blank")
        return value


class FoundChunk(BaseModel):
    chunk_id: str
    path: str
    title: str
    heading_path: list[str]
    content: str
    score: float
    vector_rank: int | None
    text_rank: int | None
    similarity: float | None


class EvidenceVerdict(BaseModel):
    """The evidence gate's verdict on these hits: whether a model could be asked to answer."""

    passed: bool
    rule: str
    reason: str  # numbers only, never a hit's text


class SearchAnswer(BaseModel):
    model: str | None
    dimensions: int | None
    best_similarity: float | None
    hits: list[FoundChunk]
    evidence: EvidenceVerdict


@router.post("/runbooks/search", dependencies=[requires("runbook.read")])
async def search_runbooks(
    body: SearchQuestion, request: Request, response: Response, user: SignedIn
) -> SearchAnswer:
    """The chunks this user may read that best answer the question, best first.

    POST and not GET, though it changes nothing: a question may hold what must not be kept, and
    a GET would put it in the URL, so in access logs and the browser's history.
    """
    response.headers["Cache-Control"] = "no-store"  # runbook text for one user only
    searcher: RunbookSearch | None = request.app.state.searcher
    if searcher is None:
        log.error("search failed", subject=user.subject, reason="no searcher", temporary=False)
        raise HTTPException(503, "Search unavailable")
    loaded: LoadedPolicy = request.app.state.policy
    # The person's own grant, as requires() checked it: row-level security reads the same one.
    grant = effective(user, None, loaded.policy)
    try:
        result = await searcher(
            user,
            body.question,
            capabilities=grant.capabilities,
            policy_version=grant.policy_version,
        )
    except SearchError as error:
        # The reason is for us: the caller learns only whether to ask again.
        log.error(
            "search failed", subject=user.subject, reason=str(error), temporary=error.temporary
        )
        retry = {"Retry-After": str(SEARCH_RETRY_AFTER_SECONDS)} if error.temporary else None
        raise HTTPException(503, "Search unavailable", headers=retry) from None
    retrieval: RetrievalSettings = request.app.state.retrieval
    verdict = evidence_gate(
        result.evidence(),
        model=result.model,
        min_relevance=retrieval.min_relevance,
        min_sources=retrieval.min_sources,
    )
    return SearchAnswer(
        model=result.model,
        dimensions=result.dimensions,
        best_similarity=result.best_similarity,
        hits=[
            FoundChunk(
                chunk_id=hit.chunk_id,
                path=hit.path,
                title=hit.title,
                heading_path=list(hit.heading_path),
                content=hit.content,
                score=hit.score,
                vector_rank=hit.vector_rank,
                text_rank=hit.text_rank,
                similarity=hit.similarity,
            )
            for hit in result.hits
        ],
        evidence=EvidenceVerdict(
            passed=verdict.passed, rule=verdict.rule_id, reason=verdict.detail
        ),
    )
