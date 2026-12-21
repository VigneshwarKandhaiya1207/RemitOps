"""The deployment step that records the policy. Its database side is in tests/integration."""

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from remitops.core.settings import Settings
from remitops.harness import policy_versions


def test_an_invalid_policy_stops_the_deployment(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text("version: oops", encoding="utf-8")
    invalid = settings.model_copy(update={"policy_path": path})
    monkeypatch.setattr(policy_versions, "get_settings", lambda: invalid)

    with capture_logs() as logs, pytest.raises(SystemExit) as stopped:
        policy_versions.main()

    assert stopped.value.code == 1  # the next service waits for this step to succeed
    assert any(str(path) in str(line.get("reason")) for line in logs)
