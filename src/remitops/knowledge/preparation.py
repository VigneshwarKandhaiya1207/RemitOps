"""Preparing a fetched file for storage, and matching its rows to the stored ones (ADR-0005, 0007).

A file is redacted whole, then titled and split from the redacted text into sections, chunks
and code units: a secret spanning two chunks cannot escape in halves, and nothing personal is
stored in a title, a heading, a section, a chunk or a code unit. Each is hashed over its heading
path and content, the exact text a chunk is embedded as.

A document's chunks record what made them, as two keys: the chunking key (the chunker's version,
its limits and the token counter, everything its output depends on) and the redaction version.
A document whose keys differ from the current ones is chunked again.

When a document is chunked again, its new rows of each kind are matched to the stored ones by
hash, in order. A match keeps its row and ID, so a chunk's embeddings and any citation of it stay
valid, and is moved only if its place changed. The links from each chunk to the sections it
covers and the code it holds are then given by ID (wanted_links), for ingest to compare with the
stored ones. This module holds no database code: ingest writes the result.
"""

import hashlib
import uuid
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from remitops.core.settings import KnowledgeSettings
from remitops.harness.redaction import Redactor, load_redactor
from remitops.knowledge.chunking import (
    CHUNKER_VERSION,
    DEFAULT_LIMITS,
    NO_PREFIX,
    SEPARATOR,
    ChunkLimits,
    ChunkLinks,
    TokenCounter,
    embedded_text,
    estimate_tokens,
    split_document,
)
from remitops.knowledge.github import FetchedFile, title_of


def chunking_key(
    limits: ChunkLimits, tokens: str = "estimate", *, heading_prefix: bool = True
) -> str:
    """Everything a document's chunks depend on, besides its text and the redaction.

    The heading prefix is named only when it is off, so the default key, and every document
    stored with it, stays as it was.
    """
    key = (
        f"chunker={CHUNKER_VERSION};target={limits.target_tokens};overlap={limits.overlap};"
        f"merge={limits.merge_below_tokens};code={limits.code_max_tokens};tokens={tokens}"
    )
    return key if heading_prefix else f"{key};{NO_PREFIX}"


@dataclass(frozen=True)
class PreparedChunk:
    ordinal: int
    heading_path: tuple[str, ...]
    heading_text: str  # the path as embedded and indexed for full text
    content: str
    # SHA-256 of the embedded text: the heading text, a blank line, the content; or the content
    # alone, when the heading prefix is off
    content_hash: str


@dataclass(frozen=True)
class PreparedSection:
    ordinal: int
    heading_path: tuple[str, ...]
    heading_text: str
    content: str  # as written, without the sections under it
    content_hash: str  # SHA-256 of the heading text, a blank line, the content


@dataclass(frozen=True)
class PreparedCodeUnit:
    ordinal: int
    section: int  # the ordinal of its section
    steps: tuple[str, ...]
    lead_in: str
    code: str
    output: str
    content_hash: str  # SHA-256 of its section's heading text, a blank line, its content


@dataclass(frozen=True)
class Prepared:
    title: str
    chunks: tuple[PreparedChunk, ...]
    redacted: dict[str, int]  # how many of each kind were removed, never what
    sections: tuple[PreparedSection, ...] = ()
    code_units: tuple[PreparedCodeUnit, ...] = ()
    links: tuple[ChunkLinks, ...] = ()  # one for each chunk, in the same order, by ordinal


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Preparer:
    """Redacts and chunks files the same way every time, and names how in its two keys."""

    def __init__(
        self,
        redactor: Redactor,
        limits: ChunkLimits = DEFAULT_LIMITS,
        count: TokenCounter = estimate_tokens,
        tokens: str = "estimate",
        *,
        heading_prefix: bool = True,
    ) -> None:
        self.redactor = redactor
        self.limits = limits
        self.count = count
        self.heading_prefix = heading_prefix
        self.chunking = chunking_key(limits, tokens, heading_prefix=heading_prefix)
        self.redaction = redactor.version

    @property
    def keys(self) -> tuple[str, str]:
        return self.chunking, self.redaction

    def prepare(self, file: FetchedFile) -> Prepared:
        redacted = self.redactor.redact(file.text)
        split = split_document(file.path, redacted.text, limits=self.limits, count=self.count)
        return Prepared(
            title=title_of(file.path, redacted.text),
            chunks=tuple(
                PreparedChunk(
                    ordinal=chunk.ordinal,
                    heading_path=chunk.heading_path,
                    heading_text=SEPARATOR.join(chunk.heading_path),
                    content=chunk.content,
                    content_hash=_sha256(
                        embedded_text(chunk) if self.heading_prefix else chunk.content
                    ),
                )
                for chunk in split.chunks
            ),
            redacted=redacted.counts,
            sections=tuple(
                PreparedSection(
                    ordinal=section.ordinal,
                    heading_path=section.heading_path,
                    heading_text=SEPARATOR.join(section.heading_path),
                    content=section.content,
                    content_hash=_sha256(embedded_text(section)),
                )
                for section in split.sections
            ),
            code_units=tuple(
                PreparedCodeUnit(
                    ordinal=unit.ordinal,
                    section=unit.section,
                    steps=unit.steps,
                    lead_in=unit.lead_in,
                    code=unit.code,
                    output=unit.output,
                    content_hash=_sha256(embedded_text(unit)),
                )
                for unit in split.code_units
            ),
            links=split.links,
        )


