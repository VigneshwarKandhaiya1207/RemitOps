"""Which chunks answer a question, found afresh on every run (S2-14a).

A question quotes exact sentences from its answer (its anchors). The relevant chunks are those of
its document that hold an anchor, with whitespace compared collapsed, because a chunk keeps the
source's line breaks. Labels are never chunk IDs or ordinals, which change with the chunker's
limits: the same questions score a chunker with other limits (S2-14b).

An anchor found in no chunk stops the run. A wrong label, or a document the reader cannot see,
must never be scored as a miss.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from remitops.evaluation.datasets import RetrievalQuestion

_SPACE = re.compile(r"\s+")


class UnresolvedAnchor(ValueError):
    """A question whose answer cannot be found in its document: the set or the corpus is wrong."""


@dataclass(frozen=True)
class ChunkText:
    chunk_id: str
    content: str


def normalized(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def relevant_chunks(question: RetrievalQuestion, chunks: Sequence[ChunkText]) -> frozenset[str]:
    """The IDs of the document's chunks holding any anchor. Every anchor must be found."""
    if not chunks:
        raise UnresolvedAnchor(
            f"{question.question!r}: no chunk of {question.source}/{question.path} can be read"
        )
    texts = [(chunk.chunk_id, normalized(chunk.content)) for chunk in chunks]
    found: set[str] = set()
    for anchor in question.anchors:
        quoted = normalized(anchor)
        holding = {chunk_id for chunk_id, text in texts if quoted in text}
        if not holding:
            raise UnresolvedAnchor(
                f"{question.question!r}: the anchor {anchor!r} is in no chunk of "
                f"{question.source}/{question.path}"
            )
        found |= holding
    return frozenset(found)
