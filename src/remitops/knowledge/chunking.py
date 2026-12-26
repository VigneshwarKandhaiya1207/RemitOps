"""Heading-aware chunking (ADR-0004): sections stay whole; code, tables and steps are never cut.

A document is read as sections: the text under each heading at levels 1 to 3, with headings at
levels 4 to 6 kept inside the text. Every chunk carries its full heading path, from the title
down, and the path is embedded with the chunk's text, so a piece cut from the middle of a
section still says where it came from.

- A section that fits is one chunk. A section shorter than the merge size joins its next
  sibling under their parent, headings kept in the text, while the two still fit.
- A long section is split between blocks: paragraphs, list items, code blocks, tables. A block
  too big on its own is split inside: prose between sentences, code at blank lines then lines,
  a table between rows under its repeated header, and as a last resort between words. A single
  word too big is kept whole, over the limit, rather than cut.
- Pieces of one section overlap by whole sentences of prose. Nothing overlaps across a heading.

Hugo shortcodes are rendered first (hugo.py, ADR-0007 rule 8), so headings and text read as
the site shows them. Every piece is then cut from that text, never rewritten: each line of a
chunk is text from the rendered document, so a citation can quote it. Only the fences of a
split code block, and a split table's header, are repeated. Blank lines and link reference
definitions between blocks are not kept.

The output depends only on the text, the limits and the token counter. Any change to it must
raise CHUNKER_VERSION, so that stored chunks made the old way are made again.
"""

import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from markdown_it import MarkdownIt

from remitops.knowledge.github import body_of, title_of
from remitops.knowledge.hugo import render

CHUNKER_VERSION = "2"
SEPARATOR = " \u203a "  # a single right-pointing angle quotation mark

TokenCounter = Callable[[str], int]

# CommonMark, with tables. Only the block structure and its line numbers are used.
_MARKDOWN = MarkdownIt("commonmark").enable("table")
_SENTENCE_END = re.compile(r"[.!?](?=\s)")
_WORD = re.compile(r"\S+")
_NEWLINE = re.compile("\n")

_Splitter = Callable[[str, int, int], list[tuple[int, int]]]


