# ADR-0008: Embeddings come from a pluggable provider, run locally by default, and a chunk is embedded whole or not at all

- **Status:** Accepted
- **Date:** 2026-12-30
- **Amended by:** ADR-0009 (OpenAI is the default; the local model is optional)

## Context

Hybrid search (S2-8) needs a vector for every chunk. The design names an `EmbeddingProvider` protocol with OpenAI and Hugging Face implementations, one table per model and a registry, and leaves the Hugging Face model open (§19).

What constrains the choice:

- **Chunk size.** A chunk is its heading path and content. Its target is about 500 tokens, but a code block is kept whole up to 1,500 tokens (ADR-0007), so a chunk can be well over 1,500 tokens with its path. Many small embedding models stop at 512 tokens, and some cut the rest off without an error. A code chunk embedded in part would be matched by half a manifest, which ADR-0007 exists to prevent.
- **Token counts.** The chunker counts tokens by a conservative estimate, one per three bytes of UTF-8. A model's tokenizer can count more than that for text dense in symbols, such as YAML or shell, so the estimate alone cannot prove that a chunk fits.
- **No faking.** The local stack must run a real model, with nothing stubbed, and with no account or key needed to try it.
- **Data leaving.** Redaction runs on the whole document before anything is stored or embedded (§6.3), so no secret or personal data reaches a provider. A hosted provider still receives runbook text.
- **pgvector.** An HNSW index takes vectors of up to 2,000 dimensions.

## Decision

**An `EmbeddingProvider` protocol, with two implementations: Text Embeddings Inference running `nomic-ai/nomic-embed-text-v1.5` locally, the default, and OpenAI's `text-embedding-3-small`. A chunk is embedded whole or not at all, checked in code.**

### The protocol (`knowledge/embeddings.py`)

- A provider states its `model`, `revision`, `dimensions` and `max_input_tokens`, and offers `embed(texts, purpose)`, where `purpose` is `document` (a chunk) or `query` (a question).
- Each call returns exactly one vector per text, in order, each of exactly `dimensions` floats. Anything else is refused in code, as a provider error, never stored.
- A provider batches texts within its own limits (texts per request, tokens per request).
- Timeouts, lost connections, 429 and 5xx are temporary errors, retried by the task; any other answer is permanent. No redirects and bounded timeouts, as the GitHub fetcher. OpenAI is reached over HTTPS at its fixed address; the local server over the Compose network, at its configured address.

### The models

| | Default: local | Alternative: hosted |
|---|---|---|
| Server | Text Embeddings Inference (Hugging Face), CPU image, a Compose service | OpenAI's embeddings endpoint |
| Model | `nomic-ai/nomic-embed-text-v1.5`, revision pinned | `text-embedding-3-small` |
| Dimensions | 768 | 1,536 |
| Input limit | 8,192 tokens | 8,192 tokens |
| Purpose | Each text is prefixed `search_document: ` or `search_query: `, as the model requires | The same text either way |
| Licence, key | Apache-2.0; no key | An API key (`SecretStr`), paid per token |

The local model is the default so that the stack runs a real model with no account, and runbook text stays on the machine. Either can be active: the setting names the provider and the model, and switching between them is S2-7c. The image is pinned by digest and the model by its revision when S2-7a is written, after checking both providers' current documentation.

### Whole or not at all

1. **At start-up**, the model's input limit must cover the largest chunk the chunker can make: the code ceiling, plus the heading path and the purpose prefix, with a margin for the difference between our estimate and the model's tokenizer. If not, the process refuses to start: the settings, not a model call, decide it.
2. **Every request is sent with truncation off** (TEI's `truncate: false`; OpenAI does not truncate). An input over the limit is an error, never a shortened vector.
3. **A chunk refused for its length** is not embedded, is counted and logged by its ID, and stays findable by full text. It is never embedded in part, and it is never split again to fit: its cut points are the chunker's.

### Where vectors are kept (S2-7b and S2-7c, recorded here so the protocol serves them)

- One table per model, `embeddings_<slug>`, with `vector(n)` and an HNSW index (`vector_cosine_ops`), keyed by chunk ID and removed with its chunk. A migration creates each table; no role that runs at request time can create one.
- A registry, `embedding_models`, records each model's provider, name, revision and dimensions, and which one is active.
- Vectors are written by a job of their own on the bulk queue after each ingestion, never inside the ingestion's write transaction, so no model call is made while a source's lock is held. A chunk kept by its hash keeps its ID (ADR-0005), so it keeps its vector.
- Switching models fills the new table with the same job while search keeps using the old one, then switches in one transaction.

## Consequences

- The local stack gains a service: TEI with a ~550 MB model, downloaded once and cached in a volume. CPU embedding is slower than a hosted API; the first full ingestion takes minutes, not seconds, and later runs embed only new chunks.
- The protocol's `purpose` is needed from the start, because the default model embeds documents and questions differently. A provider that ignores it still takes it.
- A chunk refused for its length is a visible gap, not a silent one. If one appears on the real corpus, the fix is the chunker's limits (a lower code ceiling, a new chunker version), not the embedder.
- OpenAI's vectors are twice the size of the local model's: about 6 KB a chunk against 3 KB, before the index. Both are under pgvector's 2,000-dimension limit for HNSW.
- Tests answer as each API documents, through fake transports, as the fake GitHub does. That a real TEI embeds the largest fixture chunk whole is checked by a command run against the stack.

## Alternatives considered

- **sentence-transformers inside the worker image:** a real local model with no extra service, but it brings torch into the image (gigabytes) and loads the model in every worker process. Rejected.
- **A small 512-token model (`all-MiniLM-L6-v2`, `bge-small-en-v1.5`):** fast and small, but a code chunk of 1,500 tokens would not fit, and some servers cut long inputs off silently. Rejected: it breaks whole-or-not-at-all for exactly the chunks that matter most.
- **`BAAI/bge-m3`:** 8,192 tokens and strong results, but over half a billion parameters, slow on CPU for a demo stack, and 1,024 dimensions. Kept as an option for a machine with a GPU.
- **Hugging Face's hosted Inference Providers:** no local service, but needs an account and a token, and sends runbook text out by default. Rejected as the default; a provider for it can be added behind the same protocol.
- **The OpenAI SDK:** convenient, but one endpoint does not need a dependency, and our own client keeps the same rules as the fetcher (HTTPS only, no redirects, bounded timeouts) and the same fake transport in tests. Rejected.
- **Embedding inside the ingestion transaction:** simpler, but a model call would hold the source's lock for minutes, as a fetch would (S2-6d keeps fetching outside). Rejected.
