"""What an administrator sees of the active policy. Who may see it: test_route_declarations.py."""

import httpx2

from remitops.api.app import create_app
from remitops.api.session import signed_in
from remitops.core.settings import Settings
from remitops.harness.policy import Policy
from remitops.harness.policy_file import load_policy
from remitops.identity.principal import Principal


async def test_the_active_policy_is_shown_completely(settings: Settings) -> None:
    app = create_app(settings, checks={})
    admin = Principal("user-1", frozenset({"admin"}), frozenset(), session_id="s")
    app.dependency_overrides[signed_in] = lambda: admin
    transport = httpx2.ASGITransport(app=app)

    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/admin/policy")

    assert response.status_code == 200
    shown, active = response.json(), load_policy(settings.policy_path)
    assert shown.keys() == {"version", "fingerprint", "rules"}
    assert shown["version"] == active.policy.version
    assert shown["fingerprint"] == active.fingerprint
    assert Policy.model_validate(shown["rules"]) == active.policy  # nothing left out
