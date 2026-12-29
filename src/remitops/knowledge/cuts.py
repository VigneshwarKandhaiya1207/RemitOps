"""Where a code block over the ceiling may be cut (ADR-0007, rule 3).

The chunker cuts code only when a block is larger than the ceiling. These functions say where:
at the places the code's own structure allows, by the language its fence names.

- YAML: at document breaks (---) first, then before the keys and list items at the shallowest
  indentation. A piece still too big is cut one level deeper, and every piece but the first
  starts with the keys above it, as written, so it still says where it belongs. A block scalar
  (key: |) is never cut, and a comment stays with the line after it.
- Shell: at blank lines between commands, then between commands. A command continued with a
  backslash, and a heredoc up to its terminator, is one command.
- Console: before each prompt ($ or #); a prompt and its output are one piece.
- Anything else: at blank lines, then between lines.

A single line is never cut. Each cut is given as line ranges of the document: a piece's start
and end, and the lines above it to repeat. Every piece starts at the start of a line.
"""

import re
from itertools import pairwise

Range = tuple[int, int]
Piece = tuple[int, int, tuple[Range, ...]]  # start, end, and the lines above it to repeat

_YAML = frozenset({"yaml", "yml"})
_SHELL = frozenset({"sh", "bash", "shell", "zsh"})
_CONSOLE = frozenset({"console"})

_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_]\w*)\1")
_DOCUMENT_BREAK = re.compile(r"---(\s|$)")
_BLOCK_SCALAR = re.compile(r"[|>][-+0-9]*$")


def language(opener: str) -> str:
    """The language a fence names, lower case: "yaml" for "   ```yaml title=x"; "" for none."""
    info = opener.strip().lstrip("`~").strip()
    return info.split()[0].lower() if info else ""


def cuts(
    body: str, code_language: str, start: int, end: int, heads: tuple[Range, ...]
) -> list[Piece]:
    """The pieces a range of code may be cut into, or [] if it may not be cut at all."""
    lines = _line_ranges(body, start, end)
    if code_language in _YAML:
        pieces = _yaml(body, lines, heads)
    elif code_language in _CONSOLE:
        pieces = _console(body, lines, heads)
    elif code_language in _SHELL:
        pieces = _shell(body, lines, heads)
    else:
        pieces = _plain(body, lines, heads)
    return pieces if len(pieces) > 1 else []


def _line_ranges(body: str, start: int, end: int) -> list[Range]:
    ranges: list[Range] = []
    position = start
    while position < end:
        newline = body.find("\n", position, end)
        line_end = end if newline == -1 else newline
        ranges.append((position, line_end))
        position = line_end + 1
    return ranges


def _piece(body: str, lines: list[Range], first: int, last: int, heads: tuple[Range, ...]) -> Piece:
    """Lines first to last, without blank lines at either end."""
    while first < last and not body[slice(*lines[first])].strip():
        first += 1
    while last > first and not body[slice(*lines[last])].strip():
        last -= 1
    start, (line_start, line_end) = lines[first][0], lines[last]
    return (start, line_start + len(body[line_start:line_end].rstrip()), heads)


def _runs(
    body: str, lines: list[Range], starts: list[int], heads: tuple[Range, ...]
) -> list[Piece]:
    """Pieces beginning at the given line numbers; the first takes any lines before it."""
    if not starts:
        return []
    bounds = [0, *starts[1:], len(lines)]
    return [_piece(body, lines, a, b - 1, heads) for a, b in pairwise(bounds)]


# --- Anything else: blank lines, then lines -------------------------------------------------------


def _plain(body: str, lines: list[Range], heads: tuple[Range, ...]) -> list[Piece]:
    texts = [body[a:b] for a, b in lines]
    groups = [
        i for i, text in enumerate(texts) if text.strip() and (i == 0 or not texts[i - 1].strip())
    ]
    if len(groups) > 1:
        return _runs(body, lines, groups, heads)
    return _runs(body, lines, [i for i, text in enumerate(texts) if text.strip()], heads)


# --- Shell and console ---------------------------------------------------------------------------


