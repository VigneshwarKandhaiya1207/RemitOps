# ADR-0006: The retrieval cache holds chunk IDs only, under keys a corpus generation retires, and every hit is read again under row-level security

- **Status:** Accepted
- **Date:** 2026-12-24

## Context

Hybrid search (design §7) costs an embedding call for the query and two index scans. The same questions repeat during an incident, so caching results is worth it.

A retrieval cache is also an easy way to break the permission model:

- **Access changes.** A chunk's document may lose a reader, or a user may lose a role, after a result was cached. A cache that serves content would keep showing that user text they may no longer read.
- **The corpus changes.** Documents are added, edited and removed by ingestion (ADR-0005). A stale result could cite a chunk that no longer exists, or miss a new one.
- **Deleting stale keys is fragile.** Working out which cached queries a changed chunk could affect is not possible in general, and scanning Redis for keys is slow and racy.
- **Redis is shared and evicts.** The cache instance runs `allkeys-lru`; anything in it can disappear at any time.

## Decision

1. **The cache is an optimisation, never an authority.** It stores chunk IDs, vector similarity and fused scores. It **never stores chunk text or generated answers.**
2. **Every key contains everything the result depends on:** `ret:v2:{corpus_gen}:{model_id}:{retrieval_cfg_hash}:{acl_fp}:{sha256(normalized_query)}`, with a 10-minute TTL. The parts, and what changes each, are listed in design §7.1. As built (S2-11): `retrieval_cfg_hash` covers the settings and code that rank, not the evidence gate's, which is never cached, nor the chunker version, as re-chunking moves the generation; `acl_fp` covers the policy version, the user's subject, roles and teams, since an access entry may name one person; and the question is the redacted text, its spaces collapsed, exactly as searched. The key's format is `ret:v1`.
3. **Invalidation is by key, not by deletion.** A statement-level trigger on documents, chunks, access entries, the embedding model registry and the embedding tables increments `corpus_state.generation`. Every retrieval key contains the generation, so after any change all older keys are unreachable at once. Nothing is scanned or deleted; LRU and the TTL remove them.
4. **The generation and the search are read in one transaction**, so they describe the same snapshot. A result computed from newer data can at worst be stored under an older key, which nobody reads any more.
5. **Every cache hit is read again from Postgres under row-level security.** The chunks are loaded by ID as the user; a chunk that was deleted, or that the user may no longer read, is simply not returned, **even before the new generation is visible.** The evidence gate then runs on what came back.
6. **Generated answers are never cached.** An answer contains content, so it could outlive a permission change, and chat answers depend on live telemetry. Provider-side prompt caching is allowed, because it is keyed by the exact prompt the user is already entitled to send.
7. **The embedding cache** (`emb:{model_id}:{model_revision}:{sha256(text)}`, 30 days) is never invalidated: an embedding is a pure function of model, revision and text. As built (S2-12): `emb:v1:{sha256(provider, model, revision, dimensions)}:{purpose}:{sha256(text)}`, since a local model embeds a question and a document differently, and the vector depends on what the provider serves rather than on a registry row.

## Consequences

- Three independent mechanisms protect correctness: the generation in the key, the same-snapshot read, and the re-read under RLS. A mistake in one does not leak data; a mistake in the first two at worst serves a ranking up to 10 minutes old, filtered by RLS.
- Any write to the corpus empties the retrieval cache, all of it. With a corpus that changes a few times a day this costs little; it is why ADR-0005 makes a run that changes nothing write nothing.
- A cache hit still costs one indexed read from Postgres. That is the price of never trusting the cache, and it is small next to the embedding call and the two scans it saves.
- The re-read may return fewer chunks than were cached. The evidence gate can then refuse to answer (`insufficient_evidence`), which is the correct outcome when access was withdrawn.
- Tests must cover every invalidating event (ingest, access change, model switch, policy change, settings change) and the withdrawn-access case on a cache hit.

## Alternatives considered

- **Cache chunk text or whole answers:** faster on a hit, but content could outlive a permission change. Rejected.
- **Delete affected keys when the corpus changes:** needs to know which queries a chunk could match, which is not possible in general, and a scan of Redis races with concurrent writes. Rejected in favour of the generation.
- **Short TTL as the only invalidation:** simple, but serves stale and possibly withdrawn results for the whole TTL. Kept only as a backstop.
- **One cache per user:** removes the access question for that user's own keys, but lowers the hit rate to almost nothing and still goes stale when the corpus or the user's access changes. The ACL fingerprint gives the same separation for users with the same roles and teams, with sharing between them.
- **No retrieval cache:** always correct, at the cost of an embedding call and two scans per question. Kept possible: the read path treats an unavailable cache as a miss, so it works without one.
