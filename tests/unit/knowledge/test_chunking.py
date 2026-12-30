"""Heading-aware chunking (ADR-0004): sections stay whole, code and steps are never cut.

Most tests count characters instead of tokens (count=len), so the arithmetic behind each
expected split can be checked by hand.
"""

import pytest

from remitops.knowledge.chunking import (
    CHUNKER_VERSION,
    Chunk,
    ChunkLimits,
    chunk_document,
    embedded_text,
    estimate_tokens,
)

NO_MERGE = ChunkLimits(merge_below_tokens=0)


def contents(chunks: tuple[Chunk, ...]) -> list[str]:
    return [chunk.content for chunk in chunks]


# --- Counting and limits -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "tokens"),
    [("", 0), ("abc", 1), ("abcd", 2), ("a" * 300, 100), ("é", 1), ("ééé", 2)],
)
def test_the_estimate_is_one_token_per_three_bytes_rounded_up(text: str, tokens: int) -> None:
    # Bytes, not characters: "é" is two bytes in UTF-8.
    assert estimate_tokens(text) == tokens


def test_the_default_limits_are_the_adr_starting_values() -> None:
    assert ChunkLimits() == ChunkLimits(
        target_tokens=500, overlap=0.15, merge_below_tokens=100, code_max_tokens=1500
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"target_tokens": 0},
        {"overlap": -0.1},
        {"overlap": 0.5},
        {"merge_below_tokens": -1},
        {"merge_below_tokens": 500},
        {"code_max_tokens": 499},
    ],
    ids=[
        "no-target",
        "negative-overlap",
        "half-overlap",
        "negative-merge",
        "merge-at-target",
        "ceiling-below-target",
    ],
)
def test_limits_that_cannot_work_are_refused(changes: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        ChunkLimits(**changes)  # type: ignore[arg-type]


def test_the_version_is_recorded_as_a_string() -> None:
    assert CHUNKER_VERSION == "5"


def test_the_embedded_text_is_the_heading_path_then_the_content() -> None:
    chunk = Chunk(ordinal=0, heading_path=("TargetDown", "Impact"), content="Metrics are missing.")
    # The separator is " \u203a ", a right-pointing angle quotation mark between spaces.
    assert embedded_text(chunk) == "TargetDown \u203a Impact\n\nMetrics are missing."


# --- Titles and heading paths ------------------------------------------------------------------

RUNBOOK = """# KubePodCrashLooping

## Impact

Pods restart.

## Diagnosis

Check the logs.
"""


def test_a_heading_equal_to_the_title_is_not_repeated() -> None:
    chunks = chunk_document("alerts/KubePodCrashLooping.md", RUNBOOK, limits=NO_MERGE)

    assert chunks == (
        Chunk(0, ("KubePodCrashLooping", "Impact"), "Pods restart."),
        Chunk(1, ("KubePodCrashLooping", "Diagnosis"), "Check the logs."),
    )


@pytest.mark.parametrize("heading", ["TargetDown", "Target Down", "target down", "TARGETDOWN"])
def test_a_heading_that_differs_from_the_title_only_in_spaces_or_case_is_the_title(
    heading: str,
) -> None:
    # Runbooks often pair "title: Target Down" in front matter with "# TargetDown".
    doc = f"---\ntitle: Target Down\n---\n\n# {heading}\n\n## Mitigation\n\nFix the target.\n"

    assert chunk_document("TargetDown.md", doc) == (
        Chunk(0, ("Target Down", "Mitigation"), "Fix the target."),
    )


def test_a_different_level_one_heading_stays_in_the_path() -> None:
    doc = "---\ntitle: Target Down\n---\n\n# Targets\n\nSome text.\n"

    assert chunk_document("TargetDown.md", doc) == (
        Chunk(0, ("Target Down", "Targets"), "Some text."),
    )


def test_the_title_comes_from_the_front_matter_which_is_never_chunked() -> None:
    page = """---
title: Debug Running Pods
reviewers:
- reviewer-one
weight: 10
---
This page explains how to debug Pods.

## Examining pod logs

Run kubectl logs.
"""
    chunks = chunk_document("tasks/debug-pods.md", page, limits=NO_MERGE)

    assert chunks == (
        Chunk(0, ("Debug Running Pods",), "This page explains how to debug Pods."),
        Chunk(1, ("Debug Running Pods", "Examining pod logs"), "Run kubectl logs."),
    )
    assert not any("reviewer" in embedded_text(chunk) for chunk in chunks)


def test_a_file_without_headings_is_one_section_named_after_the_file() -> None:
    chunks = chunk_document("notes/plain.md", "Just some text.\n\nMore text.\n")

    assert chunks == (Chunk(0, ("plain",), "Just some text.\n\nMore text."),)


def test_headings_below_level_three_stay_in_the_text() -> None:
    doc = """# Runbook

## Diagnosis

### Check the node

#### On OpenShift

Run oc get nodes.
"""
    chunks = chunk_document("r.md", doc, limits=NO_MERGE)

    assert chunks == (
        Chunk(
            0,
            ("Runbook", "Diagnosis", "Check the node"),
            "#### On OpenShift\n\nRun oc get nodes.",
        ),
    )


def test_an_underlined_heading_is_a_heading() -> None:
    chunks = chunk_document("x/setext.md", "Diagnosis\n---------\n\nLook at events.\n")

    assert chunks == (Chunk(0, ("setext", "Diagnosis"), "Look at events."),)


def test_a_hash_inside_a_code_block_is_not_a_heading() -> None:
    fence = '```shell\n# delete the stuck pod\noc delete pod "$POD"\n```'
    doc = f"# Runbook\n\n## Mitigation\n\n{fence}\n"

    assert chunk_document("r.md", doc) == (Chunk(0, ("Runbook", "Mitigation"), fence),)


def test_windows_line_endings_give_the_same_chunks() -> None:
    assert chunk_document("r.md", RUNBOOK.replace("\n", "\r\n")) == chunk_document("r.md", RUNBOOK)


@pytest.mark.parametrize(
    "doc", ["", "\n\n", "---\ntitle: Empty\n---\n", "# Only a title\n\n## And a heading\n"]
)
def test_a_document_without_text_has_no_chunks(doc: str) -> None:
    assert chunk_document("empty.md", doc) == ()


# --- Merging short sections --------------------------------------------------------------------


def test_a_short_section_is_merged_with_its_next_sibling() -> None:
    # The one-line Impact joins Diagnosis under their parent, headings kept in the text.
    assert chunk_document("alerts/KubePodCrashLooping.md", RUNBOOK) == (
        Chunk(
            0,
            ("KubePodCrashLooping",),
            "## Impact\n\nPods restart.\n\n## Diagnosis\n\nCheck the logs.",
        ),
    )


def test_a_short_section_is_not_merged_across_parents() -> None:
    doc = """# R

## Diagnosis

Short.

### Pods

Check pods.

## Mitigation

Restart.
"""
    assert chunk_document("r.md", doc) == (
        Chunk(0, ("R", "Diagnosis"), "Short."),
        Chunk(1, ("R", "Diagnosis", "Pods"), "Check pods."),
        Chunk(2, ("R", "Mitigation"), "Restart."),
    )


SIBLINGS = "# R\n\n## A\n\naaaa\n\n## B\n\nbbbb\n\n## C\n\ncccc\n"


def test_merging_stops_once_the_chunk_is_no_longer_short() -> None:
    # Embedded alone, A is 11 characters (path "R", "A"). With B, 25: no longer under 20.
    limits = ChunkLimits(target_tokens=30, merge_below_tokens=20)

    assert chunk_document("r.md", SIBLINGS, limits=limits, count=len) == (
        Chunk(0, ("R",), "## A\n\naaaa\n\n## B\n\nbbbb"),
        Chunk(1, ("R", "C"), "cccc"),
    )


def test_sections_are_not_merged_past_the_target() -> None:
    # A with B would be 25 characters, over the target of 24.
    limits = ChunkLimits(target_tokens=24, merge_below_tokens=20)

    assert contents(chunk_document("r.md", SIBLINGS, limits=limits, count=len)) == [
        "aaaa",
        "bbbb",
        "cccc",
    ]


# --- Lists as the document spaces them (version 5) --------------------------------------------


def one_chunk(body: str) -> str:
    """The content of the single chunk a short document makes."""
    (chunk,) = chunk_document("r.md", f"# R\n\n{body}", limits=NO_MERGE)
    return chunk.content


@pytest.mark.parametrize(
    "body",
    [
        "Intro.\n\n- first item\n\n- second item\n\n- third item\n\nAfter.",
        "1. First step.\n\n2. Second step.\n\n3. Third step.",
    ],
    ids=["bullets", "numbered"],
)
def test_a_loose_list_keeps_the_blank_line_between_its_items(body: str) -> None:
    # Joined by single newlines it would be a tight list, which Markdown renders differently.
    assert one_chunk(body) == body


def test_a_tight_list_is_still_joined_by_single_newlines() -> None:
    body = "Intro.\n\n- first item\n- second item\n- third item\n\nAfter."

    assert one_chunk(body) == body


def test_each_gap_in_a_list_is_kept_as_written() -> None:
    body = "- first item\n- second item\n\n- third item\n- fourth item"

    assert one_chunk(body) == body


def test_two_lists_in_a_row_are_still_apart() -> None:
    body = "- a bullet\n- another bullet\n\n1. a step\n2. another step"

    assert one_chunk(body) == body


def test_a_loose_list_of_steps_with_sub_steps_keeps_every_gap() -> None:
    body = (
        "1. First step.\n\n   - check the pods\n\n   - check the nodes\n\n"
        "2. Second step.\n\n   Then restart it.\n\n3. Third step."
    )

    assert one_chunk(body) == body


def test_a_loose_list_split_over_chunks_keeps_its_gaps_within_each() -> None:
    # The path and blank line take 11 characters. Two items of 14 and the blank line between
    # them make 41, the target; a third does not fit.
    doc = "# R\n\n## Steps\n\n- First item 1\n\n- First item 2\n\n- First item 3\n"
    limits = ChunkLimits(target_tokens=41, merge_below_tokens=0)

    assert contents(chunk_document("r.md", doc, limits=limits, count=len)) == [
        "- First item 1\n\n- First item 2",
        "- First item 3",
    ]


# --- Splitting long sections -------------------------------------------------------------------


def test_numbered_steps_are_never_split() -> None:
    # The path and blank line take 11 characters. Two steps make 60, the target; three do not.
    doc = """# R

## Steps

1. First check the pods.
2. Then check the nodes.
3. Finally restart it.
"""
    limits = ChunkLimits(target_tokens=60, merge_below_tokens=0)

    assert chunk_document("r.md", doc, limits=limits, count=len) == (
        Chunk(0, ("R", "Steps"), "1. First check the pods.\n2. Then check the nodes."),
        Chunk(1, ("R", "Steps"), "3. Finally restart it."),
    )


def test_a_code_block_over_the_ceiling_is_split_at_blank_lines_and_fenced_again() -> None:
    doc = "# R\n\n## Fix\n\n```sh\nstep one a\nstep one b\n\nstep two a\nstep two b\n```\n"
    limits = ChunkLimits(target_tokens=50, merge_below_tokens=0, code_max_tokens=50)

    assert contents(chunk_document("r.md", doc, limits=limits, count=len)) == [
        "```sh\nstep one a\nstep one b\n```",
        "```sh\nstep two a\nstep two b\n```",
    ]


def test_a_table_over_the_limit_is_split_by_rows_under_its_header() -> None:
    doc = """# R

## Ports

| Port | Use |
| --- | --- |
| 80 | http |
| 443 | https |
| 22 | ssh |
"""
    limits = ChunkLimits(target_tokens=60, merge_below_tokens=0)
    header = "| Port | Use |\n| --- | --- |\n"

    assert contents(chunk_document("r.md", doc, limits=limits, count=len)) == [
        header + "| 80 | http |",
        header + "| 443 | https |",
        header + "| 22 | ssh |",
    ]


PROSE = "# R\n\n## Notes\n\nAlpha one two. Beta three four. Gamma five six. Delta seven eight.\n"


def test_a_long_paragraph_is_split_between_sentences_with_whole_sentence_overlap() -> None:
    # The overlap allows 20 characters: one sentence of the previous piece, never part of one.
    limits = ChunkLimits(target_tokens=50, overlap=0.4, merge_below_tokens=0)

    assert contents(chunk_document("r.md", PROSE, limits=limits, count=len)) == [
        "Alpha one two. Beta three four.",
        "Beta three four. Gamma five six.",
        "Gamma five six. Delta seven eight.",
    ]


def test_without_overlap_no_sentence_is_repeated() -> None:
    limits = ChunkLimits(target_tokens=50, overlap=0.0, merge_below_tokens=0)

    assert contents(chunk_document("r.md", PROSE, limits=limits, count=len)) == [
        "Alpha one two. Beta three four.",
        "Gamma five six. Delta seven eight.",
    ]


def test_overlap_never_crosses_a_heading() -> None:
    doc = PROSE + "\n## Next\n\nOmega.\n"
    limits = ChunkLimits(target_tokens=50, overlap=0.4, merge_below_tokens=0)

    chunks = chunk_document("r.md", doc, limits=limits, count=len)

    assert chunks[-1] == Chunk(3, ("R", "Next"), "Omega.")


def test_a_word_longer_than_the_limit_is_kept_whole() -> None:
    # Nothing to split at: one oversized chunk, never a word cut in two.
    word = "x" * 50
    limits = ChunkLimits(target_tokens=20, merge_below_tokens=0)

    assert chunk_document("a/w.md", word, limits=limits, count=len) == (Chunk(0, ("w",), word),)


def test_every_line_of_a_chunk_is_text_from_the_document() -> None:
    # Pieces are cut from the document, never rewritten, so a citation can quote any line.
    doc = (PROSE + "\n## Steps\n\n1. One.\n2. Two.\n").replace("Gamma", "Gamma\nwrapped")
    limits = ChunkLimits(target_tokens=50, overlap=0.4, merge_below_tokens=0)

    for chunk in chunk_document("r.md", doc, limits=limits, count=len):
        assert all(line in doc for line in chunk.content.splitlines())


def test_hugo_shortcodes_are_rendered_before_the_document_is_cut() -> None:
    # The heading is found in the rendered text, so the path says what a reader sees.
    doc = (
        '# Debug Pods\n\n## {{% heading "prerequisites" %}}\n\n'
        'You need a {{< glossary_tooltip text="cluster" term_id="cluster" >}}.\n\n'
        "{{< note >}}\nUse kubectl 1.30 or later.\n{{< /note >}}\n"
    )

    assert chunk_document("debug.md", doc, limits=NO_MERGE, count=len) == (
        Chunk(
            0,
            ("Debug Pods", "Before you begin"),
            "You need a cluster.\n\nNote:\nUse kubectl 1.30 or later.",
        ),
    )


def test_ordinals_count_from_zero_in_document_order() -> None:
    limits = ChunkLimits(target_tokens=50, overlap=0.4, merge_below_tokens=0)
    chunks = chunk_document("r.md", PROSE + "\n## Next\n\nOmega.\n", limits=limits, count=len)

    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))
