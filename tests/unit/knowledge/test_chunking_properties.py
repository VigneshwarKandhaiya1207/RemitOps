"""ADR-0004's and ADR-0007's rules, attacked with random Markdown.

Hypothesis builds documents from headings, paragraphs, lead-ins ending in a colon, numbered
steps (some holding code), code blocks and tables. Every sentence, step and code line carries a
unique marker such as m17 (code lines m17.0, m17.1, ...), so a test can find where it landed and
check the heading path it landed under. Code blocks come in three sizes: small enough for any
chunk, over the target but under the ceiling, and over the ceiling. If a rule breaks,
Hypothesis reduces the document to the smallest one that still breaks it.
"""

import re
from dataclasses import dataclass, field

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from remitops.knowledge.chunking import (
    Chunk,
    ChunkLimits,
    SplitDocument,
    chunk_document,
    embedded_text,
    estimate_tokens,
    split_document,
)

# Small enough that most documents are split, large enough that every generated step and table
# row fits on its own. Code over the target but under the ceiling is "medium", over it "huge".
LIMITS = ChunkLimits(target_tokens=120, overlap=0.15, merge_below_tokens=30, code_max_tokens=360)

thorough = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])

WORD = st.text(alphabet="abcdefgh", min_size=1, max_size=8)
SENTENCE = st.lists(WORD, min_size=1, max_size=5)
FILLER = "x" * 24  # makes a medium or huge code line 31 to 42 characters long

# Small: up to 4 short lines. Medium: 12 to 16 long lines, 131 to 245 tokens with fences,
# path and a step line. Huge: 40 to 50 long lines, at least 427 tokens.
CODE = st.one_of(
    st.tuples(st.just("small"), st.lists(SENTENCE, min_size=1, max_size=4)),
    st.tuples(st.just("medium"), st.lists(st.tuples(WORD), min_size=12, max_size=16)),
    st.tuples(st.just("huge"), st.lists(st.tuples(WORD), min_size=40, max_size=50)),
)

# What a document is made of, before markers are assigned.
ELEMENT = st.one_of(
    st.tuples(st.just("heading"), st.integers(min_value=2, max_value=5)),
    st.tuples(st.just("paragraph"), st.lists(SENTENCE, min_size=1, max_size=8)),
    st.tuples(st.just("lead"), SENTENCE),
    st.tuples(
        st.just("steps"), st.lists(st.tuples(SENTENCE, st.none() | CODE), min_size=1, max_size=4)
    ),
    st.tuples(st.just("code"), CODE),
    st.tuples(st.just("table"), st.lists(st.tuples(WORD, WORD), min_size=1, max_size=3)),
)


@dataclass
class Document:
    """A generated document, and where each marker should be found."""

    text: str = ""
    paths: dict[str, tuple[str, ...]] = field(default_factory=dict)  # marker -> heading path
    code_blocks: dict[str, str] = field(default_factory=dict)  # marker -> the block as written
    huge: set[str] = field(default_factory=set)  # markers of code over the ceiling
    steps: dict[str, str] = field(default_factory=dict)  # marker -> the step as written


@st.composite
def documents(draw: st.DrawFn) -> Document:
    titled = draw(st.booleans())
    elements = draw(st.lists(ELEMENT, max_size=25))

    doc = Document()
    title = "t0" if titled else "doc"
    blocks = ["# t0"] if titled else []
    open_headings: list[tuple[int, str]] = []  # the enclosing headings at levels 2 and 3
    count = 0

    def marker() -> str:
        nonlocal count
        count += 1
        return f"m{count}"

    def code_block(
        code: tuple[str, list[tuple[str, ...]]], path: tuple[str, ...], indent: str = ""
    ) -> str:
        size, lines = code
        mark = marker()
        doc.paths[mark] = path
        if size == "huge":
            doc.huge.add(mark)
        filler = [] if size == "small" else [FILLER]
        written = [" ".join([f"{mark}.{i}", *words, *filler]) for i, words in enumerate(lines)]
        fence = "\n".join(indent + line for line in ["```sh", *written, "```"])
        doc.code_blocks[mark] = fence
        return fence

    for kind, content in elements:
        path = (title, *(text for _, text in open_headings))
        if kind == "heading":
            text = marker().replace("m", "h")
            blocks.append("#" * content + " " + text)
            if content <= 3:
                open_headings = [h for h in open_headings if h[0] < content] + [(content, text)]
        elif kind == "paragraph":
            sentences = []
            for words in content:
                mark = marker()
                doc.paths[mark] = path
                sentences.append(" ".join([mark, *words]) + ".")
            blocks.append(" ".join(sentences))
        elif kind == "lead":
            mark = marker()
            doc.paths[mark] = path
            blocks.append(" ".join([mark, *content]) + ":")
        elif kind == "steps":
            items = []
            for number, (words, code) in enumerate(content, start=1):
                mark = marker()
                doc.paths[mark] = path
                item = f"{number}. " + " ".join([mark, *words]) + "."
                if code is not None:
                    item += "\n\n" + code_block(code, path, indent="   ")
                doc.steps[mark] = item
                items.append(item)
            blocks.append("\n".join(items))
        elif kind == "code":
            blocks.append(code_block(content, path))
        else:
            mark = marker()
            doc.paths[mark] = path
            rows = [f"| {a} | {b} |" for a, b in content]
            rows[0] = rows[0].replace("| ", f"| {mark} ", 1)
            blocks.append("\n".join(["| key | value |", "| --- | --- |", *rows]))

    doc.text = "\n\n".join(blocks) + "\n"
    return doc


