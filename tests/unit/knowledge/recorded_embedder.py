"""An embedding provider that replays the real vectors in tests/fixtures/retrieval/vectors.json.

The vectors were made by the real model (tests/fixtures/retrieval/record.py), so rankings in the
search tests are the model's own, not made up: this replays answers, as the fake GitHub serves
real files. A text that was not recorded is refused, so a changed chunk or question cannot be
searched with a vector of something else.
"""

import base64
import hashlib
import json
from array import array
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from remitops.knowledge.embeddings import EmbeddingError, Purpose, Vector

VECTORS = Path(__file__).parents[2] / "fixtures" / "retrieval" / "vectors.json"


def load() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    return loaded


def decode(encoded: str) -> Vector:
    values = array("f")
    values.frombytes(base64.b64decode(encoded))
    return tuple(float(value) for value in values)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class RecordedProvider:
    """text-embedding-3-small at 1,536 dimensions, answering from the recording."""

    def __init__(self, *, fallback: str | None = None, **changes: Any) -> None:
        recorded = load()
        self.model: str = changes.get("model", recorded["model"])
        self.revision: str | None = changes.get("revision")
        self.dimensions: int = changes.get("dimensions", recorded["dimensions"])
        self.max_input_tokens = 8192
        self._recorded = {"document": recorded["documents"], "query": recorded["queries"]}
        # A recorded question whose vector answers any question not recorded: for tests about
        # what is sent, not about how it ranks.
        self._fallback = fallback
        self.sent: list[tuple[Purpose, list[str]]] = []
        self.meanwhile: Callable[[], object] | None = None  # run once, during the first call

    def vector_of(self, text: str, purpose: Purpose) -> Vector:
        found = self._recorded[purpose].get(sha256(text))
        if found is None and self._fallback is not None:
            found = self._recorded["query"][sha256(self._fallback)]
        if found is None:
            raise EmbeddingError(
                f"a {purpose} text was not recorded: run python -m tests.fixtures.retrieval.record"
            )
        return decode(found)

    async def embed(self, texts: Sequence[str], purpose: Purpose) -> list[Vector | None]:
        self.sent.append((purpose, list(texts)))
        if self.meanwhile is not None:
            self.meanwhile, meanwhile = None, self.meanwhile
            meanwhile()
        return [self.vector_of(text, purpose) for text in texts]
