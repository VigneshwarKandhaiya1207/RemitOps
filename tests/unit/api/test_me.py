"""What /api/v1/me says a user may do. The UI uses it to show only what works; the API still
checks every request. Who is signed in, the cookie and CSRF: tests/integration/test_api_session.py.
"""

import httpx2
import pytest

from remitops.api.app import create_app
from remitops.api.session import csrf_token, signed_in
from remitops.core.settings import Settings
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal
from tests.unit.harness.test_decisions import CAPABILITIES


async def me(settings: Settings, *roles: str) -> dict[str, object]:
    app = create_app(settings, checks={})
    person = Principal("user-1", frozenset(roles), frozenset({"storefront"}), session_id="s")
    app.dependency_overrides[signed_in] = lambda: person
    app.dependency_overrides[csrf_token] = lambda: "csrf-token"
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/me")
    assert response.status_code == 200
    answer: dict[str, object] = response.json()
    return answer


@pytest.mark.parametrize("role", CAPABILITIES)
async def test_each_role_gets_exactly_its_capabilities(settings: Settings, role: str) -> None:
    assert (await me(settings, role))["capabilities"] == sorted(CAPABILITIES[role])


async def test_roles_add_up(settings: Settings) -> None:
    capabilities = (await me(settings, "viewer", "auditor"))["capabilities"]

    assert capabilities == sorted(CAPABILITIES["auditor"])


async def test_an_admin_with_another_role_sees_only_what_an_admin_may_do(
    settings: Settings,
) -> None:
    # The same answer as at every route: the UI must not offer what the API would refuse.
    capabilities = (await me(settings, "admin", "responder"))["capabilities"]

    assert capabilities == sorted(CAPABILITIES["admin"])


async def test_without_a_known_role_nothing_is_offered(settings: Settings) -> None:
    assert (await me(settings, "superuser"))["capabilities"] == []


async def test_the_answer_names_the_policy_version(settings: Settings) -> None:
    answer = await me(settings, "viewer")

    assert answer["policy_version"] == load_policy(settings.policy_path).policy.version
    assert answer.keys() == {
        "subject",
        "roles",
        "teams",
        "capabilities",
        "policy_version",
        "csrf_token",
    }