def estimate_tokens(text: str) -> int:
    """One token per three bytes of UTF-8, rounded up.

    English averages about four characters a token, and commands and paths fewer, so this
    estimates high: chunks come out under the model's limit, never over it. The embedding
    model's own tokenizer replaces it once there is one.
    """
    return -(-len(text.encode()) // 3)


@dataclass(frozen=True)
class ChunkLimits:
    """Sizes in tokens. The overlap is a share of the target."""

    target_tokens: int = 500
    overlap: float = 0.15
    merge_below_tokens: int = 100

    def __post_init__(self) -> None:
        if self.target_tokens < 1:
            raise ValueError("target_tokens must be at least 1")
        if not 0 <= self.overlap < 0.5:
            raise ValueError("overlap must be at least 0 and below 0.5")
        if not 0 <= self.merge_below_tokens < self.target_tokens:
            raise ValueError("merge_below_tokens must be at least 0 and below target_tokens")


DEFAULT_LIMITS = ChunkLimits()


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    heading_path: tuple[str, ...]
    content: str


def embedded_text(chunk: Chunk) -> str:
    """The text that is embedded and hashed: the heading path, a blank line, the content."""
    return _embedded(chunk.heading_path, chunk.content)


def chunk_document(
    path: str,
    text: str,
    *,
    limits: ChunkLimits = DEFAULT_LIMITS,
    count: TokenCounter = estimate_tokens,
) -> tuple[Chunk, ...]:
    """Cut a Markdown document into chunks, in document order."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # as the parser reads lines
    body = render(body_of(text))
    sections = [s for s in _sections(body, title_of(path, text)) if s.blocks]
    packer = _Packer(body, limits, count)

    contents: list[tuple[tuple[str, ...], str]] = []
    for heading_path, units in _groups(sections, packer, limits):
        contents.extend((heading_path, piece) for piece in packer.pack(heading_path, units))
    return tuple(
        Chunk(ordinal, heading_path, content)
        for ordinal, (heading_path, content) in enumerate(contents)
    )


# --- Reading the document ----------------------------------------------------------------------


@dataclass(eq=False)
class _Block:
    """One block of the document, as offsets into its body. Compared by identity."""

    start: int
    end: int
    kind: str  # paragraph, item, code, table, heading or other
    list_id: int | None = None  # list items of one list are joined by a single newline
    inner: tuple[int, int] | None = None  # code: the lines inside the fences; table: the rows
    opener: str = ""  # code: the opening fence; table: the header and its delimiter row
    closer: str = ""  # code: the closing fence


@dataclass
class _Section:
    path: tuple[str, ...]
    heading: _Block | None  # None for the text before any heading, and under the title itself
    blocks: list[_Block] = field(default_factory=list)


def _line_starts(body: str) -> list[int]:
    """Where each line starts, splitting at newlines only, as the parser does; then the end."""
    starts = [0, *(match.end() for match in _NEWLINE.finditer(body))]
    if starts[-1] != len(body):
        starts.append(len(body))
    return starts


def _sections(body: str, title: str) -> list[_Section]:
    tokens = _MARKDOWN.parse(body)
    starts = _line_starts(body)
    sections = [_Section((title,), None)]
    open_headings: list[tuple[int, str]] = []
    list_id = 0

    def block(first: int, last: int, kind: str) -> _Block | None:
        start, end = starts[first], starts[min(last, len(starts) - 1)]
        end = start + len(body[start:end].rstrip())
        return _Block(start, end, kind) if end > start else None

    for index, token in enumerate(tokens):
        if token.nesting == -1 or token.map is None:
            continue
        first, last = token.map
        if token.type == "list_item_open" and token.level == 1:
            item = block(first, last, "item")
            if item:
                item.list_id = list_id
                sections[-1].blocks.append(item)
            continue
        if token.level != 0:
            continue
        if token.type in ("bullet_list_open", "ordered_list_open"):
            list_id += 1
            continue

        if token.type == "heading_open" and int(token.tag[1:]) <= 3:
            level, text = int(token.tag[1:]), tokens[index + 1].content.strip()
            if level == 1 and _same_title(text, title):  # the path's first entry already
                open_headings = []
                sections.append(_Section((title,), None))
            else:
                open_headings = [h for h in open_headings if h[0] < level] + [(level, text)]
                path = (title, *(heading for _, heading in open_headings))
                sections.append(_Section(path, block(first, last, "heading")))
            continue

        kind = {
            "heading_open": "heading",
            "paragraph_open": "paragraph",
            "fence": "code",
            "code_block": "code",
            "table_open": "table",
        }.get(token.type, "other")
        found = block(first, last, kind)
        if found is None:
            continue
        if token.type == "fence":
            _fence(body, starts, found, first, last, token.markup)
        elif token.type == "code_block":
            found.inner = (found.start, found.end)
        elif kind == "table" and last - first > 2:
            found.opener = body[found.start : starts[first + 2] - 1]
            found.inner = (starts[first + 2], found.end)
        sections[-1].blocks.append(found)
    return sections


def _same_title(heading: str, title: str) -> bool:
    """Whether a heading is the title, ignoring spaces and case: "# TargetDown", "Target Down"."""
    return "".join(heading.split()).casefold() == "".join(title.split()).casefold()


def _fence(body: str, starts: list[int], code: _Block, first: int, last: int, markup: str) -> None:
    """Note a fenced block's opening and closing fences, and the lines between them."""
    code.opener = body[starts[first] : starts[first + 1]].rstrip("\n")
    closing = body[starts[last - 1] : code.end].strip()
    closed = last - first >= 2 and len(closing) >= len(markup) and set(closing) == {markup[0]}
    inner_start = starts[first + 1]
    inner_end = starts[last - 1] - 1 if closed else code.end
    if closed:
        code.closer = body[starts[last - 1] : code.end]
    inner_end = inner_start + len(body[inner_start:inner_end].rstrip())
    if inner_end > inner_start:
        code.inner = (inner_start, inner_end)


# --- Merging short sections --------------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    """A range of one block that is never cut: the whole block, or a piece of it."""

    start: int
    end: int
    block: _Block


def _whole(block: _Block) -> _Unit:
    return _Unit(block.start, block.end, block)


def _group_units(group: list[_Section]) -> tuple[tuple[str, ...], list[_Unit]]:
    """The heading path and the units of sections merged into one chunk."""
    path = group[0].path
    for section in group[1:]:
        while section.path[: len(path)] != path:
            path = path[:-1]
    units: list[_Unit] = []
    for section in group:
        if section.heading and len(section.path) > len(path):
            units.append(_whole(section.heading))
        units.extend(_whole(block) for block in section.blocks)
    return path, units


def _groups(
    sections: list[_Section], packer: "_Packer", limits: ChunkLimits
) -> list[tuple[tuple[str, ...], list[_Unit]]]:
    """Merge each short section with the siblings after it, while the merged chunk fits."""
    groups: list[tuple[tuple[str, ...], list[_Unit]]] = []
    index = 0
    while index < len(sections):
        group = [sections[index]]
        index += 1
        while index < len(sections) and sections[index].path[:-1] == group[0].path[:-1]:
            if packer.size(*_group_units(group)) >= limits.merge_below_tokens:
                break
            if not packer.fits(*_group_units([*group, sections[index]])):
                break
            group.append(sections[index])
            index += 1
        groups.append(_group_units(group))
    return groups


# --- Splitting long sections -------------------------------------------------------------------


def _line_ranges(body: str, start: int, end: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    position = start
    while position < end:
        newline = body.find("\n", position, end)
        line_end = end if newline == -1 else newline
        ranges.append((position, line_end))
        position = line_end + 1
    return ranges


def _lines(body: str, start: int, end: int) -> list[tuple[int, int]]:
    return [
        (a, a + len(body[a:b].rstrip()))
        for a, b in _line_ranges(body, start, end)
        if body[a:b].strip()
    ]


def _paragraphs(body: str, start: int, end: int) -> list[tuple[int, int]]:
    """Runs of lines between blank lines."""
    groups: list[tuple[int, int]] = []
    current: tuple[int, int] | None = None
    for a, b in _line_ranges(body, start, end):
        if body[a:b].strip():
            current = (current[0] if current else a, a + len(body[a:b].rstrip()))
        elif current:
            groups.append(current)
            current = None
    if current:
        groups.append(current)
    return groups


def _sentences(body: str, start: int, end: int) -> list[tuple[int, int]]:
    pieces: list[tuple[int, int]] = []
    position = start
    for match in _SENTENCE_END.finditer(body, start, end):
        pieces.append((position, match.end()))
        position = match.end()
        while position < end and body[position].isspace():
            position += 1
    if position < end:
        pieces.append((position, end))
    return pieces


def _words(body: str, start: int, end: int) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _WORD.finditer(body, start, end)]


_SPLITTERS: dict[str, tuple[_Splitter, ...]] = {
    "code": (_paragraphs, _lines, _words),
    "table": (_lines, _words),
}
_PROSE_SPLITTERS: tuple[_Splitter, ...] = (_sentences, _words)


class _Packer:
    """Fills chunks with units, in order, splitting any unit too big to fit on its own."""

    def __init__(self, body: str, limits: ChunkLimits, count: TokenCounter) -> None:
        self.body = body
        self.limits = limits
        self.count = count
        self.overlap_tokens = int(limits.target_tokens * limits.overlap)

    def size(self, path: tuple[str, ...], units: list[_Unit]) -> int:
        return self.count(_embedded(path, self.render(units)))

    def fits(self, path: tuple[str, ...], units: list[_Unit]) -> bool:
        return self.size(path, units) <= self.limits.target_tokens

    def pack(self, path: tuple[str, ...], units: list[_Unit]) -> list[str]:
        queue = deque(units)
        pieces: list[str] = []
        current: list[_Unit] = []
        carried = 0  # how many units at the start of current repeat the previous piece
        while queue:
            unit = queue.popleft()
            if self.fits(path, [*current, unit]):
                current.append(unit)
            elif len(current) > carried:
                pieces.append(self.render(current))
                current = self._overlap(current)
                carried = len(current)
                queue.appendleft(unit)
            elif current:  # only the overlap, and the unit does not fit after it
                current, carried = [], 0
                queue.appendleft(unit)
            elif parts := self._split(unit):
                queue.extendleft(reversed(parts))
            else:
                pieces.append(self.render([unit]))  # one word: kept whole, over the limit
        if len(current) > carried:
            pieces.append(self.render(current))
        return pieces

    def _overlap(self, piece: list[_Unit]) -> list[_Unit]:
        """The whole trailing sentences of the piece's last paragraph that fit in the overlap."""
        last = piece[-1].block
        if last.kind != "paragraph" or self.overlap_tokens == 0:
            return []
        start = next(u.start for u in piece if u.block is last)
        end = piece[-1].end
        for sentence_start, _ in _sentences(self.body, start, end)[1:]:
            if self.count(self.body[sentence_start:end]) <= self.overlap_tokens:
                return [_Unit(sentence_start, end, last)]
        return []

    def _split(self, unit: _Unit) -> list[_Unit]:
        block = unit.block
        start, end = unit.start, unit.end
        if (start, end) == (block.start, block.end) and block.inner:
            start, end = block.inner
        for splitter in _SPLITTERS.get(block.kind, _PROSE_SPLITTERS):
            ranges = splitter(self.body, start, end)
            if len(ranges) > 1:
                return [_Unit(a, b, block) for a, b in ranges]
        return []

    def render(self, units: list[_Unit]) -> str:
        runs: list[tuple[_Block, int, int]] = []
        for unit in units:
            if runs and runs[-1][0] is unit.block:
                runs[-1] = (unit.block, runs[-1][1], unit.end)
            else:
                runs.append((unit.block, unit.start, unit.end))
        parts: list[str] = []
        for index, (block, start, end) in enumerate(runs):
            if index:
                before = runs[index - 1][0]
                same_list = block.list_id is not None and block.list_id == before.list_id
                parts.append("\n" if same_list else "\n\n")
            parts.append(self._run_text(block, start, end))
        return "".join(parts)

    def _run_text(self, block: _Block, start: int, end: int) -> str:
        text = self.body[start:end]
        if (start, end) == (block.start, block.end) or not block.opener:
            return text
        if block.kind == "table":
            return f"{block.opener}\n{text}"
        return f"{block.opener}\n{text}" + (f"\n{block.closer}" if block.closer else "")


def _embedded(path: tuple[str, ...], content: str) -> str:
    return f"{SEPARATOR.join(path)}\n\n{content}"
