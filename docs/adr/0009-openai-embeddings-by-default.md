# ADR-0009: OpenAI embeds by default; the local model is optional, for machines with memory to spare

- **Status:** Accepted
- **Date:** 2026-12-30
- **Amends:** ADR-0008, which model is the default

## Context

ADR-0008 made Text Embeddings Inference, serving `nomic-ai/nomic-embed-text-v1.5` on CPU, the default, so that the stack runs a real model with no account. Starting it on the development machine (12 cores, 7.6 GB for Docker) showed what it costs:

- **The model is not the cost; its warm-up is.** At start-up the server embeds a made-up batch as large as `--max-batch-tokens` allows, at the model's full 8,192 tokens, and on CPU attention's memory grows with the square of the length.
- With the default batch limit (16,384 tokens) and no memory limit, the warm-up took **6.6 GB** and every core for over ten minutes, and had not finished.
- With `--max-batch-tokens=8192`, the least it may be while truncation is off (one input of the full length must fit), and a **3 GB** limit, it was **killed for memory** during the warm-up.
- The rest of the stack (Postgres, two Redis, Neo4j, Keycloak and its database, the API, two workers, the edge) has to fit in the same memory.

A model with a shorter limit would warm up cheaply, but ADR-0008 rejected 512-token models for good: a chunk can hold 1,500 tokens of code, and it must be embedded whole.

The same run found that when the model's pooling file fails to download, the server falls back to CLS pooling and only logs a warning. That is now stated in Compose (`--pooling=mean`) and checked by the provider either way (ADR-0008's provider refuses a server pooling otherwise than the model was trained).

## Decision

**OpenAI's `text-embedding-3-small` (1,536 dimensions) is the default. The local model stays, unchanged, behind the Compose profile `local-embeddings`, for a machine that can give it more than 3 GB.**

- The settings default to `provider: openai`, `model: text-embedding-3-small`, `dimensions: 1536`.
- The key is asked for only by code that embeds (`EmbeddingSettings.require_openai_key()`), as the ingest URL is: a process that never embeds starts without it.
- The `tei` service starts only with `--profile local-embeddings`, and is used with `REMITOPS_EMBEDDINGS__PROVIDER=tei` and the model's name and dimensions. Its memory limit is 8 GB, with the measurements above beside it.
- Everything else in ADR-0008 holds for both providers: one finite vector of the stated length per text or nothing, a model that cannot hold the largest chunk refused before any text is sent, no truncation, temporary or not by status alone, no redirects, errors that name neither texts nor key.

## Consequences

- Embedding needs an OpenAI key and is paid per token. The corpus today (about 1,800 chunks, a few hundred tokens each) costs cents to embed in full; a second run embeds only new chunks (S2-7b).
- Runbook text, already redacted (§6.3), is sent to OpenAI. Nothing else is: no question, no user, no identifier beyond the text.
- OpenAI publishes no revision of a model, so a silent change on its side cannot be detected; `revision` is recorded as none. The local model's revision is pinned and checked.
- OpenAI does not truncate, but it does not tell an input over its limit apart from other refusals by anything but its words, which are never read. So with OpenAI a chunk over the limit fails the request, rather than being left out alone as with the local server. `check_fits()` keeps every chunk the chunker can make at most 6,032 tokens against OpenAI's 8,192, so this is a guard, not an expected path.
- Vectors take twice the space of the local model's (1,536 dimensions against 768), still under pgvector's 2,000 for HNSW.
- The local path is still tested the same way, through its fake, and can be checked on a machine with memory to spare.

## Alternatives considered

- **Keep the local model as the default, with a higher memory limit:** it needs more than 3 GB of a 7.6 GB machine before it serves anything, and squeezes the rest of the stack. Rejected as the default; kept as an option.
- **Run the local model only while embedding:** saves memory between runs, but every ingestion would wait minutes for a warm-up, and the question side (S2-8) needs the model whenever someone asks. Rejected.
- **A 512-token local model:** cheap to start, but it breaks whole-or-not-at-all for exactly the code chunks that matter most (ADR-0008). Rejected.
- **Skipping the warm-up:** upstream TEI has no flag for it; a patched image would be a fork to maintain. Rejected.
