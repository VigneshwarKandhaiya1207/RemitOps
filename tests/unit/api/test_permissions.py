"""A route with a permission: who gets through, and what a refusal says and records.

A small app with one route per capability, and the real policy. The sign-in is replaced: these
tests are about what a known user may do. test_api_session.py covers how a user becomes known.
"""

from pathlib import Path
from typing import get_args

import httpx2
import pytest
from fastapi import FastAPI, HTTPException
from structlog.testing import capture_logs

from remitops.api.permissions import requires
from remitops.api.session import signed_in
from remitops.harness.policy import Capability
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal
from tests.unit.audit.recorder import Recorder
from tests.unit.harness.test_decisions import CAPABILITIES

POLICY = load_policy(Path(__file__).resolve().parents[3] / "policy" / "policy.yaml")


class Site:
    def __init__(self) -> None:
        self.calls: list[str] = []  # the routes that really ran
        self.app = FastAPI()
        self.app.state.policy = POLICY
        self.audit = Recorder()
        self.app.state.audit = self.audit
        for capability in get_args(Capability):
            self._add_route(capability)

    def _add_route(self, capability: Capability) -> None:
        @self.app.post(f"/{capability}", dependencies=[requires(capability)])
        async def route() -> str:
            self.calls.append(capability)
            return "done"

    def sign_in(self, *roles: str) -> None:
        person = Principal("user-1", frozenset(roles), frozenset(), session_id="secret-session")
        self.app.dependency_overrides[signed_in] = lambda: person

    async def post(self, capability: str) -> httpx2.Response:
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(f"/{capability}")


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.mark.parametrize("capability", get_args(Capability))
@pytest.mark.parametrize("role", CAPABILITIES)
async def test_every_role_on_a_route_for_every_capability(
    site: Site, role: str, capability: str
) -> None:
    site.sign_in(role)

    response = await site.post(capability)

    allowed = capability in CAPABILITIES[role]
    assert response.status_code == (200 if allowed else 403)
    assert site.calls == ([capability] if allowed else [])  # a refused route never runs


async def test_a_refusal_does_not_say_what_is_missing(site: Site) -> None:
    site.sign_in("viewer")

    response = await site.post("admin.policy")

    assert response.json() == {"detail": "Not allowed for your role"}


async def test_a_refusal_is_logged_with_its_reason_and_policy_version(site: Site) -> None:
    site.sign_in("viewer")

    with capture_logs() as logs:
        await site.post("admin.policy")

    assert logs == [
        {
            "event": "permission refused",
            "log_level": "warning",
            "subject": "user-1",
            "capability": "admin.policy",
            "reason": "not_granted",
            "policy_version": POLICY.policy.version,
            "method": "POST",
            "path": "/admin.policy",
        }
    ]


async def test_an_allowed_request_logs_no_refusal(site: Site) -> None:
    site.sign_in("admin")

    with capture_logs() as logs:
        await site.post("admin.policy")

    assert logs == []


async def test_without_a_session_the_answer_is_401_not_403(site: Site) -> None:
    # 403 would tell a stranger that the route exists and needs a role.
    async def nobody() -> None:
        raise HTTPException(401, "Not signed in")

    site.app.dependency_overrides[signed_in] = nobody

    with capture_logs() as logs:
        response = await site.post("admin.policy")

    assert response.status_code == 401
    assert logs == []


async def test_the_roles_are_read_on_every_request(site: Site) -> None:
    # Nothing is remembered: a role taken away counts from the next request with new roles.
    site.sign_in("admin")
    before = await site.post("admin.policy")
    site.sign_in("viewer")
    after = await site.post("admin.policy")

    assert (before.status_code, after.status_code) == (200, 403)


# --- The audit log ---------------------------------------------------------------------------


async def test_a_refusal_is_recorded_in_the_audit_log(site: Site) -> None:
    site.sign_in("viewer")

    await site.post("admin.policy")

    assert site.audit.entries == [
        (
            "authz.refused",
            "user-1",
            {
                "capability": "admin.policy",
                "reason": "not_granted",
                "policy_version": POLICY.policy.version,
                "method": "POST",
                "path": "/admin.policy",
            },
        )
    ]


async def test_an_allowed_request_is_not_recorded(site: Site) -> None:
    site.sign_in("admin")

    await site.post("admin.policy")

    assert site.audit.entries == []


async def test_a_refusal_stays_a_refusal_when_the_audit_log_is_down(site: Site) -> None:
    site.sign_in("viewer")
    site.audit.down = True

    with capture_logs() as logs:
        response = await site.post("admin.policy")

    assert response.status_code == 403
    assert site.calls == []
    assert any(line["log_level"] == "error" and "audit" in line["event"] for line in logs)
