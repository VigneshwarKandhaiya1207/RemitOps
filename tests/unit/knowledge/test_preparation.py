"""Preparing a file for storage, and matching its new rows to the stored ones (ADR-0005, 0007).

A file is redacted whole, then titled, split into sections, chunks and code units from the
redacted text, so nothing personal is stored anywhere. Each is hashed over its heading path and
content, as a chunk is embedded. When a document is chunked again, each kind is matched to the
stored rows by that hash, so an unchanged chunk keeps its row, its ID and, later, its embeddings,
and an unchanged section or code unit keeps the ID its chunks link to.
"""

import hashlib
import uuid
from pathlib import Path

import pytest

from remitops.core.settings import KnowledgeSettings
from remitops.harness.redaction import RedactionError, load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION, ChunkLimits, ChunkLinks, CodeRef
from remitops.knowledge.github import FetchedFile
from remitops.knowledge.preparation import (
    Links,
    PreparedChunk,
    PreparedCodeUnit,
    PreparedSection,
    Preparer,
    Reconciliation,
    Stored,
    chunking_key,
    preparer,
    reconcile,
    stale,
    wanted_links,
)

DETECTORS = Path(__file__).parents[3] / "guardrails" / "redaction.yaml"
REDACTOR = load_redactor(DETECTORS)
ARROW = " \u203a "  # the heading path's separator


def fetched(text: str, path: str = "runbooks/page.md", content_hash: str = "0" * 64) -> FetchedFile:
    return FetchedFile(
        path, text, content_hash, title="the fetcher's title, from the raw text", blob_sha="1" * 40
    )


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
    prepared = Preparer(REDACTOR).prepare(fetched("# Only a title\n"))

    assert (prepared.sections, prepared.chunks, prepared.code_units, prepared.links) == (
        (),
        (),
        (),
        (),
    )


FIX = (
    "# Fix pods\n\n## Fix\n\nRun this:\n\n```sh\nkubectl delete pod web\n```\n\n"
    "Then wait a minute.\n\n## Check\n\nWatch the pods.\n"
)
CODE = "```sh\nkubectl delete pod web\n```"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_a_file_gives_its_sections_and_code_units_each_hashed_like_a_chunk() -> None:
    prepared = Preparer(REDACTOR).prepare(fetched(FIX))

    fix, check = f"Fix pods{ARROW}Fix", f"Fix pods{ARROW}Check"
    assert prepared.sections == (
        PreparedSection(
            ordinal=0,
            heading_path=("Fix pods", "Fix"),
            heading_text=fix,
            content=f"Run this:\n\n{CODE}\n\nThen wait a minute.",
            content_hash=sha256(f"{fix}\n\nRun this:\n\n{CODE}\n\nThen wait a minute."),
        ),
        PreparedSection(
            ordinal=1,
            heading_path=("Fix pods", "Check"),
            heading_text=check,
            content="Watch the pods.",
            content_hash=sha256(f"{check}\n\nWatch the pods."),
        ),
    )
    assert prepared.code_units == (
        PreparedCodeUnit(
            ordinal=0,
            section=0,
            steps=(),
            lead_in="Run this:",
            code=CODE,
            output="",
            content_hash=sha256(f"{fix}\n\nRun this:\n\n{CODE}"),  # under its section's path
        ),
    )


def test_each_chunk_names_the_sections_it_covers_and_the_code_it_holds() -> None:
    prepared = Preparer(REDACTOR).prepare(fetched(FIX))  # both sections short: one chunk

    assert len(prepared.chunks) == 1
    assert prepared.links == (ChunkLinks(sections=(0, 1), code=(CodeRef(0, 1, 1),)),)


def test_sections_and_code_units_are_made_from_the_redacted_text() -> None:
    text = "# Page\n\n## Step\n\nMail jane.doe@acme.io:\n\n```sh\nmail jane.doe@acme.io\n```\n"

    prepared = Preparer(REDACTOR).prepare(fetched(text))

    assert prepared.sections and prepared.code_units
    assert "jane.doe" not in repr((prepared.sections, prepared.code_units))
    assert prepared.redacted == {"email": 2}


# --- Matching new chunks to stored ones ---------------------------------------------------------


def new(*hashes: str) -> list[PreparedChunk]:
    return [PreparedChunk(i, ("T",), "T", f"text {h}", h) for i, h in enumerate(hashes)]


def old(*hashes: str) -> list[Stored]:
    return [Stored(uuid.uuid4(), i, h) for i, h in enumerate(hashes)]


def test_unchanged_chunks_are_kept_where_they_are() -> None:
    stored = old("a", "b")

    assert reconcile(stored, new("a", "b")) == Reconciliation(
        moved=(), kept=((stored[0].id, 0), (stored[1].id, 1)), added=(), removed=()
    )


