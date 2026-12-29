"""Code and steps under ADR-0007: a code ceiling, recorded splits, keep-with-next, long steps.

Like test_chunking.py, these count characters (count=len), so each expected cut can be checked
by hand. The heading path R, Fix (joined by SEPARATOR) and the blank line after it take 9
characters, and R, Check with its blank line 11.
"""

import pytest

from remitops.knowledge.chunking import (
    SEPARATOR,
    Chunk,
    ChunkLimits,
    ChunkLinks,
    CodeRef,
    CodeUnit,
    Section,
    chunk_document,
    embedded_text,
    split_document,
)

FIX = ("R", "Fix")

# A code block of 54 characters, so 63 in a chunk under R, Fix, with a blank line inside.
CODE = "```sh\nstep one a\nstep one b\n\nstep two a\nstep two b\n```"
CODE_PART_1 = "```sh\nstep one a\nstep one b\n```"
CODE_PART_2 = "```sh\nstep two a\nstep two b\n```"


def limits(target: int, code_max: int | None = None) -> ChunkLimits:
    return ChunkLimits(
        target_tokens=target, merge_below_tokens=0, code_max_tokens=code_max or target
    )


def contents(doc: str, chunk_limits: ChunkLimits) -> list[str]:
    return [c.content for c in chunk_document("r.md", doc, limits=chunk_limits, count=len)]


def fix(body: str) -> str:
    return f"# R\n\n## Fix\n\n{body}\n"


# --- The ceiling: code is cut only when it is larger than the ceiling --------------------------


@pytest.mark.parametrize(
    ("code_max", "expected"),
    [(63, [CODE]), (62, [CODE_PART_1, CODE_PART_2])],
    ids=["at-the-ceiling", "one-over"],
)
def test_a_code_block_up_to_the_ceiling_is_never_cut(code_max: int, expected: list[str]) -> None:
    # 63 is over the target of 50: the block makes a chunk of its own, longer than the target.
    assert contents(fix(CODE), limits(50, code_max)) == expected


def test_a_code_block_that_does_not_fit_after_text_makes_a_chunk_of_its_own() -> None:
    doc = fix(f"Check first.\n\n{CODE}\n\nThen done.")

    assert contents(doc, limits(50, 100)) == ["Check first.", CODE, "Then done."]


def test_the_ceiling_cannot_be_below_the_target() -> None:
    with pytest.raises(ValueError, match="code_max_tokens"):
        ChunkLimits(target_tokens=500, code_max_tokens=499)


# --- Keep-with-next: a lead-in stays with the block it introduces -------------------------------


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (
            "```sh\nkubectl get pods -A\n```",
            ["The pod is down.", "Run this:\n\n```sh\nkubectl get pods -A\n```"],
        ),
        (
            "| a | b |\n| - | - |\n| 1 | 2 |",
            ["The pod is down.", "Run this:\n\n| a | b |\n| - | - |\n| 1 | 2 |"],
        ),
        (
            "1. Get the pods first.\n2. Get the nodes.",
            ["The pod is down.", "Run this:\n\n1. Get the pods first.", "2. Get the nodes."],
        ),
    ],
    ids=["code", "table", "list"],
)
def test_a_paragraph_ending_in_a_colon_stays_with_the_block_after_it(
    block: str, expected: list[str]
) -> None:
    # "The pod is down." and "Run this:" fit together (36), so without the rule the lead-in
    # would end the first chunk and the block it introduces would start the next.
    doc = fix(f"The pod is down.\n\nRun this:\n\n{block}")

    assert contents(doc, limits(50)) == expected


def test_a_paragraph_ending_in_a_colon_is_not_bound_to_more_prose() -> None:
    doc = fix("The pod is down.\n\nRun this:\n\nThen wait a minute.")

    assert contents(doc, limits(50)) == ["The pod is down.\n\nRun this:", "Then wait a minute."]


def test_a_lead_in_goes_with_the_first_part_of_a_split_block() -> None:
    assert contents(fix(f"Run:\n\n{CODE}"), limits(50)) == [f"Run:\n\n{CODE_PART_1}", CODE_PART_2]


@pytest.mark.parametrize(
    ("code_max", "expected"),
    [(74, [f"Run this:\n\n{CODE}"]), (73, ["Run this:", CODE])],
    ids=["together-at-the-ceiling", "apart-one-over"],
)
def test_a_lead_in_stays_with_whole_code_up_to_the_ceiling(
    code_max: int, expected: list[str]
) -> None:
    # Together they take 74. One over the ceiling, the code is kept whole and the lead-in let go:
    # a block is never cut to keep its lead-in.
    assert contents(fix(f"Run this:\n\n{CODE}"), limits(50, code_max)) == expected


