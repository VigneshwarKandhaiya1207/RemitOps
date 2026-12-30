"""Ingestion's plain decisions, without a database: what changed, and which source to ingest.

A document is known by its path within its source. Comparing the files fetched at the pinned
commit with the documents stored decides everything a run writes, so it is tested on its own.
"""

from pathlib import Path

import pytest
import yaml

from remitops.knowledge.github import FetchedFile
from remitops.knowledge.ingest import IngestError, Plan, compare, load_source
from remitops.knowledge.sources import SourcesError

A = "a" * 64
B = "b" * 64


def file(path: str, content_hash: str = A) -> FetchedFile:
    return FetchedFile(path, f"# {path}\n", content_hash, path, blob_sha="1" * 40)


# --- What changed ------------------------------------------------------------------------------


def test_on_the_first_run_every_file_is_added() -> None:
    plan = compare([file("runbooks/b.md"), file("runbooks/a.md")], {})

    assert plan == Plan(added=(file("runbooks/a.md"), file("runbooks/b.md")))


def test_a_file_with_the_stored_hash_is_left_alone() -> None:
    plan = compare([file("runbooks/a.md")], {"runbooks/a.md": A})

    assert plan == Plan(unchanged=("runbooks/a.md",))


def test_a_file_with_another_hash_has_changed() -> None:
    plan = compare([file("runbooks/a.md", B)], {"runbooks/a.md": A})

    assert plan == Plan(changed=(file("runbooks/a.md", B),))


def test_a_document_whose_file_is_gone_is_removed() -> None:
    plan = compare([file("runbooks/a.md")], {"runbooks/a.md": A, "runbooks/old.md": A})

    assert plan == Plan(removed=("runbooks/old.md",), unchanged=("runbooks/a.md",))


def test_a_renamed_file_is_a_removal_and_an_addition() -> None:
    # A document is known by its path: the same text under another name is another document.
    plan = compare([file("runbooks/new.md")], {"runbooks/old.md": A})

    assert plan == Plan(added=(file("runbooks/new.md"),), removed=("runbooks/old.md",))


def test_a_file_not_downloaded_is_unchanged_never_removed() -> None:
    # Its blob hash matched the stored one, so the fetcher left it out (ADR-0005, decision 3).
    stored = {"runbooks/a.md": A, "runbooks/b.md": A, "runbooks/gone.md": A}

    plan = compare([file("runbooks/a.md")], stored, not_downloaded=["runbooks/b.md"])

    assert plan.unchanged == ("runbooks/a.md", "runbooks/b.md")
    assert plan.removed == ("runbooks/gone.md",)
    assert (plan.added, plan.changed) == ((), ())


def test_every_list_is_in_path_order() -> None:
    stored = {"runbooks/d.md": A, "runbooks/c.md": A, "runbooks/f.md": A, "runbooks/e.md": A}
    fetched = [
        file("runbooks/h.md"),
        file("runbooks/f.md", B),
        file("runbooks/g.md"),
        file("runbooks/d.md", B),
        file("runbooks/e.md"),
    ]

    plan = compare(fetched, stored)

    assert [f.path for f in plan.added] == ["runbooks/g.md", "runbooks/h.md"]
    assert [f.path for f in plan.changed] == ["runbooks/d.md", "runbooks/f.md"]
    assert plan.removed == ("runbooks/c.md",)
    assert plan.unchanged == ("runbooks/e.md",)


# --- Which source ------------------------------------------------------------------------------


@pytest.fixture
def sources_file(tmp_path: Path) -> Path:
    entry = {
        "name": "storefront-runbooks",
        "kind": "internal",
        "repository": "example-org/storefront-runbooks",
        "commit": "0123456789abcdef0123456789abcdef01234567",
        "folder": "runbooks",
        "owner_team": "storefront",
        "classification": "internal",
        "readers": {"teams": ["storefront"]},
    }
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"sources": [entry]}), encoding="utf-8")
    return path


def test_a_source_is_found_by_its_name(sources_file: Path) -> None:
    assert load_source(sources_file, "storefront-runbooks").folder == "runbooks"


def test_a_name_the_file_does_not_declare_is_refused_for_good(sources_file: Path) -> None:
    with pytest.raises(IngestError) as refused:
        load_source(sources_file, "payments-runbooks")

    assert refused.value.temporary is False  # trying again cannot make it declared
    assert "payments-runbooks" in str(refused.value)


def test_a_file_that_does_not_load_is_refused(tmp_path: Path) -> None:
    broken = tmp_path / "sources.yaml"
    broken.write_text("sources: [", encoding="utf-8")

    with pytest.raises(SourcesError):
        load_source(broken, "storefront-runbooks")
