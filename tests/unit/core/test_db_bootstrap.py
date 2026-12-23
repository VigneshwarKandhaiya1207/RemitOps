"""Bootstrap settings: administrator credentials are validated and never shown."""

import os

import pytest
from pydantic import ValidationError

from remitops.core.db_bootstrap import BootstrapSettings

BASE_ENV = {
    "REMITOPS_BOOTSTRAP_ADMIN_URL": "postgresql+psycopg://postgres:adm1n-pw@localhost:5433/db",
    "REMITOPS_BOOTSTRAP_MIGRATOR_PASSWORD": "migrator-pw-0001",
    "REMITOPS_BOOTSTRAP_APP_PASSWORD": "app-pw-000000001",
    "REMITOPS_BOOTSTRAP_INGEST_PASSWORD": "ingest-pw-0000001",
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


def load() -> BootstrapSettings:
    return BootstrapSettings(_env_file=None)  # type: ignore[call-arg]


def test_loads_from_environment(env: pytest.MonkeyPatch) -> None:
    settings = load()
    assert settings.admin_url.get_secret_value().startswith("postgresql+psycopg://postgres:")
    assert settings.migrator_password.get_secret_value() == "migrator-pw-0001"
    assert settings.app_password.get_secret_value() == "app-pw-000000001"
    assert settings.ingest_password.get_secret_value() == "ingest-pw-0000001"


def test_rejects_admin_url_without_psycopg_driver(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_BOOTSTRAP_ADMIN_URL", "postgresql://postgres:pw@localhost/postgres")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        load()


@pytest.mark.parametrize("role", ["MIGRATOR", "APP", "INGEST"])
def test_rejects_short_role_password(env: pytest.MonkeyPatch, role: str) -> None:
    env.setenv(f"REMITOPS_BOOTSTRAP_{role}_PASSWORD", "short")
    with pytest.raises(ValidationError, match=f"{role.lower()}_password"):
        load()


def test_the_ingest_password_is_required(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_BOOTSTRAP_INGEST_PASSWORD")
    with pytest.raises(ValidationError, match="ingest_password"):
        load()


@pytest.mark.parametrize(
    ("role", "copied_from"),
    [("APP", "MIGRATOR"), ("INGEST", "MIGRATOR"), ("INGEST", "APP")],
)
def test_rejects_the_same_password_for_two_roles(
    env: pytest.MonkeyPatch, role: str, copied_from: str
) -> None:
    # With a shared password, one role's credentials would also log in as the other.
    copied = BASE_ENV[f"REMITOPS_BOOTSTRAP_{copied_from}_PASSWORD"]
    env.setenv(f"REMITOPS_BOOTSTRAP_{role}_PASSWORD", copied)
    with pytest.raises(ValidationError, match="must differ"):
        load()


def test_secrets_are_never_shown(env: pytest.MonkeyPatch) -> None:
    assert "adm1n-pw" not in repr(load())
    assert "migrator-pw-0001" not in repr(load())
    assert "ingest-pw-0000001" not in repr(load())

    env.setenv("REMITOPS_BOOTSTRAP_ADMIN_URL", "postgresql://a:adm1n-pw@h/db")
    with pytest.raises(ValidationError) as error:
        load()
    assert "adm1n-pw" not in str(error.value)