def preparer(knowledge: KnowledgeSettings, redaction_path: Path) -> Preparer:
    """The preparer the settings describe. Raises RedactionError if the detectors are wrong."""
    limits = ChunkLimits(
        target_tokens=knowledge.chunk_target_tokens,
        overlap=knowledge.chunk_overlap,
        merge_below_tokens=knowledge.chunk_merge_below_tokens,
        code_max_tokens=knowledge.chunk_code_max_tokens,
    )
    return Preparer(
        load_redactor(redaction_path), limits, heading_prefix=knowledge.chunk_heading_prefix
    )


def stale(
    files: Iterable[FetchedFile],
    stored: Mapping[str, tuple[str | None, str | None]],
    keys: tuple[str, str],
) -> tuple[FetchedFile, ...]:
    """The files whose stored chunks were made with other keys, or never made."""
    return tuple(file for file in files if stored.get(file.path) != keys)


@dataclass(frozen=True)
class Stored:
    """A stored section, chunk or code unit, as far as matching needs it."""

    id: uuid.UUID
    ordinal: int
    content_hash: str


class _Hashed(Protocol):
    @property
    def ordinal(self) -> int: ...

    @property
    def content_hash(self) -> str: ...


@dataclass(frozen=True)
class Reconciliation[T]:
    moved: tuple[tuple[uuid.UUID, int], ...]  # kept rows whose place changed: id, new place
    kept: tuple[tuple[uuid.UUID, int], ...]  # every stored row matched by a new one: id, place
    added: tuple[T, ...]
    removed: tuple[uuid.UUID, ...]


def reconcile[T: _Hashed](old: Iterable[Stored], new: Iterable[T]) -> Reconciliation[T]:
    """Match new rows to stored ones by hash; identical rows are paired in order."""
    waiting: defaultdict[str, deque[Stored]] = defaultdict(deque)
    for stored in sorted(old, key=lambda c: c.ordinal):
        waiting[stored.content_hash].append(stored)

    moved: list[tuple[uuid.UUID, int]] = []
    kept: list[tuple[uuid.UUID, int]] = []
    added: list[T] = []
    for fresh in new:
        if waiting[fresh.content_hash]:
            match = waiting[fresh.content_hash].popleft()
            kept.append((match.id, fresh.ordinal))
            if match.ordinal != fresh.ordinal:
                moved.append((match.id, fresh.ordinal))
        else:
            added.append(fresh)
    left = sorted((c for rows in waiting.values() for c in rows), key=lambda c: c.ordinal)
    return Reconciliation(tuple(moved), tuple(kept), tuple(added), tuple(c.id for c in left))


@dataclass(frozen=True)
class Links:
    """Which sections each chunk covers and which code it holds, by ID."""

    sections: frozenset[tuple[uuid.UUID, uuid.UUID]]  # chunk, section
    code: frozenset[tuple[uuid.UUID, uuid.UUID, int, int]]  # chunk, code unit, part, parts


def wanted_links(
    links: Iterable[ChunkLinks],
    *,
    chunks: Mapping[int, uuid.UUID],
    sections: Mapping[int, uuid.UUID],
    code_units: Mapping[int, uuid.UUID],
) -> Links:
    """The links of a prepared document, given each row's ID by its place.

    Every row is stored before it is linked, so a place without an ID is a bug: KeyError.
    """
    covered: set[tuple[uuid.UUID, uuid.UUID]] = set()
    held: set[tuple[uuid.UUID, uuid.UUID, int, int]] = set()
    for ordinal, link in enumerate(links):
        chunk = chunks[ordinal]
        covered.update((chunk, sections[section]) for section in link.sections)
        held.update((chunk, code_units[c.unit], c.part, c.parts) for c in link.code)
    return Links(frozenset(covered), frozenset(held))