def chunks_of(doc: Document) -> tuple[Chunk, ...]:
    return chunk_document("runbooks/doc.md", doc.text, limits=LIMITS)


def split_of(doc: Document) -> SplitDocument:
    return split_document("runbooks/doc.md", doc.text, limits=LIMITS)


def holding(chunks: tuple[Chunk, ...], mark: str) -> list[Chunk]:
    pattern = re.compile(rf"\b{mark}\b")
    return [chunk for chunk in chunks if pattern.search(chunk.content)]


def marker_of(code: str) -> str:
    found = re.search(r"\b(m\d+)\.0\b", code)
    assert found, code
    return found[1]


@thorough
@given(documents())
def test_the_same_document_always_gives_the_same_chunks(doc: Document) -> None:
    assert split_of(doc) == split_of(doc)


@thorough
@given(documents())
def test_chunks_are_numbered_in_order_and_never_empty(doc: Document) -> None:
    chunks = chunks_of(doc)

    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk.content.strip() and chunk.heading_path for chunk in chunks)


@thorough
@given(documents())
def test_only_whole_code_under_the_ceiling_makes_a_chunk_longer_than_the_target(
    doc: Document,
) -> None:
    # Every generated word is short, so nothing else here is too big to split.
    under_ceiling = [block for mark, block in doc.code_blocks.items() if mark not in doc.huge]
    for chunk in chunks_of(doc):
        size = estimate_tokens(embedded_text(chunk))
        if size > LIMITS.target_tokens:
            assert size <= LIMITS.code_max_tokens, chunk
            assert any(block in chunk.content for block in under_ceiling), chunk


@thorough
@given(documents())
def test_every_sentence_step_and_code_line_is_kept(doc: Document) -> None:
    chunks = chunks_of(doc)

    for mark in doc.paths:
        assert holding(chunks, mark), mark


@thorough
@given(documents())
def test_text_lands_under_its_own_headings(doc: Document) -> None:
    # Its own section's path, or its parent's when a short section was merged with a sibling.
    chunks = chunks_of(doc)

    for mark, path in doc.paths.items():
        for chunk in holding(chunks, mark):
            depth = len(chunk.heading_path)
            assert chunk.heading_path == path[:depth], (mark, chunk)
            assert depth >= len(path) - 1, (mark, chunk)


@thorough
@given(documents())
def test_code_under_the_ceiling_and_steps_that_fit_are_never_cut(doc: Document) -> None:
    chunks = chunks_of(doc)

    for mark, block in doc.code_blocks.items():
        if mark not in doc.huge:
            assert any(block in chunk.content for chunk in chunks), block
    for mark, step in doc.steps.items():
        if estimate_tokens(embedded_text(Chunk(0, doc.paths[mark], step))) <= LIMITS.target_tokens:
            assert any(step in chunk.content for chunk in chunks), step


@thorough
@given(documents())
def test_a_split_code_block_is_spread_over_chunks_in_order(doc: Document) -> None:
    # Joined in part order, the pieces give back every line of the block once, in order.
    split = split_of(doc)

    for mark in doc.huge:
        block = doc.code_blocks[mark]
        (unit,) = [u for u in split.code_units if u.code == block]
        refs = [ref for links in split.links for ref in links.code if ref.unit == unit.ordinal]
        assert len(refs) >= 2, block
        assert [ref.part for ref in refs] == list(range(1, len(refs) + 1))
        assert {ref.parts for ref in refs} == {len(refs)}
        found = [
            line.strip()
            for chunk in split.chunks
            for line in chunk.content.splitlines()
            if line.strip().startswith(f"{mark}.")
        ]
        assert found == [line.strip() for line in block.splitlines()[1:-1]]


@thorough
@given(documents())
def test_no_chunk_has_an_unbalanced_fence(doc: Document) -> None:
    for chunk in chunks_of(doc):
        fences = [line for line in chunk.content.splitlines() if line.strip().startswith("```")]
        assert len(fences) % 2 == 0, chunk


@thorough
@given(documents())
def test_every_code_block_is_in_exactly_one_code_unit(doc: Document) -> None:
    split = split_of(doc)

    assert sorted(unit.code for unit in split.code_units) == sorted(doc.code_blocks.values())
    assert [unit.ordinal for unit in split.code_units] == list(range(len(split.code_units)))
    for unit in split.code_units:
        assert unit.heading_path == doc.paths[marker_of(unit.code)]
        assert split.sections[unit.section].heading_path == unit.heading_path


@thorough
@given(documents())
def test_a_chunk_links_the_sections_it_is_under_and_exactly_the_code_it_holds(
    doc: Document,
) -> None:
    split = split_of(doc)

    assert len(split.links) == len(split.chunks)
    for chunk, links in zip(split.chunks, split.links, strict=True):
        assert links.sections, chunk
        for ordinal in links.sections:
            section = split.sections[ordinal]
            assert section.heading_path[: len(chunk.heading_path)] == chunk.heading_path
            assert section.content in doc.text
        linked = {ref.unit for ref in links.code}
        for unit in split.code_units:
            assert (unit.ordinal in linked) == bool(holding((chunk,), marker_of(unit.code)))


@thorough
@given(documents())
def test_every_line_of_a_chunk_is_text_from_the_document(doc: Document) -> None:
    for chunk in chunks_of(doc):
        assert all(line in doc.text for line in chunk.content.splitlines()), chunk