def test_a_table_that_fits_alone_is_not_cut_to_keep_its_lead_in() -> None:
    table = "| a | b |\n| - | - |\n| 1 | 2 |"

    assert contents(fix(f"Check these rows:\n\n{table}"), limits(50)) == [
        "Check these rows:",
        table,
    ]


# --- A command and its output are one unit ------------------------------------------------------

COMMAND = "```sh\nkubectl get pods\n```"
OUTPUT = "The output is similar to this:\n\n```\nNAME READY\nweb 1/1\n```"
CHECK = f"# R\n\n## Check\n\nRun:\n\n{COMMAND}\n\n{OUTPUT}\n"


def test_a_command_and_its_output_are_one_code_unit() -> None:
    assert split_document("r.md", CHECK).code_units == (
        CodeUnit(0, ("R", "Check"), 0, (), "Run:", COMMAND, OUTPUT),
    )


@pytest.mark.parametrize(
    ("code_max", "expected", "refs"),
    [
        (103, [f"Run:\n\n{COMMAND}\n\n{OUTPUT}"], [CodeRef(0, 1, 1)]),
        (102, [f"Run:\n\n{COMMAND}", OUTPUT], [CodeRef(0, 1, 2), CodeRef(0, 2, 2)]),
    ],
    ids=["together-at-the-ceiling", "apart-one-over"],
)
def test_a_command_and_its_output_stay_together_up_to_the_ceiling(
    code_max: int, expected: list[str], refs: list[CodeRef]
) -> None:
    # Together they take 103. Apart, each chunk records which part of the unit it holds.
    split = split_document("r.md", CHECK, limits=limits(50, code_max), count=len)

    assert [c.content for c in split.chunks] == expected
    assert split.links == tuple(ChunkLinks((0,), (ref,)) for ref in refs)


# --- Long steps: split at their own children, the first line repeated -------------------------

YAML = "   ```yaml\n   metadata:\n     annotations:\n       a: b\n   ```"
STEPS = fix(
    "1. Check the operator.\n"
    "2. Set the annotation:\n"
    f"\n{YAML}\n"
    "\n   Then wait for the rollout.\n"
    "3. Verify it."
)


def test_a_long_step_is_split_at_its_children_with_its_first_line_repeated() -> None:
    # Step 2 takes 124 with the path, over the target of 100. Its lead-in stays with the YAML,
    # which is never cut, and the piece after them starts with the step's first line again.
    assert chunk_document("r.md", STEPS, limits=limits(100), count=len) == (
        Chunk(0, FIX, "1. Check the operator."),
        Chunk(1, FIX, f"2. Set the annotation:\n\n{YAML}"),
        Chunk(2, FIX, "2. Set the annotation:\n\n   Then wait for the rollout.\n3. Verify it."),
    )


def test_a_step_that_fits_is_not_split() -> None:
    assert contents(STEPS, limits(500)) == [STEPS.removeprefix("# R\n\n## Fix\n\n").rstrip()]


NESTED_YAML = (
    "     ```yaml\n     apiVersion: apps/v1\n     kind: Deployment\n     metadata:\n"
    "       name: web\n     spec:\n       replicas: 3\n     ```"
)
NESTED = fix(
    f"1. Configure the cluster:\n   - Edit the resource:\n\n{NESTED_YAML}\n\n     Then save it."
)


def test_a_nested_step_repeats_the_first_line_of_every_step_around_it() -> None:
    # The step takes 210 with the path, the sub-step alone 211 with the line repeated: both are
    # over 200, so the sub-step is split at its children too.
    assert contents(NESTED, limits(200)) == [
        f"1. Configure the cluster:\n   - Edit the resource:\n\n{NESTED_YAML}",
        "1. Configure the cluster:\n   - Edit the resource:\n\n     Then save it.",
    ]


def test_step_lines_too_long_to_repeat_are_left_out_from_the_outermost() -> None:
    # Repeated lines may take a quarter of the target: 48 of 192. Both lines take 49, so the
    # outer step's is left out; the inner step's, the closer context, is kept.
    assert contents(NESTED, limits(192))[1] == "   - Edit the resource:\n\n     Then save it."


