"""The heading prefix as a switch (S2-14b, ADR-0004 rule 7).

By default a chunk is embedded as its title and heading path, a blank line, then its content, and
hashed the same way. Switched off, the chunk is embedded and hashed as its content alone, so the
evaluation can measure what the prefix is worth. Only that changes: the chunks are cut the same,
the heading path is still stored apart and still indexed for full text, and sections and code
units keep their hashes. The switch is part of the chunking key, so turning it off re-chunks every
document, and the embed job embeds the text each chunk was hashed over, never the other.
"""

import hashlib
from pathlib import Path

import pytest

from remitops.core.settings import KnowledgeSettings
from remitops.harness.redaction import load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION, SEPARATOR, ChunkLimits
from remitops.knowledge.embed import EmbedError, prefixed, text_to_embed
from remitops.knowledge.github import FetchedFile
from remitops.knowledge.preparation import Preparer, chunking_key, preparer

DETECTORS = Path(__file__).parents[3] / "guardrails" / "redaction.yaml"
REDACTOR = load_redactor(DETECTORS)
RUNBOOK = (
    "# Node not ready\n\n## Meaning\n\nThe node has not reported to the control plane.\n\n"
    "## Diagnosis\n\nRead the kubelet logs on the node.\n\n```shell\noc adm node-logs\n```\n"
)
DEFAULT_KEY = (
    f"chunker={CHUNKER_VERSION};target=500;overlap=0.15;merge=100;code=1500;tokens=estimate"
)


def fetched(text: str = RUNBOOK) -> FetchedFile:
    return FetchedFile(
        "runbooks/node.md", text, "0" * 64, title="Node not ready", blob_sha="1" * 40
    )


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- The setting and the key -------------------------------------------------------------------


def test_the_prefix_is_on_by_default() -> None:
    assert KnowledgeSettings().chunk_heading_prefix is True


def test_the_default_key_is_unchanged_so_nothing_stored_is_chunked_again() -> None:
    assert chunking_key(ChunkLimits()) == DEFAULT_KEY
    assert chunking_key(ChunkLimits(), heading_prefix=True) == DEFAULT_KEY


def test_switching_the_prefix_off_changes_the_key() -> None:
    assert chunking_key(ChunkLimits(), heading_prefix=False) == f"{DEFAULT_KEY};prefix=off"


def test_the_preparer_the_settings_describe_follows_the_switch() -> None:
    off = preparer(KnowledgeSettings(chunk_heading_prefix=False), DETECTORS)

    assert off.chunking == f"{DEFAULT_KEY};prefix=off"
    assert preparer(KnowledgeSettings(), DETECTORS).chunking == DEFAULT_KEY


# --- What is hashed ----------------------------------------------------------------------------


def test_with_the_prefix_a_chunk_is_hashed_over_its_heading_path_and_content() -> None:
    chunk = Preparer(REDACTOR).prepare(fetched()).chunks[0]

    assert chunk.content_hash == sha256(f"{chunk.heading_text}\n\n{chunk.content}")


def test_without_the_prefix_a_chunk_is_hashed_over_its_content_alone() -> None:
    chunks = Preparer(REDACTOR, heading_prefix=False).prepare(fetched()).chunks

    assert chunks
    assert all(chunk.content_hash == sha256(chunk.content) for chunk in chunks)


def test_the_switch_changes_no_cut_and_keeps_the_heading_path() -> None:
    # One variable at a time: the same chunks, only embedded without their headings.
    on = Preparer(REDACTOR).prepare(fetched())
    off = Preparer(REDACTOR, heading_prefix=False).prepare(fetched())

    assert [(c.ordinal, c.heading_path, c.heading_text, c.content) for c in off.chunks] == [
        (c.ordinal, c.heading_path, c.heading_text, c.content) for c in on.chunks
    ]
    assert off.chunks[0].heading_text == SEPARATOR.join(off.chunks[0].heading_path)


def test_sections_and_code_units_keep_their_hashes() -> None:
    # Neither is embedded: their hashes match them to stored rows, and must not move.
    on = Preparer(REDACTOR).prepare(fetched())
    off = Preparer(REDACTOR, heading_prefix=False).prepare(fetched())

    assert [s.content_hash for s in off.sections] == [s.content_hash for s in on.sections]
    assert [u.content_hash for u in off.code_units] == [u.content_hash for u in on.code_units]
    assert off.code_units  # the runbook has code, so the comparison is not empty


# --- What the embed job sends ------------------------------------------------------------------


def test_only_a_key_that_says_prefix_off_is_read_as_unprefixed() -> None:
    assert prefixed(DEFAULT_KEY) is True
    assert prefixed(f"{DEFAULT_KEY};prefix=off") is False
    # A part of the key, not a word anywhere in it.
    assert prefixed("chunker=5;target=500;note=prefix=offish") is True


def test_an_unprefixed_chunk_is_embedded_as_its_content_alone() -> None:
    content = "Read the kubelet logs on the node."

    text = text_to_embed("Node not ready", content, sha256(content), prefixed=False)

    assert text == content


def test_a_chunk_is_never_embedded_as_text_other_than_what_was_hashed() -> None:
    # A prefixed chunk read as unprefixed, or the reverse: refused, nothing sent.
    heading, content = "Node not ready", "Read the kubelet logs on the node."
    with pytest.raises(EmbedError, match="does not match its hash"):
        text_to_embed(heading, content, sha256(f"{heading}\n\n{content}"), prefixed=False)
    with pytest.raises(EmbedError, match="does not match its hash"):
        text_to_embed(heading, content, sha256(content), prefixed=True)
