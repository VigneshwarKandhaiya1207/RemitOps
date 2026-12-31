# ADR-0005: Ingestion is incremental: a file, a document and a chunk are each redone only when their own input changed

- **Status:** Accepted
- **Date:** 2026-12-24

## Context

Sources are ingested again whenever their pinned commit moves, and the same run may also be delivered twice (task deliveries are at least once). Most files are unchanged between two commits. When a runbook is edited, usually one section changes: for example, new checks are added in the middle of Diagnosis.

Redoing everything on every run is correct, but it has costs beyond the embedding bill:

- every chunk gets a new ID, so citations, graph extractions and cached retrieval results that name chunk IDs all go stale;
- every run bumps the corpus generation, so the retrieval cache never stays warm;
- the work grows with the size of the corpus, not with the size of the change.

The original design compared one SHA-256 hash per document and relied on the Redis embedding cache (`emb:{model_id}:{model_revision}:{sha256(text)}`, 30 days) to avoid re-embedding unchanged chunk text. That leaves three gaps:

1. **Every file is downloaded before its hash is compared**, although the tree API already gives each file's Git hash.
2. **Reuse of embeddings depends on Redis**, which is an optimisation and never an authority (design §7.1). After 30 days, or after LRU eviction, an edited runbook re-embeds every chunk.
3. **A change to the chunker or to the redaction patterns** changes no file's hash, so unchanged documents would keep chunks made by the old rules for good.

## Decision

1. **A document is identified by its source and its path** (`UNIQUE (source_id, path)`, as today). A renamed file is a removal and an addition.
2. **Each document records what it was made from:** the file's **Git blob hash** (from the tree), its **SHA-256 content hash** (as today), the **chunking key** and the **redaction patterns version**. The chunking key is everything the chunks depend on besides the text: the chunker version (ADR-0004), the three limits and the token counter, for example `chunker=1;target=500;overlap=0.15;merge=100;tokens=estimate`. The limits are settings, so a version alone would miss a change to them.
3. **A file is unchanged** when its Git blob hash, the chunking key and the redaction version all equal the stored ones. An unchanged file is **not downloaded, not parsed and not written**. The fetcher is given the stored blob hashes and skips those files.
4. **A changed file** (new blob hash) is downloaded, hash-checked, parsed, chunked and redacted again. Its `version` goes up by one when its content changed; a new chunking key or redaction version re-chunks it without a new content version.
5. **Each chunk records the SHA-256 of the exact text that is embedded**: the heading prefix and the redacted content (ADR-0004, rule 7). This is the same hash as the embedding cache key, so the two can never disagree.
6. **Re-chunking a document reconciles its chunks by that hash.** A new chunk whose hash matches an old chunk of the same document keeps the old row, its ID and its embeddings; only its position is updated. Old chunks with no match are deleted, which removes their embeddings. New chunks with no match are inserted and embedded. Identical text appearing twice in one document is matched in order.
7. **A file gone from the folder, or a source gone from `sources.yaml`,** has its documents removed, with their chunks, access entries and embeddings.
8. **A run that changes nothing writes nothing.** No statement touches an unchanged row, so the corpus generation does not move and the retrieval cache stays valid (ADR-0006).
9. All of a source's changes are written in **one transaction, under one lock per source**, so a search never sees a half-updated source and two deliveries of the same task never run at once.

## Consequences

- When one section of a runbook is edited, only the chunks of that section are re-embedded. Chunks elsewhere keep their IDs, so citations and graph extractions that name them stay valid.
- A second run of the same commit downloads nothing and changes nothing, which tests can check directly.
- The Redis embedding cache becomes a second line: it still saves calls for identical text in another document, or text that was deleted and comes back, but correctness and cost no longer depend on it.
- Changing the chunker or the redaction patterns re-processes the whole corpus, deliberately. Both versions must be bumped whenever their behaviour changes; a test pins each version to a fixture's output, so a behaviour change without a version change fails.
- Migration 0009 adds `documents.chunking`, `documents.redaction`, `chunks.content_hash` and `chunks.heading_text` (the path as one string, kept equal to it by a check, because a generated full-text column cannot call `array_to_string`); `documents.git_blob_sha` follows with the fetcher change (migration 0012, S2-6d). `UNIQUE (document_id, ordinal)` must become deferrable, so that kept chunks can be renumbered inside the transaction.
- The fetcher's interface gains the stored blob hashes. A skipped file is never read, so its licence and content are trusted from the run that first stored it; the licence file itself is always fetched and checked.
- Statement-level triggers fire even for statements that change no rows. The corpus-generation trigger must count the changed rows (through its transition tables) or the ingest code must not issue empty statements, or decision 8 does not hold. The ingest code issues none (S2-6c), and the trigger counts them as well (S2-10): a statement, or a cascade, that changes no row does not move the generation.

## Alternatives considered

- **Re-ingest everything on every run:** simplest and always correct, but chunk IDs churn, the retrieval cache is invalidated by every run, and cost grows with the corpus. Rejected.
- **One hash per document, embeddings reused only through Redis:** the original design. It leaves the three gaps in the context. Rejected.
- **Patching chunks from a text diff of the old and new file:** reuses the most, but is complex and fragile, and still has to agree with the chunker's own boundaries. Matching by hash after chunking gives the same reuse for unchanged sections with none of that logic. Rejected.
- **Content-defined chunking** (boundaries from a rolling hash, as rsync does): boundaries survive edits well, but ignore headings and code blocks, which ADR-0004 requires. Rejected.
- **Comparing the SHA-256 hash only, without the Git blob hash:** avoids depending on Git's SHA-1, but needs every file downloaded first. The blob hash is used only to skip work; integrity still rests on the hash check of every downloaded file. Rejected.
