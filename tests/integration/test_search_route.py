"""POST /api/v1/runbooks/search through the real app: a session in Redis, CSRF, the policy, and
the search as remitops_app under row-level security, over the sample runbooks with the vectors
the real model made.

Sessions here belong to the storefront team, which reads the storefront source only.
"""

import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.api.app import create_app
from remitops.api.audit_trail import report_ended_sessions
from remitops.api.auth import Auth
from remitops.core.settings import RetrievalSettings, Settings
from remitops.identity.crypto import TokenCipher
from remitops.identity.login import LoginStateStore
from remitops.identity.oidc import OidcClient
from remitops.identity.refresh import SessionRefresher
from remitops.identity.session import SessionStore
from remitops.knowledge.searcher import Searcher
from tests.integration.test_ingest_write import REDACTOR, engine, registered
from tests.integration.test_refresh import RefreshingKeycloak, session_expiring_in
from tests.integration.test_search import STOREFRONT, TARGET, Serving, app_engine, corpus
from tests.unit.audit.recorder import Recorder
from tests.unit.identity.test_oidc import settings as oidc_settings
from tests.unit.knowledge.recorded_embedder import RecordedProvider

pytestmark = pytest.mark.integration

__all__ = ["app_engine", "corpus", "engine", "registered"]  # fixtures, used by name

COOKIE = "__Host-remitops_session"
PATH = "/api/v1/runbooks/search"


@dataclass
class Site:
    app: FastAPI
    sessions: SessionStore
    audit: Recorder
    provider: RecordedProvider

    async def signed_in_as(self, role: str) -> str:
        return (await session_expiring_in(self.sessions, 300, role)).session_id

    async def csrf_token(self, session_id: str) -> str:
        token: str = (await self.send("GET", "/api/v1/me", session_id)).json()["csrf_token"]
        return token

    async def send(
        self,
        method: str,
        path: str,
        session_id: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="https://remitops.localhost",
            cookies={COOKIE: session_id},
        ) as browser:
            return await browser.request(method, path, json=body, headers=headers or {})

    async def ask(
        self, session_id: str, question: str = TARGET, *, token: str | None = None
    ) -> httpx2.Response:
        """As our own page asks: with the session's CSRF token, unless one is given."""
        sent = token if token is not None else await self.csrf_token(session_id)
        headers = {"Sec-Fetch-Site": "same-origin"}
        if sent:
            headers["X-CSRF-Token"] = sent
        body = {"question": question}
        return await self.send("POST", PATH, session_id, body=body, headers=headers)


@pytest.fixture
async def site(
    settings: Settings, redis_client: Redis, app_engine: AsyncEngine
) -> AsyncIterator[Site]:
    sessions = SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=1800,
        absolute_timeout_seconds=28800,
    )
    provider = RecordedProvider()
    searcher = Searcher(
        engine=app_engine,
        provider_for=Serving(provider),
        provider_kind="openai",
        redactor=REDACTOR,
        settings=RetrievalSettings(),
    )
    keycloak = RefreshingKeycloak()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(keycloak.answer)) as http:
        oidc = OidcClient(oidc_settings(), http)
        audit = Recorder()
        auth = Auth(
            oidc=oidc,
            logins=LoginStateStore(redis_client),
            sessions=sessions,
            refresher=SessionRefresher(oidc, sessions, on_ended=report_ended_sessions(audit)),
            cookie_name=COOKIE,
        )
        app = create_app(settings, checks={}, auth=auth, audit=audit, searcher=searcher)
        yield Site(app, sessions, audit, provider)


def files(response: httpx2.Response) -> list[str]:
    return [Path(hit["path"]).name for hit in response.json()["hits"]]


async def test_a_responder_finds_the_chunk_that_answers_among_runbooks_they_read(
    site: Site,
) -> None:
    response = await site.ask(await site.signed_in_as("responder"))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    found = files(response)
    assert found[0] == "operator-runbook.md"
    assert set(found) <= set(STOREFRONT)
    assert response.json()["model"] == "text-embedding-3-small"
    assert site.provider.sent == [("query", [TARGET])]


async def test_a_question_answered_only_in_another_team_s_runbooks_finds_none_of_them(
    site: Site,
) -> None:
    # Answered in no-headings.md, which only the payments team reads.
    question = "Who do I page if the owning team does not acknowledge?"

    response = await site.ask(await site.signed_in_as("responder"), question)

    assert response.status_code == 200
    assert set(files(response)) <= set(STOREFRONT)


async def test_an_admin_is_refused_before_anything_is_sent_and_the_refusal_recorded(
    site: Site,
) -> None:
    response = await site.ask(await site.signed_in_as("admin"))

    assert response.status_code == 403
    assert site.provider.sent == []
    refusals = [entry for entry in site.audit.entries if entry[0] == "authz.refused"]
    assert [details["capability"] for _, _, details in refusals] == ["runbook.read"]


@pytest.mark.parametrize("token", ["", "not-the-session-s-token"], ids=["none", "wrong"])
async def test_without_the_session_s_csrf_token_nothing_is_searched(site: Site, token: str) -> None:
    response = await site.ask(await site.signed_in_as("responder"), token=token)

    assert response.status_code == 403
    assert site.provider.sent == []


async def test_without_a_session_the_answer_is_401(site: Site) -> None:
    response = await site.send("POST", PATH, "not-a-session-id", body={"question": TARGET})

    assert response.status_code == 401
    assert site.provider.sent == []
