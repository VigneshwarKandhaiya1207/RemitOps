"""Embed one runbook's chunks with the configured model, to see a provider work (ADR-0008).

    python -m remitops.knowledge.embed_check tests/fixtures/runbooks/large-manifest.md

The file is redacted and chunked as ingestion does it, the model's input limit is checked
against the chunker's settings, and every chunk is embedded as a document. One JSON line is
printed: the model, its revision, the chunks, how many were embedded and how many refused as
too long, the largest chunk's estimated tokens, and the vectors' length. Nothing is stored.
Exit code 1 when the model cannot be used or did not embed.
"""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import httpx2

from remitops.core.settings import get_settings
from remitops.knowledge.chunking import embedded_text, estimate_tokens
from remitops.knowledge.embeddings import EmbeddingError, check_fits, open_provider
from remitops.knowledge.github import FetchedFile, title_of
from remitops.knowledge.preparation import preparer


async def check(path: Path, data: bytes) -> dict[str, Any]:
    """Embed the chunks of one file's bytes, read by the caller (no file is read here)."""
    settings = get_settings()
    prepare = preparer(settings.knowledge, settings.redaction_path)
    text = data.decode("utf-8")
    blob_sha = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    file = FetchedFile(
        path.as_posix(), text, hashlib.sha256(data).hexdigest(), title_of(path.name, text), blob_sha
    )
    texts = [embedded_text(chunk) for chunk in prepare.prepare(file).chunks]
    async with httpx2.AsyncClient() as http:
        provider = await open_provider(settings.embeddings, http)
        check_fits(provider.max_input_tokens, settings.knowledge)
        vectors = await provider.embed(texts, "document")
    embedded = [vector for vector in vectors if vector is not None]
    return {
        "model": provider.model,
        "revision": provider.revision,
        "max_input_tokens": provider.max_input_tokens,
        "chunks": len(texts),
        "embedded": len(embedded),
        "too_long": len(texts) - len(embedded),
        "largest_chunk_estimated_tokens": max((estimate_tokens(t) for t in texts), default=0),
        "dimensions": sorted({len(vector) for vector in embedded}),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m remitops.knowledge.embed_check <runbook.md>", file=sys.stderr)
        return 2
    try:
        path = Path(argv[0])
        print(json.dumps(asyncio.run(check(path, path.read_bytes()))))
    except EmbeddingError as error:
        print(json.dumps({"error": str(error), "temporary": error.temporary}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
