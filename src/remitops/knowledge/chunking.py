"""Heading-aware, two-level chunking (ADR-0004, ADR-0007): code and steps are never cut blindly.

A document is read as sections: the text under each heading at levels 1 to 3, with headings at
levels 4 to 6 kept inside the text. Every chunk carries its full heading path, from the title
down, and the path is embedded with the chunk's text, so a piece cut from the middle of a
section still says where it came from.

- A section that fits is one chunk. A section shorter than the merge size joins its next
  sibling under their parent, headings kept in the text, while the two still fit.
- A long section is split between blocks: paragraphs, list items, code blocks, tables. A block
  too big on its own is split inside: prose between sentences, a table between rows under its
  repeated header, and as a last resort between words. A single word too big is kept whole,
  over the limit, rather than cut.
- Code is cut only when it is larger than the ceiling (code_max_tokens): up to it, a code block
  makes a chunk of its own, longer than the target if it must. Over it, it is cut where its own
  structure allows (cuts.py): YAML between documents and keys, the keys above a piece repeated;
  shell between commands; never inside a line. Each part is fenced again.
- A paragraph ending in a colon stays with the code, table or list after it, and a command with
  its output ("Example output:" and the block after it). A block is never cut to keep them
  together: if it fits on its own, the lead-in is let go instead.
- A step too big for a chunk is split at its own children: paragraphs, code, sub-steps. Each
  later piece starts with the first sentence of every step around it, as written; when they would
  take more than a quarter of the target, a sentence gives way to its first line, outermost
  first, then the outermost step is left out.
- Pieces of one section overlap by whole sentences of prose. Nothing overlaps across a heading.

Besides chunks, a document gives its sections (the text under each heading, as written) and its
code units (each code block whole, with the first lines of its steps, its lead-in and its
output), and records which sections and code units each chunk holds, and which part of a code
unit when it is spread over chunks. A retrieved chunk is read at its parent from these.

Hugo shortcodes are rendered first (hugo.py, ADR-0007 rule 8), so headings and text read as
the site shows them. Every piece is then cut from that text, never rewritten: each line of a
chunk is text from the rendered document, so a citation can quote it. Only the fences of a
split code block, and a split table's header, are repeated. Blank lines and link reference
definitions between blocks are not kept, except that the items of one list, and the blocks of
one step, are spaced as the document spaces them: a loose list stays loose (version 5).

The output depends only on the text, the limits and the token counter. Any change to it must
raise CHUNKER_VERSION, so that stored chunks made the old way are made again.
"""

import re
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from markdown_it import MarkdownIt
from markdown_it.token import Token

from remitops.knowledge.cuts import cuts, language
from remitops.knowledge.github import body_of, title_of
from remitops.knowledge.hugo import render

CHUNKER_VERSION = "5"
# The chunking key's part for chunks embedded and hashed without their heading path (S2-14b).
NO_PREFIX = "prefix=off"
SEPARATOR = " \u203a "  # a single right-pointing angle quotation mark

TokenCounter = Callable[[str], int]

# CommonMark, with tables. Only the block structure and its line numbers are used.
_MARKDOWN = MarkdownIt("commonmark").enable("table")
_SENTENCE_END = re.compile(r"[.!?](?=\s)")
_SENTENCE_ENDS_IN = re.compile(r"[.!?](\s|$)")
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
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
    """Sizes in tokens. The overlap is a share of the target. Code is cut only over the ceiling."""

    target_tokens: int = 500
    overlap: float = 0.15
    merge_below_tokens: int = 100
    code_max_tokens: int = 1500

    def __post_init__(self) -> None:
        if self.target_tokens < 1:
            raise ValueError("target_tokens must be at least 1")
        if not 0 <= self.overlap < 0.5:
            raise ValueError("overlap must be at least 0 and below 0.5")
        if not 0 <= self.merge_below_tokens < self.target_tokens:
            raise ValueError("merge_below_tokens must be at least 0 and below target_tokens")
        if self.code_max_tokens < self.target_tokens:
            raise ValueError("code_max_tokens must be at least target_tokens")


DEFAULT_LIMITS = ChunkLimits()


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    heading_path: tuple[str, ...]
    content: str


