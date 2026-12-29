"""ADR-0007 rule 3, attacked with random YAML and shell over the ceiling.

Hypothesis builds one code block per document: YAML of nested keys, lists, block scalars,
comments and document breaks, or shell of commands, continued lines, heredocs and blank lines.
Every line is unique, so a test can follow it into the chunks, and the generator records where
a cut may fall. The block is usually over the ceiling, so it is cut into chunks of its own.
"""

from dataclasses import dataclass, field
from itertools import pairwise

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from remitops.knowledge.chunking import ChunkLimits, chunk_document

LIMITS = ChunkLimits(target_tokens=120, overlap=0.15, merge_below_tokens=30, code_max_tokens=360)

thorough = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])

WORDS = st.lists(st.text(alphabet="abcdefgh", min_size=1, max_size=8), min_size=1, max_size=3)
FILLER = "x" * 24


@dataclass
class Block:
    """A generated code block and where it may be cut."""

    language: str
    lines: list[str] = field(default_factory=list)
    ancestors: dict[str, list[str]] = field(default_factory=dict)  # line -> the keys above it
    cut_before: set[str] = field(default_factory=set)  # a piece may start at these lines
    cut_after: set[str] = field(default_factory=set)  # a piece may end at these lines

    @property
    def document(self) -> str:
        return "# R\n\n## Fix\n\n" + "\n".join([f"```{self.language}", *self.lines, "```"]) + "\n"


@st.composite
def yaml_blocks(draw: st.DrawFn) -> Block:
    block = Block("yaml")
    count = 0

    def line(text: str, above: list[str], may_start: bool) -> str:
        nonlocal count
        count += 1
        written = text.replace("@", f"m{count}")
        block.lines.append(written)
        block.ancestors[written] = above
        if may_start:
            block.cut_before.add(written)
        return written

    def mapping(indent: int, above: list[str], depth: int) -> None:
        pad = " " * indent
        for _ in range(draw(st.integers(min_value=1, max_value=5 if depth else 9))):
            kind = draw(st.sampled_from(["leaf", "leaf", "map", "list", "scalar", "comment"]))
            if depth >= 3 and kind in ("map", "list"):
                kind = "leaf"
            words = " ".join(draw(WORDS))
            if kind == "comment":
                line(f"{pad}# @ {words}", above, may_start=True)
                kind = "leaf"  # a comment always has a line after it
            if kind == "leaf":
                line(f"{pad}@: {words} {FILLER}", above, may_start=True)
            elif kind == "map":
                key = line(f"{pad}@:", above, may_start=True)
                mapping(indent + 2, [*above, key], depth + 1)
            elif kind == "list":
                key = line(f"{pad}@:", above, may_start=True)
                for _ in range(draw(st.integers(min_value=1, max_value=4))):
                    item = line(f"{pad}- @: {words} {FILLER}", [*above, key], may_start=True)
                    if draw(st.booleans()):
                        line(f"{pad}  @: {words} {FILLER}", [*above, key, item], may_start=True)
            else:
                key = line(f"{pad}@: |", above, may_start=True)
                for _ in range(draw(st.integers(min_value=1, max_value=6))):
                    line(f"{pad}  @ {words} {FILLER}", [*above, key], may_start=False)

    for index in range(draw(st.integers(min_value=1, max_value=3))):
        if index:
            line("--- # @", [], may_start=True)
        mapping(0, [], 0)
    # A piece may end anywhere a piece may start next, or at the end; never before a comment's line.
    for before, after in pairwise(block.lines):
        if after in block.cut_before and not before.lstrip().startswith("#"):
            block.cut_after.add(before)
    block.cut_after.add(block.lines[-1])
    return block


@st.composite
def shell_blocks(draw: st.DrawFn) -> Block:
    block = Block("sh")
    count = 0

    def command(*parts: str) -> None:
        nonlocal count
        count += 1
        written = [part.replace("@", f"m{count}") for part in parts]
        block.lines.extend(written)
        block.cut_before.add(written[0])
        block.cut_after.add(written[-1])

    for _ in range(draw(st.integers(min_value=4, max_value=40))):
        words = " ".join(draw(WORDS))
        kind = draw(st.sampled_from(["plain", "plain", "continued", "heredoc", "blank"]))
        if kind == "plain":
            command(f"echo @ {words} {FILLER}")
        elif kind == "continued":
            middle = [f"  --@-{i} {words} \\" for i in range(draw(st.integers(1, 3)))]
            command(f"kubectl @ {words} \\", *middle, f"  --last-@ {FILLER}")
        elif kind == "heredoc":
            body = [f"@-{i} {words}" if i % 3 else "" for i in range(draw(st.integers(1, 6)))]
            quote = draw(st.sampled_from(["", "'", '"']))
            command(f"cat <<{quote}END@{quote} > @.conf", *body, "END@")
        elif block.lines and block.lines[-1]:
            block.lines.append("")  # a blank line between commands
    if not block.lines or not block.lines[0]:
        command(f"echo @ {FILLER}")
    while not block.lines[-1]:
        block.lines.pop()
    return block


def pieces(block: Block) -> list[list[str]]:
    """The code lines of each chunk, without their fences, in order."""
    chunks = chunk_document("r.md", block.document, limits=LIMITS)
    return [chunk.content.splitlines()[1:-1] for chunk in chunks]


def new_lines(parts: list[list[str]]) -> list[list[str]]:
    """Each piece's lines, blank ones aside, that no piece before it showed."""
    seen: set[str] = set()
    fresh = []
    for lines in parts:
        fresh.append([line for line in lines if line and line not in seen])
        seen.update(lines)
    return fresh


BLOCKS = st.one_of(yaml_blocks(), shell_blocks())


@thorough
@given(BLOCKS)
def test_every_line_comes_back_once_whole_and_in_order(block: Block) -> None:
    fresh = new_lines(pieces(block))

    assert [line for lines in fresh for line in lines] == [line for line in block.lines if line]


@thorough
@given(BLOCKS)
def test_a_piece_starts_and_ends_only_where_the_code_allows_a_cut(block: Block) -> None:
    fresh = [lines for lines in new_lines(pieces(block)) if lines]

    for before, after in pairwise(fresh):
        assert before[-1] in block.cut_after, (before[-1], after[0])
        assert after[0] in block.cut_before, (before[-1], after[0])


@thorough
@given(BLOCKS)
def test_only_the_keys_above_a_piece_are_repeated_before_it(block: Block) -> None:
    # Shell repeats nothing. YAML repeats the keys above the piece's first new line, nearest last,
    # the outermost left out first when they would take too much.
    parts = pieces(block)
    for lines, fresh in zip(parts, new_lines(parts), strict=True):
        if not fresh:
            continue
        repeated = lines[: lines.index(fresh[0])]
        assert [line for line in lines[len(repeated) :] if line] == fresh, lines
        above = block.ancestors.get(fresh[0], [])
        assert repeated == above[len(above) - len(repeated) :], (repeated, above)
