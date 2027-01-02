"""The Data API boundary check's report and command (S2-15): what it prints and how it exits.

The checks themselves run against a real Postgres (tests/integration/test_data_api_boundary.py).
"""

import pytest
from pydantic import ValidationError

from remitops.core.data_api_boundary import (
    BoundarySettings,
    Finding,
    Report,
    Skipped,
    exit_code,
    render,
)

FINDING = Finding("anon", "table remitops.documents", "SELECT")
SKIPPED = Skipped("exposed schemas", "no authenticator role: not a Supabase database")
URL = "postgresql+psycopg://postgres:secret-admin-password@db.example:5432/postgres"


def test_a_report_without_findings_exits_zero_even_with_checks_skipped() -> None:
    assert exit_code(Report(findings=(), skipped=(SKIPPED,), tried_as=("anon",))) == 0


def test_a_report_with_a_finding_exits_non_zero() -> None:
    assert exit_code(Report(findings=(FINDING,), skipped=(), tried_as=())) == 1


def test_the_rendered_report_names_each_finding_and_each_skipped_check() -> None:
    text = render(Report(findings=(FINDING,), skipped=(SKIPPED,), tried_as=("anon",)))

    assert "anon" in text
    assert "table remitops.documents" in text
    assert "SELECT" in text
    assert "exposed schemas" in text
    assert "no authenticator role" in text


def test_a_clean_report_says_so_and_still_lists_what_was_skipped() -> None:
    text = render(Report(findings=(), skipped=(SKIPPED,), tried_as=("anon",)))

    assert "no finding" in text.lower()
    assert "exposed schemas" in text


def test_the_command_needs_only_the_admin_url(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MIGRATOR_PASSWORD", "APP_PASSWORD", "INGEST_PASSWORD"):
        monkeypatch.delenv(f"REMITOPS_BOOTSTRAP_{name}", raising=False)
    monkeypatch.setenv("REMITOPS_BOOTSTRAP_ADMIN_URL", URL)

    settings = BoundarySettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.conninfo().startswith("postgresql://")
    assert "secret-admin-password" not in repr(settings)


def test_the_command_refuses_a_url_without_the_psycopg_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REMITOPS_BOOTSTRAP_ADMIN_URL", URL.replace("+psycopg", ""))

    with pytest.raises(ValidationError) as refused:
        BoundarySettings(_env_file=None)  # type: ignore[call-arg]

    assert "secret-admin-password" not in str(refused.value)
