"""Record the real vectors the search tests replay (S2-8a).

    uv run python -m tests.fixtures.retrieval.record

Embeds, with the model golden.yaml names and REMITOPS_EMBEDDINGS__OPENAI_API_KEY:

- every chunk of the sample runbooks (tests/fixtures/runbooks), prepared exactly as ingestion
  prepares them (redacted, then chunked), as documents;
- every golden and off-topic question, redacted as search redacts it, as a query;

and writes vectors.json next to this file: each vector under the SHA-256 of the text it embeds,
as little-endian float32 in base64 (Postgres stores vectors as float4, so nothing is lost). No
text is stored, only hashes. Nothing here runs during the tests: they read vectors.json.

Only texts without a recorded vector are sent; a recorded one is kept as it is, so recording a
new question cannot move the ranks the golden tests pinned (the model's vectors can differ in
their last digits from one call to the next). Vectors of texts no longer used are dropped. A
recording of another model or chunker version is not reused: everything is embedded again.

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
from remitops.knowledge.embeddings import EmbeddingProvider, Purpose, Vector, open_provider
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


def golden_questions() -> list[str]:
    return [entry["question"] for entry in golden()["questions"]]


def off_topic_questions() -> list[str]:
    questions: list[str] = golden()["off_topic"]
    return questions


def question_texts() -> list[str]:
    """Each golden and off-topic question, redacted as search redacts it."""
    redactor = load_redactor(DETECTORS)
    return [
        redactor.redact(question).text for question in [*golden_questions(), *off_topic_questions()]
    ]


def recorded_before(model: str, dimensions: int) -> dict[str, dict[str, str]]:
    """What vectors.json holds already, if it is of this model and chunker; else nothing."""
    if not VECTORS.exists():
        return {"documents": {}, "queries": {}}
    before: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    same = (before["model"], before["dimensions"], before["chunker"])
    if same != (model, dimensions, CHUNKER_VERSION):
        return {"documents": {}, "queries": {}}
    return {"documents": before["documents"], "queries": before["queries"]}


async def embed_missing(
    texts: list[str], kept: dict[str, str], purpose: Purpose, provider: EmbeddingProvider
) -> dict[str, str]:
    """Each text's vector: the one recorded before if there is one, else a new one."""
    missing = [text for text in texts if sha256(text) not in kept]
    vectors = await provider.embed(missing, purpose) if missing else []
    if any(vector is None for vector in vectors):
        raise SystemExit("a text was refused as too long: nothing is written")
    added = {sha256(t): encode(v) for t, v in zip(missing, vectors, strict=True) if v}
    return {sha256(text): kept.get(sha256(text)) or added[sha256(text)] for text in texts}


async def record() -> dict[str, Any]:
    wanted = golden()
    settings = get_settings().embeddings
    if (settings.model, settings.dimensions) != (wanted["model"], wanted["dimensions"]):
        raise SystemExit(
            f"the settings name {settings.model} at {settings.dimensions} dimensions;"
            f" golden.yaml records {wanted['model']} at {wanted['dimensions']}"
        )
    kept = recorded_before(settings.model, settings.dimensions)
    async with httpx2.AsyncClient() as http:
        provider = await open_provider(settings, http)
        documents = await embed_missing(chunk_texts(), kept["documents"], "document", provider)
        queries = await embed_missing(question_texts(), kept["queries"], "query", provider)
    return {
        "model": provider.model,
        "dimensions": provider.dimensions,
        "chunker": CHUNKER_VERSION,
        "documents": documents,
        "queries": queries,
    }


def main() -> None:
    before = recorded_before(golden()["model"], golden()["dimensions"])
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
                "sent": sum(
                    len(set(recorded[kind]) - set(before[kind]))
                    for kind in ("documents", "queries")
                ),
            }
        )
    )


if __name__ == "__main__":
    main()