def test_an_edited_chunk_is_replaced_and_the_others_kept() -> None:
    stored = old("a", "b", "c")
    fresh = new("a", "B", "c")

    assert reconcile(stored, fresh) == Reconciliation(
        moved=(),
        kept=((stored[0].id, 0), (stored[2].id, 2)),
        added=(fresh[1],),
        removed=(stored[1].id,),
    )


def test_a_chunk_that_moved_keeps_its_row_with_its_new_place() -> None:
    stored = old("a", "b", "c")

    assert reconcile(stored, new("a", "c", "b")) == Reconciliation(
        moved=((stored[2].id, 1), (stored[1].id, 2)),
        kept=((stored[0].id, 0), (stored[2].id, 1), (stored[1].id, 2)),
        added=(),
        removed=(),
    )


def test_a_chunk_inserted_before_others_moves_them_down() -> None:
    stored = old("a", "b")
    fresh = new("x", "a", "b")

    assert reconcile(stored, fresh) == Reconciliation(
        moved=((stored[0].id, 1), (stored[1].id, 2)),
        kept=((stored[0].id, 1), (stored[1].id, 2)),
        added=(fresh[0],),
        removed=(),
    )


def test_identical_chunks_are_matched_in_order() -> None:
    stored = old("n", "o", "n")

    result = reconcile(stored, new("o", "n"))

    # "o" keeps its row; the one "n" left takes the first stored "n"; the second goes.
    assert result == Reconciliation(
        moved=((stored[1].id, 0), (stored[0].id, 1)),
        kept=((stored[1].id, 0), (stored[0].id, 1)),
        added=(),
        removed=(stored[2].id,),
    )


def test_a_new_document_adds_every_chunk() -> None:
    fresh = new("a", "b")

    assert reconcile([], fresh) == Reconciliation(moved=(), kept=(), added=tuple(fresh), removed=())


def test_a_document_with_no_chunks_left_removes_them_all() -> None:
    stored = old("a", "b")

    assert reconcile(stored, []) == Reconciliation(
        moved=(), kept=(), added=(), removed=(stored[0].id, stored[1].id)
    )


def test_sections_and_code_units_are_matched_the_same_way() -> None:
    stored = old("s", "t")
    sections = [PreparedSection(i, ("T",), "T", f"text {h}", h) for i, h in enumerate("ts")]
    units = [PreparedCodeUnit(0, 1, (), "", "```\nx\n```", "", "t")]

    assert reconcile(stored, sections) == Reconciliation(
        moved=((stored[1].id, 0), (stored[0].id, 1)),
        kept=((stored[1].id, 0), (stored[0].id, 1)),
        added=(),
        removed=(),
    )
    assert reconcile(stored, units) == Reconciliation(
        moved=((stored[1].id, 0),), kept=((stored[1].id, 0),), added=(), removed=(stored[0].id,)
    )


# --- Links: which sections a chunk covers and which code it holds ------------------------------

CHUNK = [uuid.uuid4() for _ in range(3)]
SECTION = [uuid.uuid4() for _ in range(3)]
UNIT = [uuid.uuid4() for _ in range(2)]


def test_the_links_name_rows_by_their_ids() -> None:
    links = (
        ChunkLinks(sections=(0, 1), code=(CodeRef(0, 1, 1),)),  # a merged chunk
        ChunkLinks(sections=(2,), code=(CodeRef(1, 1, 2),)),  # code cut in two
        ChunkLinks(sections=(2,), code=(CodeRef(1, 2, 2),)),
    )

    found = wanted_links(
        links,
        chunks=dict(enumerate(CHUNK)),
        sections=dict(enumerate(SECTION)),
        code_units=dict(enumerate(UNIT)),
    )

    assert found == Links(
        sections=frozenset(
            {
                (CHUNK[0], SECTION[0]),
                (CHUNK[0], SECTION[1]),
                (CHUNK[1], SECTION[2]),
                (CHUNK[2], SECTION[2]),
            }
        ),
        code=frozenset(
            {(CHUNK[0], UNIT[0], 1, 1), (CHUNK[1], UNIT[1], 1, 2), (CHUNK[2], UNIT[1], 2, 2)}
        ),
    )


def test_a_chunk_without_code_links_only_its_sections() -> None:
    found = wanted_links(
        (ChunkLinks(sections=(0,), code=()),),
        chunks={0: CHUNK[0]},
        sections={0: SECTION[0]},
        code_units={},
    )

    assert found == Links(sections=frozenset({(CHUNK[0], SECTION[0])}), code=frozenset())


def test_a_link_to_a_row_that_has_no_id_is_refused() -> None:
    # Every section, chunk and code unit is stored before it is linked; a gap is a bug.
    with pytest.raises(KeyError):
        wanted_links(
            (ChunkLinks(sections=(1,), code=()),),
            chunks={0: CHUNK[0]},
            sections={0: SECTION[0]},
            code_units={},
        )
