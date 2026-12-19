"""Smoke test: the remitops package is installed and exposes its version."""

import remitops


def test_version_is_exposed() -> None:
    assert remitops.__version__ == "0.1.0"