@dataclass(frozen=True)
class Section:
    """The text under one heading, as written, without the sections under it."""

    ordinal: int
    heading_path: tuple[str, ...]
    content: str


@dataclass(frozen=True)
class CodeUnit:
    """One code block whole, with what it needs to be read: steps, lead-in and output."""

    ordinal: int
    heading_path: tuple[str, ...]
    section: int  # the ordinal of its section
    steps: tuple[str, ...]  # the first sentence of each step around it, outermost first
    lead_in: str  # the paragraph ending in a colon before it, or ""
    code: str  # the block, fences included, as written
    output: str  # "Example output:" and the block after it, or ""

    @property
    def content(self) -> str:
        parts = ("\n".join(self.steps), self.lead_in, self.code, self.output)
        return "\n\n".join(part for part in parts if part)


@dataclass(frozen=True)
class CodeRef:
    """A chunk holds part `part` of `parts` of code unit `unit`; a whole one is part 1 of 1."""

    unit: int
    part: int
    parts: int


@dataclass(frozen=True)
class ChunkLinks:
    """The sections a chunk covers and the code units it holds, by ordinal."""

    sections: tuple[int, ...]
    code: tuple[CodeRef, ...]


@dataclass(frozen=True)
class SplitDocument:
    sections: tuple[Section, ...]
    chunks: tuple[Chunk, ...]
    code_units: tuple[CodeUnit, ...]
    links: tuple[ChunkLinks, ...]  # one for each chunk, in the same order


class _Embeddable(Protocol):
    @property
    def heading_path(self) -> tuple[str, ...]: ...

    @property
    def content(self) -> str: ...


def embedded_text(item: _Embeddable) -> str:
    """The text that is embedded and hashed: the heading path, a blank line, the content."""
    return _embedded(item.heading_path, item.content)


def chunk_document(
    path: str,
    text: str,
    *,
    limits: ChunkLimits = DEFAULT_LIMITS,
    count: TokenCounter = estimate_tokens,
) -> tuple[Chunk, ...]:
    """Cut a Markdown document into chunks, in document order."""
    return split_document(path, text, limits=limits, count=count).chunks


