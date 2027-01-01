"""GET /auth/verify: Traefik asks it, before every request to Flower or Grafana, whether to let
it through.

Traefik's ForwardAuth sends the browser's cookies and says what was asked for in X-Forwarded-*
headers. A 2xx lets the request through; any other answer goes back to the browser as it is.
The sign-in is replaced here: test_api_session.py covers how a user becomes known.
"""

from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI

from remitops.api.verify import maybe_signed_in, router
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal
from tests.unit.audit.recorder import Recorder
from tests.unit.harness.test_decisions import CAPABILITIES

POLICY = load_policy(Path(__file__).resolve().parents[3] / "policy" / "policy.yaml")
FLOWER = {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/ops/flower/workers?refresh=1"}
GRAFANA = {"X-Forwarded-Method": "POST", "X-Forwarded-Uri": "/ops/grafana/api/ds/query"}


class Site:
    def __init__(self) -> None:
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.state.policy = POLICY
        self.audit = Recorder()
        self.app.state.audit = self.audit
        self.sign_out()

    def sign_in(self, *roles: str) -> None:
        person = Principal("user-1", frozenset(roles), frozenset(), session_id="secret-session")
        self.app.dependency_overrides[maybe_signed_in] = lambda: person

    def sign_out(self) -> None:
        self.app.dependency_overrides[maybe_signed_in] = lambda: None

    async def verify(
        self, query: str = "?capability=admin.workers", headers: dict[str, str] | None = None
    ) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://api:8000") as client:
            sent = FLOWER if headers is None else headers
            return await client.get(f"/auth/verify{query}", headers=sent)


@pytest.fixture
def site() -> Site:
    return Site()


# --- Who gets through --------------------------------------------------------------------------


async def test_an_admin_gets_through(site: Site) -> None:
    site.sign_in("admin")

    response = await site.verify()

    assert response.status_code == 204
    assert response.headers["cache-control"] == "no-store"  # each request is asked about again


async def test_an_admin_with_another_role_still_gets_through(site: Site) -> None:
    site.sign_in("admin", "responder")

    assert (await site.verify()).status_code == 204


@pytest.mark.parametrize("role", [role for role in CAPABILITIES if role != "admin"])
async def test_every_other_role_is_refused(site: Site, role: str) -> None:
    site.sign_in(role)

    response = await site.verify()

    assert response.status_code == 403
    assert response.json() == {"detail": "Not allowed for your role"}


# --- Grafana: its own capability, also admin's alone -------------------------------------------


async def test_an_admin_gets_through_to_grafana(site: Site) -> None:
    site.sign_in("admin")

    assert (await site.verify("?capability=admin.metrics", GRAFANA)).status_code == 204


@pytest.mark.parametrize("role", [role for role in CAPABILITIES if role != "admin"])
async def test_every_other_role_is_refused_grafana(site: Site, role: str) -> None:
    site.sign_in(role)

    assert (await site.verify("?capability=admin.metrics", GRAFANA)).status_code == 403


async def test_someone_not_signed_in_is_sent_from_grafana_to_sign_in_and_back(site: Site) -> None:
    headers = {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": "/ops/grafana/d/caches"}

    response = await site.verify("?capability=admin.metrics", headers)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login?next=%2Fops%2Fgrafana%2Fd%2Fcaches"


# --- Someone not signed in ---------------------------------------------------------------------


async def test_someone_not_signed_in_is_sent_to_sign_in_and_then_back(site: Site) -> None:
    response = await site.verify()

    assert response.status_code == 303
    back = "%2Fops%2Fflower%2Fworkers%3Frefresh%3D1"
    assert response.headers["location"] == f"/auth/login?next={back}"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Forwarded-Uri": "//evil.example/ops/flower"},
        {"X-Forwarded-Uri": "https://evil.example/"},
    ],
    ids=["no-uri", "another-site", "absolute-url"],
)
async def test_the_way_back_never_leaves_this_site(site: Site, headers: dict[str, str]) -> None:
    response = await site.verify(headers=headers)

    assert response.headers["location"] == "/auth/login?next=%2F"


# --- What may be asked -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    ["", "?capability=admin.policy", "?capability=runbook.read", "?capability=nonsense"],
    ids=["none", "another-admin-capability", "a-reading-capability", "unknown"],
)
@pytest.mark.parametrize("signed_in_as", [None, "admin"], ids=["not-signed-in", "admin"])
async def test_only_the_capabilities_that_guard_a_tool_behind_the_edge_may_be_asked_about(
    site: Site, query: str, signed_in_as: str | None
) -> None:
    # Not a general oracle for what someone may do: only what guards something behind the edge.
    if signed_in_as:
        site.sign_in(signed_in_as)

    assert (await site.verify(query)).status_code == 404


# --- The audit log -----------------------------------------------------------------------------


async def test_a_refusal_is_recorded_with_what_was_asked_for(site: Site) -> None:
    site.sign_in("responder")

    await site.verify()

    assert site.audit.entries == [
        (
            "authz.refused",
            "user-1",
            {
                "capability": "admin.workers",
                "reason": "not_granted",
                "policy_version": POLICY.policy.version,
                "method": "GET",
                "path": "/ops/flower/workers",  # the query string is left out
            },
        )
    ]


async def test_letting_someone_through_is_not_recorded(site: Site) -> None:
    # Every page and every refresh of Flower asks again: these would drown the log.
    site.sign_in("admin")

    await site.verify()

    assert site.audit.entries == []


async def test_a_refusal_stays_a_refusal_when_the_audit_log_is_down(site: Site) -> None:
    site.sign_in("viewer")
    site.audit.down = True

    assert (await site.verify()).status_code == 403
