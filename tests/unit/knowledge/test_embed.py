"""The embedding job's checks (S2-7b), without a database or a model.

The job embeds exactly the text whose hash was stored with the chunk, with the model the registry
names active, and refuses a run larger than its budget before any text is sent. What it writes
is tested against Postgres in tests/integration/test_embed_write.py.
"""

import hashlib
from typing import Any

import pytest

from remitops.knowledge.chunking import SEPARATOR, embedded_text, split_document
from remitops.knowledge.embed import (
    ActiveModel,
    EmbedError,
    check_active,
    check_budget,
    text_to_embed,
)

RUNBOOK = "# Restart checkout\n\n## Steps\n\nRestart the pods one at a time.\n"
ACTIVE = ActiveModel(
    provider="openai",
    model="text-embedding-3-small",
    revision=None,
    dimensions=1536,
    table="embeddings_text_embedding_3_small",
)


class Provider:
    """What check_active reads of a provider: its model, revision and dimensions."""

    def __init__(self, **changes: Any) -> None:
        self.model = changes.get("model", "text-embedding-3-small")
        self.revision = changes.get("revision")
        self.dimensions = changes.get("dimensions", 1536)
        self.max_input_tokens = 8192


# --- The text: exactly what was hashed ---------------------------------------------------------


def test_the_text_is_the_heading_path_a_blank_line_and_the_content_as_hashed() -> None:
    chunk = split_document("runbooks/restart.md", RUNBOOK).chunks[-1]
    stored_hash = hashlib.sha256(embedded_text(chunk).encode()).hexdigest()

    text = text_to_embed(SEPARATOR.join(chunk.heading_path), chunk.content, stored_hash)

    assert text == embedded_text(chunk)
    assert text == "Restart checkout \u203a Steps\n\nRestart the pods one at a time."


def test_a_chunk_whose_text_does_not_match_its_hash_is_refused() -> None:
    # The job would embed text other than what ingestion stored and hashed: never.
    stored_hash = hashlib.sha256(b"Restart checkout\n\nthe text that was stored").hexdigest()

    with pytest.raises(EmbedError, match="does not match its hash") as refused:
        text_to_embed("Restart checkout", "some other text", stored_hash)

    assert refused.value.temporary is False
    assert "some other text" not in str(refused.value)  # the text is never in an error


# --- The model: the registry's active one ------------------------------------------------------


def test_the_providers_model_must_be_the_active_one() -> None:
    check_active(ACTIVE, "openai", Provider())


@pytest.mark.parametrize(
    ("active", "kind", "provider", "problem"),
    [
        (None, "openai", Provider(), "no embedding model is active"),
        (ACTIVE, "tei", Provider(), "provider tei"),
        (ACTIVE, "openai", Provider(model="text-embedding-3-large"), "text-embedding-3-large"),
        (ACTIVE, "openai", Provider(dimensions=768), "768"),
        (ACTIVE, "openai", Provider(revision="e9b6763"), "revision"),
    ],
    ids=["none-active", "other-provider", "other-model", "other-dimensions", "other-revision"],
)
def test_a_provider_other_than_the_active_model_is_refused(
    active: ActiveModel | None, kind: str, provider: Provider, problem: str
) -> None:
    with pytest.raises(EmbedError, match=problem) as refused:
        check_active(active, kind, provider)

    assert refused.value.temporary is False


@pytest.mark.parametrize(
    "table",
    ["embeddings", "chunks", "embeddings_x; DROP TABLE remitops.chunks", "Embeddings_Upper"],
)
def test_a_registered_table_name_that_is_not_a_plain_embeddings_name_is_refused(
    table: str,
) -> None:
    # The name is put into SQL as an identifier, so only embeddings_ and lower-case letters,
    # digits and underscores are taken, whatever the registry holds.
    active = ActiveModel("openai", "text-embedding-3-small", None, 1536, table)

    with pytest.raises(EmbedError, match="table"):
        check_active(active, "openai", Provider())


# --- The budget: checked before any text is sent -----------------------------------------------


def test_a_run_within_the_budget_goes_ahead() -> None:
    check_budget(5000, 5000)
    check_budget(0, 5000)


def test_a_run_over_the_budget_is_refused() -> None:
    with pytest.raises(EmbedError, match="max_texts_per_run") as refused:
        check_budget(5001, 5000)

    assert refused.value.temporary is False
