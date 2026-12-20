"""Typed settings: load from the environment, fail fast on bad values, never render secrets."""

import os

import pytest
from pydantic import ValidationError

from remitops.core.settings import Settings

BASE_ENV = {
    "REMITOPS_DB__APP_URL": "postgresql+psycopg://app:pw@localhost:5433/remitops",
    "REMITOPS_DB__MIGRATOR_URL": "postgresql+psycopg://mig:pw@localhost:5433/remitops",
    "REMITOPS_REDIS__CORE_URL": "redis://localhost:6379/0",
    "REMITOPS_REDIS__CACHE_URL": "redis://localhost:6380/0",
    "REMITOPS_GRAPH__URI": "bolt://localhost:7687",
    "REMITOPS_GRAPH__PASSWORD": "pw-local-only",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A clean, known environment: no REMITOPS_ variables leak in from the developer's shell."""
    for key in list(os.environ):
        if key.startswith("REMITOPS_"):
            monkeypatch.delenv(key)
    for key, value in BASE_ENV.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def load() -> Settings:
    """Build settings from the environment only, ignoring any local .env file."""
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_loads_nested_settings_from_environment(env: pytest.MonkeyPatch) -> None:
    settings = load()
    assert settings.env == "local"
    assert settings.db.pool_size == 5
    assert settings.redis.cache_url.get_secret_value().endswith(":6380/0")
    assert settings.graph.user == "neo4j"
    assert settings.telemetry.capture_content is False


def test_missing_required_setting_fails(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_DB__APP_URL")
    with pytest.raises(ValidationError, match="app_url"):
        load()


def test_rejects_database_url_without_psycopg_driver(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__APP_URL", "postgresql://app:pw@localhost/remitops")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()


def test_rejects_non_redis_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_REDIS__CORE_URL", "http://localhost:6379")
    with pytest.raises(ValidationError, match="redis://"):
        load()


def test_rejects_non_bolt_graph_uri(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_GRAPH__URI", "http://localhost:7474")
    with pytest.raises(ValidationError, match="bolt://"):
        load()


def test_secrets_are_not_rendered(env: pytest.MonkeyPatch) -> None:
    rendered = repr(load())
    assert "pw@" not in rendered
    assert "pw-local-only" not in rendered


def test_validation_errors_do_not_echo_secrets(env: pytest.MonkeyPatch) -> None:
    # A short URL so pydantic would print it whole if it echoed the input.
    env.setenv("REMITOPS_DB__APP_URL", "postgresql://a:s3cret@h/db")
    with pytest.raises(ValidationError) as error:
        load()
    assert "s3cret" not in str(error.value)


@pytest.mark.parametrize("shared_env", ["ci", "demo"])
def test_placeholder_secret_rejected_outside_local(
    env: pytest.MonkeyPatch, shared_env: str
) -> None:
    env.setenv("REMITOPS_ENV", shared_env)
    env.setenv("REMITOPS_GRAPH__PASSWORD", "change-me-local-only")
    with pytest.raises(ValidationError, match="placeholder"):
        load()


def test_placeholder_secret_allowed_locally(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_GRAPH__PASSWORD", "change-me-local-only")
    assert load().env == "local"


def test_migrator_url_is_optional_for_processes_that_do_not_migrate(
    env: pytest.MonkeyPatch,
) -> None:
    # The API must be able to run without the schema owner's credentials.
    env.delenv("REMITOPS_DB__MIGRATOR_URL")
    assert load().db.migrator_url is None


def test_requiring_a_missing_migrator_url_names_the_variable(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_DB__MIGRATOR_URL")
    with pytest.raises(RuntimeError, match="REMITOPS_DB__MIGRATOR_URL is not set"):
        load().db.require_migrator_url()


def test_migrator_url_is_still_validated_when_set(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__MIGRATOR_URL", "postgresql://mig:pw@localhost/remitops")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()
