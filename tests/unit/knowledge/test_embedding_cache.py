"""The embedding cache's key and value (S2-12).

An embedding is a pure function of what serves it (provider, model, revision, dimensions), the
purpose (a local model prefixes a question and a document differently) and the text. The key
holds each, the model's as a hash and the text's as a SHA-256, never the text. The value is the
vector as 32-bit floats, the precision pgvector stores, so a cached vector searches and stores
exactly as the provider's did. A value of any other length is not a vector.
"""

import struct
from typing import Any

import pytest

from remitops.knowledge.embedding_cache import FORMAT, decode, encode, key

TEXT = "kubectl -n payments rollout undo deployment/checkout"
BASE: dict[str, Any] = {
    "provider_kind": "openai",
    "model": "text-embedding-3-small",
    "revision": None,
    "dimensions": 1536,
    "purpose": "document",
    "text": TEXT,
}


def key_with(**changes: Any) -> str:
    return key(**{**BASE, **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {"provider_kind": "tei"},
        {"model": "text-embedding-3-large"},
        {"revision": "2024-01-25"},
        {"dimensions": 512},
        {"purpose": "query"},
        {"text": TEXT + "."},
        {"text": TEXT.upper()},
    ],
    ids=["provider", "model", "revision", "dimensions", "purpose", "text", "case"],
)
def test_each_part_a_vector_depends_on_changes_the_key(changes: dict[str, Any]) -> None:
    assert key_with(**changes) != key_with()


def test_the_key_names_its_format_and_purpose_and_holds_no_word_of_the_text() -> None:
    prefix, version, model, purpose, text = key_with().split(":")

    assert (prefix, version, purpose) == ("emb", f"v{FORMAT}", "document")
    assert len(model) == 64 and len(text) == 64
    assert all(c in "0123456789abcdef" for c in model + text)


def test_spacing_is_part_of_the_text() -> None:
    # Unlike the retrieval cache's question, a text is embedded exactly as given.
    assert key_with(text=TEXT + " ") != key_with()


def test_a_vector_comes_back_as_the_32_bit_floats_postgres_would_store() -> None:
    vector = (0.1, -0.2, 1 / 3, 0.0)

    stored = encode(vector)

    assert len(stored) == 4 * len(vector)
    assert decode(stored, 4) == struct.unpack("<4f", struct.pack("<4f", *vector))
    assert decode(encode(decode(stored, 4) or ()), 4) == decode(stored, 4)  # stable


@pytest.mark.parametrize("raw", [b"", b"\x00" * 15, b"\x00" * 17, b"\x00" * 32])
def test_a_value_of_another_length_is_not_a_vector(raw: bytes) -> None:
    assert decode(raw, 4) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_value_that_is_not_a_finite_number_is_not_a_vector(value: float) -> None:
    assert decode(struct.pack("<2f", 0.5, value), 2) is None