def split_document(
    path: str,
    text: str,
    *,
    limits: ChunkLimits = DEFAULT_LIMITS,
    count: TokenCounter = estimate_tokens,
) -> SplitDocument:
    """A document's sections, chunks and code units, and the links between them."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # as the parser reads lines
    body = render(body_of(text))
    sections = [s for s in _sections(body, title_of(path, text)) if s.blocks]
    packer = _Packer(body, limits, count)
    found = _code_units(body, sections)
    owners = [(block, ordinal) for ordinal, unit in enumerate(found) for block in unit.blocks]

    chunks: list[Chunk] = []
    held: list[tuple[tuple[int, ...], list[int]]] = []
    for heading_path, units, members in _groups(sections, packer, limits):
        for piece in packer.pack(heading_path, units):
            chunks.append(Chunk(len(chunks), heading_path, packer.render(piece)))
            holding = {o for unit in piece for block, o in owners if _overlaps(unit, block)}
            held.append((members, sorted(holding)))

    totals = Counter(ordinal for _, ordinals in held for ordinal in ordinals)
    seen: Counter[int] = Counter()
    links: list[ChunkLinks] = []
    for members, ordinals in held:
        refs: list[CodeRef] = []
        for ordinal in ordinals:
            seen[ordinal] += 1
            refs.append(CodeRef(ordinal, seen[ordinal], totals[ordinal]))
        links.append(ChunkLinks(members, tuple(refs)))

    return SplitDocument(
        sections=tuple(
            Section(i, s.path, body[s.blocks[0].start : s.blocks[-1].end])
            for i, s in enumerate(sections)
        ),
        chunks=tuple(chunks),
        code_units=tuple(
            CodeUnit(i, sections[u.section].path, u.section, *u.texts(body))
            for i, u in enumerate(found)
        ),
        links=tuple(links),
    )


# --- Reading the document ----------------------------------------------------------------------


@dataclass(eq=False)
class _Block:
    """One block of the document, as offsets into its body. Compared by identity."""

    start: int
    end: int
    kind: str  # paragraph, item, code, table, heading or other
    list_id: int | None = None  # items of one list are spaced as the document spaces them
    inner: tuple[int, int] | None = None  # code: the lines inside the fences; table: the rows
    opener: str = ""  # code: the opening fence; table: the header and its delimiter row
    closer: str = ""  # code: the closing fence
    parent: "_Block | None" = None  # the step a block is part of; None at the top level
    children: list["_Block"] = field(default_factory=list)  # a step's own blocks and sub-steps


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


_KINDS = {
    "heading_open": "heading",
    "paragraph_open": "paragraph",
    "fence": "code",
    "code_block": "code",
    "table_open": "table",
}
_LISTS = ("bullet_list_open", "ordered_list_open")


def _sections(body: str, title: str) -> list[_Section]:
    tokens = _MARKDOWN.parse(body)
    starts = _line_starts(body)
    sections = [_Section((title,), None)]
    open_headings: list[tuple[int, str]] = []
    list_id = 0
    items: list[tuple[_Block | None, int]] = []  # the open list items and their levels

    def block(first: int, last: int, kind: str, parent: _Block | None = None) -> _Block | None:
        start, end = starts[first], starts[min(last, len(starts) - 1)]
        end = start + len(body[start:end].rstrip())
        return _Block(start, end, kind, parent=parent) if end > start else None

    def shaped(found: _Block, token: Token, first: int, last: int) -> _Block:
        if token.type == "fence":
            _fence(body, starts, found, first, last, token.markup)
        elif token.type == "code_block":
            found.inner = (found.start, found.end)
        elif found.kind == "table" and last - first > 2:
            found.opener = body[found.start : starts[first + 2] - 1]
            found.inner = (starts[first + 2], found.end)
        return found

    for index, token in enumerate(tokens):
        if token.type == "list_item_close":
            items.pop()
            continue
        if token.nesting == -1 or token.map is None:
            continue
        first, last = token.map
        parent, parent_level = items[-1] if items else (None, -1)
        if token.type == "list_item_open":
            item = None
            if token.level == 1:
                item = block(first, last, "item")
                if item:
                    item.list_id = list_id
                    sections[-1].blocks.append(item)
            elif parent is not None and token.level == parent_level + 2:  # a sub-step
                item = block(first, last, "item", parent)
                if item:
                    parent.children.append(item)
            items.append((item, token.level))
            continue
        if token.level != 0:
            # A step's own blocks; anything deeper (in a quote, say) stays inside them.
            if parent is not None and token.level == parent_level + 1 and token.type not in _LISTS:
                child = block(first, last, _KINDS.get(token.type, "other"), parent)
                if child:
                    parent.children.append(shaped(child, token, first, last))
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

        found = block(first, last, _KINDS.get(token.type, "other"))
        if found is not None:
            sections[-1].blocks.append(shaped(found, token, first, last))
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


def _steps_around(block: _Block) -> list[_Block]:
    """The steps a block is part of, outermost first."""
    steps: list[_Block] = []
    parent = block.parent
    while parent is not None:
        steps.append(parent)
        parent = parent.parent
    return steps[::-1]


def _root(block: _Block) -> _Block:
    while block.parent is not None:
        block = block.parent
    return block


def _first_line(body: str, block: _Block) -> str:
    newline = body.find("\n", block.start, block.end)
    return body[block.start : block.end if newline == -1 else newline].rstrip()


def _first_sentence(body: str, step: _Block) -> str:
    """A step's lines, as written, up to the one where its first sentence ends (or a colon)."""
    first = step.children[0] if step.children else None
    if first is None or first.kind != "paragraph" or first.start != step.start:
        return _first_line(body, step)
    lines = [line.rstrip() for line in body[first.start : first.end].split("\n")]
    for number, line in enumerate(lines):
        text = _LIST_MARKER.sub("", line, count=1) if number == 0 else line
        if _SENTENCE_ENDS_IN.search(text) or text.endswith(":"):
            return "\n".join(lines[: number + 1])
    return "\n".join(lines)


def _is_lead_in(body: str, block: _Block) -> bool:
    return block.kind == "paragraph" and body[block.start : block.end].rstrip().endswith(":")


