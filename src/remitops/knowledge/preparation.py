"""Preparing a fetched file for storage, and matching its chunks to the stored ones (ADR-0005).

A file is redacted whole, then titled and chunked from the redacted text: a secret spanning two
chunks cannot escape in halves, and nothing personal is stored in a title, a heading or a chunk.
Each chunk is hashed over the exact text that is embedded, its heading path and content.

A document's chunks record what made them, as two keys: the chunking key (the chunker's version,
its limits and the token counter, everything its output depends on) and the redaction version.
A document whose keys differ from the current ones is chunked again.

When a document is chunked again, its new chunks are matched to the stored ones by hash, in
order. A match keeps its row and ID, so its embeddings and any citation of it stay valid, and is
moved only if its place changed. This module holds no database code: ingest writes the result.
"""

import hashlib
import uuid
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from remitops.core.settings import KnowledgeSettings
from remitops.harness.redaction import Redactor, load_redactor
from remitops.knowledge.chunking import (
    CHUNKER_VERSION,
    DEFAULT_LIMITS,
    SEPARATOR,
    ChunkLimits,
    TokenCounter,
    chunk_document,
    embedded_text,
    estimate_tokens,
)
from remitops.knowledge.github import FetchedFile, title_of


def chunking_key(limits: ChunkLimits, tokens: str = "estimate") -> str:
    """Everything a document's chunks depend on, besides its text and the redaction."""
    return (
        f"chunker={CHUNKER_VERSION};target={limits.target_tokens};overlap={limits.overlap};"
        f"merge={limits.merge_below_tokens};code={limits.code_max_tokens};tokens={tokens}"
    )


@dataclass(frozen=True)
class PreparedChunk:
    ordinal: int
    heading_path: tuple[str, ...]
    heading_text: str  # the path as embedded and indexed for full text
    content: str
    content_hash: str  # SHA-256 of the embedded text: the heading text, a blank line, the content


@dataclass(frozen=True)
class Prepared:
    title: str
    chunks: tuple[PreparedChunk, ...]
    redacted: dict[str, int]  # how many of each kind were removed, never what


class Preparer:
    """Redacts and chunks files the same way every time, and names how in its two keys."""

    def __init__(
        self,
        redactor: Redactor,
        limits: ChunkLimits = DEFAULT_LIMITS,
        count: TokenCounter = estimate_tokens,
        tokens: str = "estimate",
    ) -> None:
        self.redactor = redactor
        self.limits = limits
        self.count = count
        self.chunking = chunking_key(limits, tokens)
        self.redaction = redactor.version

    @property
    def keys(self) -> tuple[str, str]:
        return self.chunking, self.redaction

    def prepare(self, file: FetchedFile) -> Prepared:
        redacted = self.redactor.redact(file.text)
        chunks = tuple(
            PreparedChunk(
                ordinal=chunk.ordinal,
                heading_path=chunk.heading_path,
                heading_text=SEPARATOR.join(chunk.heading_path),
                content=chunk.content,
                content_hash=hashlib.sha256(embedded_text(chunk).encode()).hexdigest(),
            )
            for chunk in chunk_document(
                file.path, redacted.text, limits=self.limits, count=self.count
            )
        )
        return Prepared(title_of(file.path, redacted.text), chunks, redacted.counts)


def preparer(knowledge: KnowledgeSettings, redaction_path: Path) -> Preparer:
    """The preparer the settings describe. Raises RedactionError if the detectors are wrong."""
    limits = ChunkLimits(
        target_tokens=knowledge.chunk_target_tokens,
        overlap=knowledge.chunk_overlap,
        merge_below_tokens=knowledge.chunk_merge_below_tokens,
        code_max_tokens=knowledge.chunk_code_max_tokens,
    )
    return Preparer(load_redactor(redaction_path), limits)


def stale(
    files: Iterable[FetchedFile],
    stored: Mapping[str, tuple[str | None, str | None]],
    keys: tuple[str, str],
) -> tuple[FetchedFile, ...]:
    """The files whose stored chunks were made with other keys, or never made."""
    return tuple(file for file in files if stored.get(file.path) != keys)


@dataclass(frozen=True)
class StoredChunk:
    id: uuid.UUID
    ordinal: int
    content_hash: str


@dataclass(frozen=True)
class Reconciliation:
    moved: tuple[tuple[uuid.UUID, int], ...]  # kept chunks whose place changed: id, new place
    kept: int  # stored chunks matched by a new one, moved or not
    added: tuple[PreparedChunk, ...]
    removed: tuple[uuid.UUID, ...]


def reconcile(old: Iterable[StoredChunk], new: Iterable[PreparedChunk]) -> Reconciliation:
    """Match new chunks to stored ones by hash; identical chunks are paired in order."""
    waiting: defaultdict[str, deque[StoredChunk]] = defaultdict(deque)
    for stored in sorted(old, key=lambda c: c.ordinal):
        waiting[stored.content_hash].append(stored)

    moved: list[tuple[uuid.UUID, int]] = []
    added: list[PreparedChunk] = []
    kept = 0
    for fresh in new:
        if waiting[fresh.content_hash]:
            match = waiting[fresh.content_hash].popleft()
            kept += 1
            if match.ordinal != fresh.ordinal:
                moved.append((match.id, fresh.ordinal))
        else:
            added.append(fresh)
    left = sorted((c for chunks in waiting.values() for c in chunks), key=lambda c: c.ordinal)
    return Reconciliation(tuple(moved), kept, tuple(added), tuple(c.id for c in left))
