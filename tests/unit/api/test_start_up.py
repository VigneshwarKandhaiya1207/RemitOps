"""Starting the API: it refuses to run without what signing in needs, or without a valid policy."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from remitops.api import health
from remitops.api.app import create_app
from remitops.core.settings import EmbeddingSettings, OidcSettings, SessionSettings, Settings
from remitops.harness.policy_file import PolicyError, load_policy

SESSION = SessionSettings(
    encryption_key=SecretStr("Vh3_x0fL2mQ9sT7wYb1cN5dR8gJ4kE6aZpU0iO3lH2s")  # gitleaks:allow
)
# Nothing listens on port 1: every connection to this Keycloak is refused.
OIDC = OidcSettings(
    issuer="https://127.0.0.1:1/realms/remitops",
    client_secret=SecretStr("unit-test-only"),
    redirect_uri="https://remitops.localhost/auth/callback",
)
# The API embeds every question (S2-8b). Nothing is sent with it here.
EMBEDDINGS = EmbeddingSettings(openai_api_key=SecretStr("sk-unit-test-only"))  # gitleaks:allow


@pytest.mark.parametrize(
    ("missing", "variable"),
    [
        ("session", "REMITOPS_SESSION__ENCRYPTION_KEY"),
        ("oidc", "REMITOPS_OIDC__ISSUER"),
    ],
)
def test_the_api_refuses_to_start_without_sign_in_settings(
    settings: Settings, missing: str, variable: str
) -> None:
    configured = {"session": SESSION, "oidc": OIDC}
    del configured[missing]

    with pytest.raises(RuntimeError, match=f"{variable} is not set"):
        create_app(settings.model_copy(update=configured))


def test_the_api_refuses_to_start_without_the_key_that_embeds_questions(
    settings: Settings,
) -> None:
    # Failing at the first search instead would leave a running API that cannot search.
    configured = settings.model_copy(update={"session": SESSION, "oidc": OIDC})

    with pytest.raises(RuntimeError, match="REMITOPS_EMBEDDINGS__OPENAI_API_KEY is not set"):
        create_app(configured)


def test_a_configured_api_starts_and_serves_logins_even_while_keycloak_is_down(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real clients, opened from the settings. Keycloak being down must not stop the API: people
    # who are already signed in can keep working.
    monkeypatch.setattr(health, "WARM_UP_TIMEOUT_SECONDS", 0.05)
    configured = {"session": SESSION, "oidc": OIDC, "embeddings": EMBEDDINGS}
    app = create_app(settings.model_copy(update=configured))

    with TestClient(app) as client:
        response = client.get("/auth/login")

    assert response.status_code == 503
    assert "Try again" in response.text


def test_the_api_starts_with_the_policy_file(settings: Settings) -> None:
    app = create_app(settings, checks={})

    assert app.state.policy == load_policy(Path("policy/policy.yaml"))


def test_the_api_refuses_to_start_with_an_invalid_policy(
    settings: Settings, tmp_path: Path
) -> None:
    # Not running is safer than running with rules nobody agreed to, or with none.
    path = tmp_path / "policy.yaml"
    path.write_text("version: oops", encoding="utf-8")

    with pytest.raises(PolicyError):
        create_app(settings.model_copy(update={"policy_path": path}), checks={})