def _introduces_output(body: str, block: _Block) -> bool:
    return _is_lead_in(body, block) and "output" in body[block.start : block.end].casefold()


_INTRODUCED = ("code", "table", "item")  # what a lead-in is kept with


def _bundles(body: str, blocks: list[_Block]) -> list[list[_Block]]:
    """Siblings kept together: a lead-in with the block it introduces; a command with its output."""
    bundles: list[list[_Block]] = []
    index = 0
    while index < len(blocks):
        bundle = [blocks[index]]
        index += 1
        if (
            _is_lead_in(body, bundle[0])
            and index < len(blocks)
            and blocks[index].kind in _INTRODUCED
        ):
            bundle.append(blocks[index])
            index += 1
        if (
            bundle[-1].kind == "code"
            and index + 1 < len(blocks)
            and _introduces_output(body, blocks[index])
            and blocks[index + 1].kind == "code"
        ):
            bundle.extend(blocks[index : index + 2])
            index += 2
        bundles.append(bundle)
    return bundles


@dataclass(frozen=True)
class _FoundCode:
    section: int
    lead_in: _Block | None
    code: _Block
    output: tuple[_Block, _Block] | None  # the paragraph introducing it, and the block

    @property
    def blocks(self) -> tuple[_Block, ...]:
        return (self.code, self.output[1]) if self.output else (self.code,)

    def texts(self, body: str) -> tuple[tuple[str, ...], str, str, str]:
        """Its steps, lead-in, code and output, as written."""
        start = self.lead_in.start if self.lead_in else self.code.start
        steps = tuple(
            _first_sentence(body, step) for step in _steps_around(self.code) if step.start != start
        )
        lead_in = body[self.lead_in.start : self.lead_in.end] if self.lead_in else ""
        output = body[self.output[0].start : self.output[1].end] if self.output else ""
        return steps, lead_in, body[self.code.start : self.code.end], output


def _code_units(body: str, sections: list[_Section]) -> list[_FoundCode]:
    """Every code block, at any depth of steps, in document order; output belongs to its command."""
    found: list[_FoundCode] = []

    def walk(blocks: list[_Block], section: int) -> None:
        for bundle in _bundles(body, blocks):
            lead_in = bundle[0] if len(bundle) > 1 and _is_lead_in(body, bundle[0]) else None
            rest = bundle[1:] if lead_in else bundle
            if rest[0].kind == "code":
                output = (rest[1], rest[2]) if len(rest) == 3 else None
                found.append(_FoundCode(section, lead_in, rest[0], output))
        for block in blocks:
            if block.kind == "item":
                walk(block.children, section)

    for index, section in enumerate(sections):
        walk(section.blocks, index)
    return sorted(found, key=lambda unit: unit.code.start)


# --- Merging short sections --------------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    """A range of one block that is never cut: the whole block, or a piece of it."""

    start: int
    end: int
    block: _Block
    heads: tuple[tuple[int, int], ...] = ()  # code: lines above the range to repeat before it


def _whole(block: _Block) -> _Unit:
    return _Unit(block.start, block.end, block)


def _is_whole(unit: _Unit) -> bool:
    return (unit.start, unit.end) == (unit.block.start, unit.block.end)


def _overlaps(unit: _Unit, block: _Block) -> bool:
    return unit.start < block.end and block.start < unit.end


_Atom = tuple[_Unit, ...]  # units placed in one chunk, or not at all


def _atoms(body: str, units: list[_Unit]) -> list[_Atom]:
    """Whole sibling units, bundled as _bundles keeps them."""
    by_block = {id(unit.block): unit for unit in units}
    blocks = [unit.block for unit in units]
    return [tuple(by_block[id(b)] for b in bundle) for bundle in _bundles(body, blocks)]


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
) -> list[tuple[tuple[str, ...], list[_Unit], tuple[int, ...]]]:
    """Merge each short section with the siblings after it, while the merged chunk fits.

    Each group comes with the ordinals of the sections in it.
    """
    groups: list[tuple[tuple[str, ...], list[_Unit], tuple[int, ...]]] = []
    index = 0
    while index < len(sections):
        first = index
        group = [sections[index]]
        index += 1
        while index < len(sections) and sections[index].path[:-1] == group[0].path[:-1]:
            if packer.size(*_group_units(group)) >= limits.merge_below_tokens:
                break
            if not packer.fits(*_group_units([*group, sections[index]])):
                break
            group.append(sections[index])
            index += 1
        groups.append((*_group_units(group), tuple(range(first, index))))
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


