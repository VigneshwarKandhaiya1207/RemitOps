"""Record the real vectors the search tests replay (S2-8a).

    uv run python -m tests.fixtures.retrieval.record

Embeds, with the model golden.yaml names and REMITOPS_EMBEDDINGS__OPENAI_API_KEY:

- every chunk of the sample runbooks (tests/fixtures/runbooks), prepared exactly as ingestion
  prepares them (redacted, then chunked), as documents;
- every golden question, redacted as search redacts it, as a query;

and writes vectors.json next to this file: each vector under the SHA-256 of the text it embeds,
as little-endian float32 in base64 (Postgres stores vectors as float4, so nothing is lost). No
text is stored, only hashes. Nothing here runs during the tests: they read vectors.json.

Run it again when a question changes or the chunker's version changes a chunk's text; the test
tests/unit/knowledge/test_recorded_vectors.py fails until you do.
"""

import asyncio
import base64
import hashlib
import json
from array import array
from pathlib import Path
from typing import Any

import httpx2
import yaml

from remitops.core.settings import get_settings
from remitops.harness.redaction import load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION
from remitops.knowledge.embeddings import Vector, open_provider
from remitops.knowledge.github import FetchedFile
from remitops.knowledge.preparation import Preparer

HERE = Path(__file__).parent
ROOT = HERE.parents[2]
RUNBOOKS = ROOT / "tests" / "fixtures" / "runbooks"
DETECTORS = ROOT / "guardrails" / "redaction.yaml"
GOLDEN = HERE / "golden.yaml"
VECTORS = HERE / "vectors.json"
FOLDER = "runbooks"  # the folder the sample runbooks are served from in the tests


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def encode(vector: Vector) -> str:
    return base64.b64encode(array("f", vector).tobytes()).decode()


def golden() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    return loaded


def chunk_texts() -> list[str]:
    """Each sample chunk's embedded text, as ingestion stores and hashes it."""
    preparer = Preparer(load_redactor(DETECTORS))
    texts: list[str] = []
    for path in sorted(RUNBOOKS.glob("*.md")):
        file = FetchedFile(
            path=f"{FOLDER}/{path.name}",
            text=path.read_text(encoding="utf-8"),
            content_hash="",
            title="",
            blob_sha="",
        )
        for chunk in preparer.prepare(file).chunks:
            text = f"{chunk.heading_text}\n\n{chunk.content}"
            assert sha256(text) == chunk.content_hash, f"{path.name} chunk {chunk.ordinal}"
            texts.append(text)
    return texts


def question_texts() -> list[str]:
    """Each golden question, redacted as search redacts it."""
    redactor = load_redactor(DETECTORS)
    return [redactor.redact(entry["question"]).text for entry in golden()["questions"]]


async def record() -> dict[str, Any]:
    wanted = golden()
    settings = get_settings().embeddings
    if (settings.model, settings.dimensions) != (wanted["model"], wanted["dimensions"]):
        raise SystemExit(
            f"the settings name {settings.model} at {settings.dimensions} dimensions;"
            f" golden.yaml records {wanted['model']} at {wanted['dimensions']}"
        )
    documents, queries = chunk_texts(), question_texts()
    async with httpx2.AsyncClient() as http:
        provider = await open_provider(settings, http)
        document_vectors = await provider.embed(documents, "document")
        query_vectors = await provider.embed(queries, "query")
    texts, vectors = documents + queries, document_vectors + query_vectors
    refused = [text for text, vector in zip(texts, vectors, strict=True) if vector is None]
    if refused:
        raise SystemExit(f"{len(refused)} texts were refused as too long: nothing is written")
    return {
        "model": provider.model,
        "dimensions": provider.dimensions,
        "chunker": CHUNKER_VERSION,
        "documents": {
            sha256(t): encode(v) for t, v in zip(documents, document_vectors, strict=True) if v
        },
        "queries": {sha256(t): encode(v) for t, v in zip(queries, query_vectors, strict=True) if v},
    }


def main() -> None:
    recorded = asyncio.run(record())
    # LF on every system, as the repository keeps it.
    VECTORS.write_text(
        json.dumps(recorded, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )
    print(
        json.dumps(
            {
                "model": recorded["model"],
                "dimensions": recorded["dimensions"],
                "chunker": recorded["chunker"],
                "documents": len(recorded["documents"]),
                "queries": len(recorded["queries"]),
            }
        )
    )


if __name__ == "__main__":
    main()
