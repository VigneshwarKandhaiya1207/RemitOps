"""ADR-0004's rules, attacked with random Markdown.

Hypothesis builds documents from headings, paragraphs, numbered steps, code blocks and tables.
Every sentence, step and code block carries a unique marker such as m17, so a test can find
where it landed and check the heading path it landed under. If a rule breaks, Hypothesis reduces
the document to the smallest one that still breaks it.
"""

import re
from dataclasses import dataclass, field

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from remitops.knowledge.chunking import (
    Chunk,
    ChunkLimits,
    chunk_document,
    embedded_text,
    estimate_tokens,
)

# Small enough that most documents are split, large enough that every generated code block,
# step and table row fits on its own.
LIMITS = ChunkLimits(target_tokens=120, overlap=0.15, merge_below_tokens=30)

thorough = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])

WORD = st.text(alphabet="abcdefgh", min_size=1, max_size=8)
SENTENCE = st.lists(WORD, min_size=1, max_size=5)

# What a document is made of, before markers are assigned.
ELEMENT = st.one_of(
    st.tuples(st.just("heading"), st.integers(min_value=2, max_value=5)),
    st.tuples(st.just("paragraph"), st.lists(SENTENCE, min_size=1, max_size=8)),
    st.tuples(st.just("steps"), st.lists(SENTENCE, min_size=1, max_size=4)),
    st.tuples(st.just("code"), st.lists(SENTENCE, min_size=1, max_size=4)),
    st.tuples(st.just("table"), st.lists(st.tuples(WORD, WORD), min_size=1, max_size=3)),
)


@dataclass
class Document:
    """A generated document, and where each marker should be found."""

    text: str = ""
    paths: dict[str, tuple[str, ...]] = field(default_factory=dict)  # marker -> heading path
    code_blocks: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)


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
        elif kind == "steps":
            items = []
            for number, words in enumerate(content, start=1):
                mark = marker()
                doc.paths[mark] = path
                items.append(f"{number}. " + " ".join([mark, *words]) + ".")
            doc.steps.extend(items)
            blocks.append("\n".join(items))
        elif kind == "code":
            mark = marker()
            doc.paths[mark] = path
            lines = [" ".join(words) for words in content]
            lines[0] = f"{mark} {lines[0]}"
            fence = "```sh\n" + "\n".join(lines) + "\n```"
            doc.code_blocks.append(fence)
            blocks.append(fence)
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


def holding(chunks: tuple[Chunk, ...], mark: str) -> list[Chunk]:
    pattern = re.compile(rf"\b{mark}\b")
    return [chunk for chunk in chunks if pattern.search(chunk.content)]


@thorough
@given(documents())
def test_the_same_document_always_gives_the_same_chunks(doc: Document) -> None:
    assert chunks_of(doc) == chunks_of(doc)


@thorough
@given(documents())
def test_chunks_are_numbered_in_order_and_never_empty(doc: Document) -> None:
    chunks = chunks_of(doc)

    assert [chunk.ordinal for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk.content.strip() and chunk.heading_path for chunk in chunks)


@thorough
@given(documents())
def test_no_chunk_is_over_the_limit(doc: Document) -> None:
    # Every generated word is short, so nothing here is too big to split.
    for chunk in chunks_of(doc):
        assert estimate_tokens(embedded_text(chunk)) <= LIMITS.target_tokens, chunk


@thorough
@given(documents())
def test_every_sentence_step_and_code_block_is_kept(doc: Document) -> None:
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
def test_code_blocks_and_steps_are_never_cut(doc: Document) -> None:
    chunks = chunks_of(doc)

    for whole in doc.code_blocks + doc.steps:
        assert any(whole in chunk.content for chunk in chunks), whole


@thorough
@given(documents())
def test_every_line_of_a_chunk_is_text_from_the_document(doc: Document) -> None:
    for chunk in chunks_of(doc):
        assert all(line in doc.text for line in chunk.content.splitlines()), chunk