def test_code_in_a_step_over_the_ceiling_is_split_with_the_step_repeated() -> None:
    code = "   ```sh\n   a one\n   a two\n\n   b one\n   b two\n   ```"
    split = split_document("r.md", fix(f"1. Apply:\n\n{code}"), limits=limits(60), count=len)

    assert [c.content for c in split.chunks] == [
        "1. Apply:\n\n   ```sh\n   a one\n   a two\n   ```",
        "1. Apply:\n\n   ```sh\n   b one\n   b two\n   ```",
    ]
    assert split.links == (
        ChunkLinks((0,), (CodeRef(0, 1, 2),)),
        ChunkLinks((0,), (CodeRef(0, 2, 2),)),
    )
    assert split.code_units == (CodeUnit(0, FIX, 0, (), "1. Apply:", code, ""),)


# --- Sections, code units and links -------------------------------------------------------------


def test_split_document_gives_the_chunks_chunk_document_gives() -> None:
    for doc in (STEPS, NESTED, CHECK, fix(CODE)):
        assert split_document("r.md", doc, limits=limits(100), count=len).chunks == (
            chunk_document("r.md", doc, limits=limits(100), count=len)
        )


def test_a_section_is_the_text_under_its_heading_as_written() -> None:
    # Blank lines are kept as written; a heading with nothing under it is not a section.
    doc = "# R\n\nLead text.\n\n## Fix\n\nA.\n\n\nB.\n\n## Empty\n\n## Last\n\nC.\n"

    assert split_document("r.md", doc).sections == (
        Section(0, ("R",), "Lead text."),
        Section(1, FIX, "A.\n\n\nB."),
        Section(2, ("R", "Last"), "C."),
    )


def test_a_merged_chunk_links_every_section_it_covers() -> None:
    split = split_document("r.md", "# R\n\n## A\n\nShort a.\n\n## B\n\nShort b.\n")

    assert split.chunks == (Chunk(0, ("R",), "## A\n\nShort a.\n\n## B\n\nShort b."),)
    assert split.links == (ChunkLinks((0, 1), ()),)


def test_every_piece_of_a_split_block_records_its_part() -> None:
    split = split_document("r.md", fix(CODE), limits=limits(50), count=len)

    assert split.links == (
        ChunkLinks((0,), (CodeRef(0, 1, 2),)),
        ChunkLinks((0,), (CodeRef(0, 2, 2),)),
    )
    assert split.code_units == (CodeUnit(0, FIX, 0, (), "", CODE, ""),)


def test_code_units_name_their_section_steps_lead_in_and_output() -> None:
    doc = (
        "# R\n\nIntro text.\n\n    kubectl get nodes\n\n"
        "## Linux\n\nLinux:\n\n```sh\nuname -a\n```\n\n"
        "Example output:\n\n```\nLinux web 6.1\n```\n\n"
        "## Logs\n\nExample output:\n\n```\nerror: x\n```\n"
    )

    assert split_document("r.md", doc).code_units == (
        # Indented code; the paragraph before it does not end in a colon.
        CodeUnit(0, ("R",), 0, (), "", "    kubectl get nodes", ""),
        # A tab label is a lead-in; output after a command belongs to it.
        CodeUnit(
            1,
            ("R", "Linux"),
            1,
            (),
            "Linux:",
            "```sh\nuname -a\n```",
            "Example output:\n\n```\nLinux web 6.1\n```",
        ),
        # With no command before it, "Example output:" is only a lead-in.
        CodeUnit(2, ("R", "Logs"), 2, (), "Example output:", "```\nerror: x\n```", ""),
    )


def test_a_code_unit_names_the_steps_around_it() -> None:
    # The sub-step's first line is the lead-in already, so it is not repeated as a step.
    assert split_document("r.md", NESTED).code_units == (
        CodeUnit(
            0, FIX, 0, ("1. Configure the cluster:",), "   - Edit the resource:", NESTED_YAML, ""
        ),
    )


def test_a_code_unit_reads_as_steps_then_lead_in_code_and_output() -> None:
    unit = split_document("r.md", NESTED).code_units[0]

    assert unit.content == (
        f"1. Configure the cluster:\n\n   - Edit the resource:\n\n{NESTED_YAML}"
    )
    assert embedded_text(unit) == f"R{SEPARATOR}Fix\n\n{unit.content}"


def test_a_section_is_embedded_like_a_chunk() -> None:
    section = split_document("r.md", fix("A.")).sections[0]

    assert embedded_text(section) == f"R{SEPARATOR}Fix\n\nA."
