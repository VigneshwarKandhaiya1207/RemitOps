"""Preparing a file for storage, and matching its new chunks to the stored ones (ADR-0005).

A file is redacted whole, then titled and chunked from the redacted text, so nothing personal is
stored anywhere. Each chunk is hashed over the exact text that is embedded. When a document is
chunked again, chunks are matched to the stored ones by that hash, so an unchanged chunk keeps
its row, its ID and, later, its embeddings.
"""

import hashlib
import uuid
from pathlib import Path

import pytest

from remitops.core.settings import KnowledgeSettings
from remitops.harness.redaction import RedactionError, load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION, ChunkLimits
from remitops.knowledge.github import FetchedFile
from remitops.knowledge.preparation import (
    PreparedChunk,
    Preparer,
    Reconciliation,
    StoredChunk,
    chunking_key,
    preparer,
    reconcile,
    stale,
)

DETECTORS = Path(__file__).parents[3] / "guardrails" / "redaction.yaml"
REDACTOR = load_redactor(DETECTORS)
ARROW = " \u203a "  # the heading path's separator


def fetched(text: str, path: str = "runbooks/page.md", content_hash: str = "0" * 64) -> FetchedFile:
    return FetchedFile(path, text, content_hash, title="the fetcher's title, from the raw text")


# --- Keys: what a document's chunks were made with ---------------------------------------------


def test_the_chunking_key_names_the_version_the_limits_and_the_token_counter() -> None:
    assert chunking_key(ChunkLimits()) == (
        f"chunker={CHUNKER_VERSION};target=500;overlap=0.15;merge=100;code=1500;tokens=estimate"
    )


def test_any_change_to_the_limits_changes_the_key() -> None:
    keys = {
        chunking_key(ChunkLimits()),
        chunking_key(ChunkLimits(target_tokens=300)),
        chunking_key(ChunkLimits(overlap=0.1)),
        chunking_key(ChunkLimits(merge_below_tokens=0)),
        chunking_key(ChunkLimits(code_max_tokens=2000)),
        chunking_key(ChunkLimits(), tokens="another-tokenizer"),
    }
    assert len(keys) == 6


def test_the_preparer_carries_both_keys() -> None:
    prepared_by = Preparer(REDACTOR, ChunkLimits(merge_below_tokens=0))

    assert prepared_by.chunking == (
        f"chunker={CHUNKER_VERSION};target=500;overlap=0.15;merge=0;code=1500;tokens=estimate"
    )
    assert prepared_by.redaction == REDACTOR.version


def test_the_preparer_is_built_from_the_settings() -> None:
    built = preparer(
        KnowledgeSettings(chunk_target_tokens=300, chunk_code_max_tokens=900), DETECTORS
    )

    assert built.chunking == (
        f"chunker={CHUNKER_VERSION};target=300;overlap=0.15;merge=100;code=900;tokens=estimate"
    )
    assert built.redaction == REDACTOR.version


def test_a_detectors_file_that_cannot_be_trusted_stops_the_preparer(tmp_path: Path) -> None:
    broken = tmp_path / "redaction.yaml"
    broken.write_text('version: "1"\ndetectors: []\n')

    with pytest.raises(RedactionError):
        preparer(KnowledgeSettings(), broken)


def test_files_whose_chunks_were_made_with_other_keys_are_stale() -> None:
    keys = ("chunker=1;target=500", "1")
    files = [fetched("a", "a.md"), fetched("b", "b.md"), fetched("c", "c.md"), fetched("d", "d.md")]
    stored = {
        "a.md": keys,  # made with these keys
        "b.md": ("chunker=1;target=300", "1"),  # other limits
        "c.md": ("chunker=1;target=500", "0"),  # another redaction version
        "d.md": (None, None),  # never chunked, as before migration 0009
    }

    assert [f.path for f in stale(files, stored, keys)] == ["b.md", "c.md", "d.md"]


# --- Preparing a file ----------------------------------------------------------------------------


def test_a_file_is_redacted_before_it_is_titled_and_chunked() -> None:
    text = "# Page jane.doe@acme.io\n\n## Step\n\nMail jane.doe@acme.io now.\n"

    prepared = Preparer(REDACTOR).prepare(fetched(text))

    title = "Page [REDACTED:email]"
    embedded = f"{title}{ARROW}Step\n\nMail [REDACTED:email] now."
    assert prepared.title == title
    assert prepared.chunks == (
        PreparedChunk(
            ordinal=0,
            heading_path=(title, "Step"),
            heading_text=f"{title}{ARROW}Step",
            content="Mail [REDACTED:email] now.",
            content_hash=hashlib.sha256(embedded.encode()).hexdigest(),
        ),
    )
    assert prepared.redacted == {"email": 2}


def test_preparing_the_same_file_twice_gives_the_same_chunks() -> None:
    text = "# A\n\n## B\n\nOne.\n\n## C\n\nTwo.\n"
    each = Preparer(REDACTOR, ChunkLimits(merge_below_tokens=0))

    assert each.prepare(fetched(text)) == each.prepare(fetched(text))


def test_a_file_without_text_has_no_chunks() -> None:
    assert Preparer(REDACTOR).prepare(fetched("# Only a title\n")).chunks == ()


# --- Matching new chunks to stored ones ---------------------------------------------------------


def new(*hashes: str) -> list[PreparedChunk]:
    return [PreparedChunk(i, ("T",), "T", f"text {h}", h) for i, h in enumerate(hashes)]


def old(*hashes: str) -> list[StoredChunk]:
    return [StoredChunk(uuid.uuid4(), i, h) for i, h in enumerate(hashes)]


def test_unchanged_chunks_are_kept_where_they_are() -> None:
    assert reconcile(old("a", "b"), new("a", "b")) == Reconciliation(
        moved=(), kept=2, added=(), removed=()
    )


def test_an_edited_chunk_is_replaced_and_the_others_kept() -> None:
    stored = old("a", "b", "c")
    fresh = new("a", "B", "c")

    assert reconcile(stored, fresh) == Reconciliation(
        moved=(), kept=2, added=(fresh[1],), removed=(stored[1].id,)
    )


def test_a_chunk_that_moved_keeps_its_row_with_its_new_place() -> None:
    stored = old("a", "b", "c")

    assert reconcile(stored, new("a", "c", "b")) == Reconciliation(
        moved=((stored[2].id, 1), (stored[1].id, 2)), kept=3, added=(), removed=()
    )


def test_a_chunk_inserted_before_others_moves_them_down() -> None:
    stored = old("a", "b")
    fresh = new("x", "a", "b")

    assert reconcile(stored, fresh) == Reconciliation(
        moved=((stored[0].id, 1), (stored[1].id, 2)), kept=2, added=(fresh[0],), removed=()
    )


def test_identical_chunks_are_matched_in_order() -> None:
    stored = old("n", "o", "n")

    result = reconcile(stored, new("o", "n"))

    # "o" keeps its row; the one "n" left takes the first stored "n"; the second goes.
    assert result == Reconciliation(
        moved=((stored[1].id, 0), (stored[0].id, 1)), kept=2, added=(), removed=(stored[2].id,)
    )


def test_a_new_document_adds_every_chunk() -> None:
    fresh = new("a", "b")

    assert reconcile([], fresh) == Reconciliation(moved=(), kept=0, added=tuple(fresh), removed=())


def test_a_document_with_no_chunks_left_removes_them_all() -> None:
    stored = old("a", "b")

    assert reconcile(stored, []) == Reconciliation(
        moved=(), kept=0, added=(), removed=(stored[0].id, stored[1].id)
    )
