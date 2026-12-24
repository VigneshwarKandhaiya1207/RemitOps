"""The chunker's version changes whenever its output does (ADR-0005).

Stored chunks carry the version that made them, and a new version re-chunks every document. So
a change in behaviour under the same version would leave stale chunks in place without anyone
noticing. This test keeps the fixtures' chunks, as made by the current version, in a readable
snapshot: any change in the output fails until the version is raised and the snapshot recorded
again.

To record, after raising CHUNKER_VERSION (or the first time):

    uv run python tests/unit/knowledge/test_chunker_version.py

Recording refuses to replace a snapshot of the same version with different chunks.
"""

import json
import sys
from pathlib import Path
from typing import Any

from remitops.knowledge.chunking import CHUNKER_VERSION, chunk_document

FIXTURES = Path(__file__).parents[2] / "fixtures" / "runbooks"
SNAPSHOT = FIXTURES / "chunks.json"


def current() -> dict[str, list[dict[str, Any]]]:
    """Every fixture's chunks with the default limits, keyed by file name."""
    return {
        path.name: [
            {"ordinal": c.ordinal, "heading_path": list(c.heading_path), "content": c.content}
            for c in chunk_document(f"runbooks/{path.name}", path.read_text(encoding="utf-8"))
        ]
        for path in sorted(FIXTURES.glob("*.md"))
    }


def recorded() -> dict[str, Any]:
    assert SNAPSHOT.exists(), f"no snapshot: record one with python {Path(__file__).as_posix()}"
    snapshot: dict[str, Any] = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return snapshot


def test_the_snapshot_is_for_this_version() -> None:
    assert recorded()["version"] == CHUNKER_VERSION, "the version changed: record the snapshot"


def test_the_chunker_still_makes_the_recorded_chunks() -> None:
    assert current() == recorded()["documents"], (
        "the chunks changed: raise CHUNKER_VERSION, then record the snapshot"
    )


def test_every_fixture_is_chunked() -> None:
    # A fixture that yields nothing would make the snapshot prove nothing about it.
    assert all(current().values())


def record() -> int:
    documents = current()
    if SNAPSHOT.exists():
        old = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        if old["version"] == CHUNKER_VERSION and old["documents"] != documents:
            print(f"the chunks changed under version {CHUNKER_VERSION}: raise it first")
            return 1
    snapshot = {"version": CHUNKER_VERSION, "documents": documents}
    text = json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n"
    SNAPSHOT.write_text(text, encoding="utf-8", newline="\n")
    print(f"recorded {sum(map(len, documents.values()))} chunks for version {CHUNKER_VERSION}")
    return 0


if __name__ == "__main__":
    sys.exit(record())