_SPLITTERS: dict[str, tuple[_Splitter, ...]] = {"table": (_lines, _words)}  # code: cuts.py
_PROSE_SPLITTERS: tuple[_Splitter, ...] = (_sentences, _words)


class _Packer:
    """Fills chunks with atoms, in order, splitting any atom too big to fit on its own."""

    def __init__(self, body: str, limits: ChunkLimits, count: TokenCounter) -> None:
        self.body = body
        self.limits = limits
        self.count = count
        self.overlap_tokens = int(limits.target_tokens * limits.overlap)
        self.step_lines_tokens = limits.target_tokens // 4  # what repeated step lines may take

    def size(self, path: tuple[str, ...], units: list[_Unit]) -> int:
        return self.count(_embedded(path, self.render(units)))

    def fits(self, path: tuple[str, ...], units: list[_Unit]) -> bool:
        return self.size(path, units) <= self.limits.target_tokens

    def pack(self, path: tuple[str, ...], units: list[_Unit]) -> list[list[_Unit]]:
        """The units of each chunk, in order."""
        queue = deque(_atoms(self.body, units))
        pieces: list[list[_Unit]] = []
        current: list[_Unit] = []
        carried = 0  # how many units at the start of current repeat the previous piece
        while queue:
            atom = queue.popleft()
            if self.fits(path, [*current, *atom]):
                current.extend(atom)
            elif len(current) > carried:
                pieces.append(current)
                current = self._overlap(current)
                carried = len(current)
                queue.appendleft(atom)
            elif current:  # only the overlap, and the atom does not fit after it
                current, carried = [], 0
                queue.appendleft(atom)
            elif self._kept_whole(path, atom):
                pieces.append(list(atom))  # whole code up to the ceiling: over the target
            elif parts := self._split_atom(path, atom):
                queue.extendleft(reversed(parts))
            else:
                pieces.append(list(atom))  # one word: kept whole, over the limit
        if len(current) > carried:
            pieces.append(current)
        return pieces

    def _kept_whole(self, path: tuple[str, ...], atom: _Atom) -> bool:
        """Whether an atom holds a whole code block and fits under the ceiling."""
        holds_code = any(unit.block.kind == "code" and _is_whole(unit) for unit in atom)
        return holds_code and self.size(path, list(atom)) <= self.limits.code_max_tokens

    def _split_atom(self, path: tuple[str, ...], atom: _Atom) -> list[_Atom]:
        if len(atom) == 1:
            return self._split(path, atom[0])
        if (
            len(atom) >= 3
            and atom[-3].block.kind == "code"
            and _introduces_output(self.body, atom[-2].block)
        ):
            return [atom[:-2], atom[-2:]]  # the command, then its output
        if len(atom) > 2:
            return [atom[:1], atom[1:]]  # an outer lead-in let go first
        lead_in, block = atom
        if self.fits(path, [block]) or self._kept_whole(path, (block,)):
            return [(lead_in,), (block,)]  # never cut a block to keep its lead-in
        parts = self._split(path, block)
        if not parts:
            return [(lead_in,), (block,)]
        return [(lead_in, *parts[0]), *parts[1:]]

    def _split(self, path: tuple[str, ...], unit: _Unit) -> list[_Atom]:
        block = unit.block
        start, end = unit.start, unit.end
        if _is_whole(unit):
            if block.kind == "code" and self._kept_whole(path, (unit,)):
                return []
            if block.kind == "item" and len(block.children) > 1:
                return _atoms(self.body, [_whole(child) for child in block.children])
            if block.inner:
                start, end = block.inner
        if block.kind == "code":  # where its structure allows; never inside a line
            found = cuts(self.body, language(block.opener), start, end, unit.heads)
            return [(_Unit(a, b, block, heads),) for a, b, heads in found]
        for splitter in _SPLITTERS.get(block.kind, _PROSE_SPLITTERS):
            ranges = splitter(self.body, start, end)
            if len(ranges) > 1:
                return [(_Unit(a, b, block),) for a, b in ranges]
        return []

    def _overlap(self, piece: list[_Unit]) -> list[_Unit]:
        """The whole trailing sentences of the piece's last paragraph that fit in the overlap."""
        last = piece[-1].block
        if last.kind != "paragraph" or last.parent is not None or self.overlap_tokens == 0:
            return []
        start = next(u.start for u in piece if u.block is last)
        end = piece[-1].end
        for sentence_start, _ in _sentences(self.body, start, end)[1:]:
            if self.count(self.body[sentence_start:end]) <= self.overlap_tokens:
                return [_Unit(sentence_start, end, last)]
        return []

    def render(self, units: list[_Unit]) -> str:
        runs: list[tuple[_Block, int, int]] = []
        heads: list[tuple[tuple[int, int], ...]] = []  # each run's first unit's
        for unit in units:
            if runs and runs[-1][0] is unit.block:
                runs[-1] = (unit.block, runs[-1][1], unit.end)
            else:
                runs.append((unit.block, unit.start, unit.end))
                heads.append(unit.heads)
        parts: list[str] = []
        for index, (block, start, end) in enumerate(runs):
            if index:
                parts.append(self._separator(runs[index - 1], runs[index]))
            if step_lines := self._step_lines(runs[:index], block, start):
                parts.append(step_lines + "\n\n")
            parts.append(self._run_text(block, start, end, heads[index]))
        return "".join(parts)

    def _separator(self, before: tuple[_Block, int, int], after: tuple[_Block, int, int]) -> str:
        (previous, _, previous_end), (block, start, _) = before, after
        if _root(previous) is _root(block):  # within one step: as the document spaces them
            gap_end = block.start if block.start >= previous_end else start
            return "\n" if self.body.count("\n", previous_end, gap_end) <= 1 else "\n\n"
        root, previous_root = _root(block), _root(previous)
        if root.list_id is None or root.list_id != previous_root.list_id:
            return "\n\n"
        # Two items of one list: a blank line between them only where the document has one, so
        # a loose list stays loose and a tight one tight (version 5).
        return "\n" if self.body.count("\n", previous_root.end, root.start) <= 1 else "\n\n"

    def _step_lines(self, before: list[tuple[_Block, int, int]], block: _Block, start: int) -> str:
        """The first lines of the steps around a run that the piece does not show yet."""
        steps = [
            step
            for step in _steps_around(block)
            if start != step.start
            and not any(step.start <= a and b <= step.end for _, a, b in before)
        ]
        choices = [(_first_sentence(self.body, s), _first_line(self.body, s)) for s in steps]
        lines = [sentence for sentence, _ in choices]
        while lines and self.count("\n".join(lines)) > self.step_lines_tokens:
            # A sentence gives way to its first line, outermost first; then the outermost step,
            # the least specific, is left out.
            shorter = next(
                (i for i, (sentence, line) in enumerate(choices) if lines[i] == sentence != line),
                None,
            )
            if shorter is None:
                choices.pop(0)
                lines.pop(0)
            else:
                lines[shorter] = choices[shorter][1]
        return "\n".join(lines)

    def _within_budget(self, lines: list[str]) -> list[str]:
        """Repeated lines, the outermost left out first while they take too much."""
        while lines and self.count("\n".join(lines)) > self.step_lines_tokens:
            lines = lines[1:]
        return lines

    def _run_text(
        self, block: _Block, start: int, end: int, heads: tuple[tuple[int, int], ...]
    ) -> str:
        text = self.body[start:end]
        if (start, end) == (block.start, block.end) or not block.opener:
            return text
        if block.kind == "table":
            return f"{block.opener}\n{text}"
        above = self._within_budget([self.body[a:b] for a, b in heads])
        lines = "".join(f"{line}\n" for line in above)
        return f"{block.opener}\n{lines}{text}" + (f"\n{block.closer}" if block.closer else "")


def _embedded(path: tuple[str, ...], content: str) -> str:
    return f"{SEPARATOR.join(path)}\n\n{content}"
