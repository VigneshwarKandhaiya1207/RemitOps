"""The redaction version changes whenever what is redacted does (ADR-0005).

Stored chunks record the redaction version that cleaned them, and a new version redacts every
document again. So a change in what is redacted under the same version would leave text cleaned
the old way in place. This test keeps the redacted fixtures, as the current detectors leave
them, in a readable snapshot: any change fails until the version in guardrails/redaction.yaml
is raised and the snapshot recorded again.

To record, after raising the version (or the first time):

    uv run python tests/unit/harness/test_redaction_version.py

Recording refuses to replace a snapshot of the same version with different output.
"""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from remitops.harness.redaction import load_redactor

ROOT = Path(__file__).parents[3]
SHIPPED = load_redactor(ROOT / "guardrails" / "redaction.yaml")
FIXTURES = ROOT / "tests" / "fixtures" / "redaction"
SNAPSHOT = FIXTURES / "redacted.json"
RUNBOOKS = sorted((ROOT / "tests" / "fixtures" / "runbooks").glob("*.md"))


def current() -> dict[str, dict[str, Any]]:
    """Every fixture as the shipped detectors leave it, keyed by file name."""
    documents: dict[str, dict[str, Any]] = {}
    for path in sorted(FIXTURES.glob("*.md")):
        redacted = SHIPPED.redact(path.read_text(encoding="utf-8"))
        documents[path.name] = {"text": redacted.text, "counts": redacted.counts}
    return documents


def recorded() -> dict[str, Any]:
    assert SNAPSHOT.exists(), f"no snapshot: record one with python {Path(__file__).as_posix()}"
    snapshot: dict[str, Any] = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return snapshot


def test_the_snapshot_is_for_this_version() -> None:
    assert recorded()["version"] == SHIPPED.version, "the version changed: record the snapshot"


def test_the_detectors_still_redact_what_was_recorded() -> None:
    assert current() == recorded()["documents"], (
        "what is redacted changed: raise the version in guardrails/redaction.yaml, then record"
    )


def test_every_fixture_has_something_redacted() -> None:
    # A fixture with nothing in it would make the snapshot prove nothing.
    assert all(document["counts"] for document in current().values())


@pytest.mark.parametrize("path", RUNBOOKS, ids=[path.name for path in RUNBOOKS])
def test_the_sample_runbooks_have_nothing_to_redact(path: Path) -> None:
    # Ordinary runbooks: commands, addresses, versions and hashes, and no personal data.
    text = path.read_text(encoding="utf-8")

    assert SHIPPED.redact(text).text == text


def record() -> int:
    documents = current()
    if SNAPSHOT.exists():
        old = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        if old["version"] == SHIPPED.version and old["documents"] != documents:
            print(f"what is redacted changed under version {SHIPPED.version}: raise it first")
            return 1
    snapshot = {"version": SHIPPED.version, "documents": documents}
    text = json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"
    SNAPSHOT.write_text(text, encoding="utf-8", newline="\n")
    print(f"recorded {len(documents)} redacted fixtures for version {SHIPPED.version}")
    return 0


if __name__ == "__main__":
    sys.exit(record())