def _commands(texts: list[str]) -> list[tuple[int, int]]:
    """The first and last line of each command: continued lines and heredocs included."""
    commands: list[tuple[int, int]] = []
    index = 0
    while index < len(texts):
        if not texts[index].strip():
            index += 1
            continue
        first = index
        pending: list[str] = []
        while True:
            pending.extend(word for _, word in _HEREDOC.findall(texts[index]))
            if texts[index].rstrip().endswith("\\") and index + 1 < len(texts):
                index += 1
                continue
            break
        while pending and index + 1 < len(texts):
            index += 1
            if texts[index].strip() == pending[0]:
                pending.pop(0)
        commands.append((first, index))
        index += 1
    return commands


def _shell(body: str, lines: list[Range], heads: tuple[Range, ...]) -> list[Piece]:
    texts = [body[a:b] for a, b in lines]
    commands = _commands(texts)
    groups = [
        first
        for number, (first, _) in enumerate(commands)
        if number == 0 or any(not t.strip() for t in texts[commands[number - 1][1] + 1 : first])
    ]
    if len(groups) > 1:
        return _runs(body, lines, groups, heads)
    return _runs(body, lines, [first for first, _ in commands], heads)


def _console(body: str, lines: list[Range], heads: tuple[Range, ...]) -> list[Piece]:
    prompts = [
        i
        for i, (a, b) in enumerate(lines)
        if (text := body[a:b].strip()) == "$" or text.startswith(("$ ", "# "))
    ]
    return _runs(body, lines, prompts, heads) if prompts else _plain(body, lines, heads)


# --- YAML -----------------------------------------------------------------------------------------


def _yaml(body: str, lines: list[Range], heads: tuple[Range, ...]) -> list[Piece]:
    texts = [body[a:b] for a, b in lines]
    stripped = [text.strip() for text in texts]
    indents = [len(text) - len(text.lstrip()) for text in texts]
    breaks = [i for i, s in enumerate(stripped) if _DOCUMENT_BREAK.match(s)]
    keys = [i for i, s in enumerate(stripped) if s and not s.startswith("#") and i not in breaks]
    if not keys:
        return []

    shallowest = min(indents[i] for i in keys)
    documents = [i for i in breaks if indents[i] <= shallowest and i > 0]
    if documents:
        return _runs(body, lines, [0, *documents], heads)

    depth = _depths(stripped, indents, keys)
    top = min(depth.values())
    starts = [_with_comments(stripped, indents, i) for i in keys if depth[i] == top]
    if len(starts) > 1:
        return _runs(body, lines, [0, *starts[1:]], heads)

    head = next(i for i in keys if depth[i] == top)  # one entry: cut inside it, if it has parts
    text = stripped[head]
    has_parts = text.endswith(":") or text == "-" or text.startswith("- ")
    whole = [_piece(body, lines, 0, len(lines) - 1, heads)]
    if not has_parts or _BLOCK_SCALAR.search(text) or not any(i > head for i in keys):
        return whole
    inner = _yaml(body, lines[head + 1 :], (*heads, lines[head]))
    if len(inner) <= 1:
        return whole
    _, first_end, _ = inner[0]
    return [(whole[0][0], first_end, heads), *inner[1:]]


def _depths(stripped: list[str], indents: list[int], keys: list[int]) -> dict[int, float]:
    """Each key line's depth: its indentation, and half more for a list item written under its
    key at the same indentation ("ports:" then "- name: http")."""
    depth: dict[int, float] = {}
    compact: set[int] = set()  # indentations where such a list is open
    key_above: int | None = None  # the indentation of a "key:" just above, waiting for a value
    for i in keys:
        text, indent = stripped[i], indents[i]
        item = text == "-" or text.startswith("- ")
        if item and (indent in compact or key_above == indent):
            compact.add(indent)
            depth[i] = indent + 0.5
        else:
            if not item:
                compact = {k for k in compact if k < indent}
            depth[i] = indent
        key_above = indent if not item and text.endswith(":") else None
    return depth


def _with_comments(stripped: list[str], indents: list[int], index: int) -> int:
    """A key's first line, counting the comments right above it at no deeper indentation."""
    while (
        index > 0 and stripped[index - 1].startswith("#") and indents[index - 1] <= indents[index]
    ):
        index -= 1
    return index
