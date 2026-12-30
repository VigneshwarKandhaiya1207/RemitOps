"""The embedding job's checks (S2-7b), without a database or a model.

The job embeds exactly the text whose hash was stored with the chunk, with a model the registry
lists (active, or being filled before a switch, S2-7c), and refuses a run larger than its budget
before any text is sent. What it writes
is tested against Postgres in tests/integration/test_embed_write.py.
"""

import hashlib
from typing import Any

import pytest

from remitops.knowledge.chunking import SEPARATOR, embedded_text, split_document
from remitops.knowledge.embed import (
    EmbedError,
    RegisteredModel,
    check_budget,
    pick_model,
    text_to_embed,
)

RUNBOOK = "# Restart checkout\n\n## Steps\n\nRestart the pods one at a time.\n"
ACTIVE = RegisteredModel(
    provider="openai",
    model="text-embedding-3-small",
    revision=None,
    dimensions=1536,
    table="embeddings_text_embedding_3_small",
    active=True,
)
LARGE = RegisteredModel(
    provider="openai",
    model="text-embedding-3-large",
    revision=None,
    dimensions=1536,
    table="embeddings_text_embedding_3_large_1536",
    active=False,
)
REGISTRY = (ACTIVE, LARGE)


class Provider:
    """What pick_model reads of a provider: its model, revision and dimensions."""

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


# --- The model: one the registry lists ----------------------------------------------------------


def test_the_active_model_is_picked_for_its_provider() -> None:
    assert pick_model(REGISTRY, "openai", Provider()) == ACTIVE


def test_an_inactive_registered_model_is_picked_so_it_can_be_filled_before_a_switch() -> None:
    picked = pick_model(REGISTRY, "openai", Provider(model="text-embedding-3-large"))

    assert picked == LARGE
    assert picked.active is False


@pytest.mark.parametrize(
    ("registry", "kind", "provider", "problem"),
    [
        ((), "openai", Provider(), "is not registered"),
        (REGISTRY, "tei", Provider(), "is not registered"),
        (REGISTRY, "openai", Provider(model="text-embedding-3-large", dimensions=3072), "3072"),
        (REGISTRY, "openai", Provider(dimensions=768), "768"),
        (REGISTRY, "openai", Provider(revision="e9b6763"), "e9b6763"),
    ],
    ids=["none-registered", "other-provider", "other-dimensions", "fewer-dimensions", "revision"],
)
def test_a_provider_the_registry_does_not_list_is_refused(
    registry: tuple[RegisteredModel, ...], kind: str, provider: Provider, problem: str
) -> None:
    with pytest.raises(EmbedError, match=problem) as refused:
        pick_model(registry, kind, provider)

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
    model = RegisteredModel("openai", "text-embedding-3-small", None, 1536, table, active=True)

    with pytest.raises(EmbedError, match="table"):
        pick_model((model,), "openai", Provider())


# --- The budget: checked before any text is sent -----------------------------------------------


def test_a_run_within_the_budget_goes_ahead() -> None:
    check_budget(5000, 5000)
    check_budget(0, 5000)


def test_a_run_over_the_budget_is_refused() -> None:
    with pytest.raises(EmbedError, match="max_texts_per_run") as refused:
        check_budget(5001, 5000)

    assert refused.value.temporary is False
