# ADR-0002: Ontology-guided GraphRAG with Neo4j as an index, not an authority

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

Incident reasoning involves many multi-hop questions: what depends on this service, what changed upstream, which runbooks describe this alert's symptoms and their fixes. Vector and full-text search find similar text but cannot follow relationships. A knowledge graph can.

There are several ways to build one. A model can extract entities freely, infer its own schema, or fill in a schema we define. The graph can also be built deterministically from systems of record such as the CMDB.

Neo4j Community (2026.x) supports Cypher 25 and native vector search, but has **no access control**. Role-based and fine-grained security are Enterprise or Aura features. The official `neo4j-graphrag` Python package stores chunk text in the graph by default, and its retrievers return that text to the model.

## Decision

1. Use **Neo4j Community** as the graph store, with AuraDB supported by configuration.
2. Build an **ontology-guided knowledge graph** with two layers:
   - a **topology layer** built deterministically from the CMDB (services, teams, changes, incidents);
   - a **knowledge layer** extracted from runbooks with the `neo4j-graphrag` extractor, constrained by a version-controlled ontology and checked by our own deterministic validator.
3. Treat the graph as an **index, never an authority**:
   - Neo4j stores identifiers and structure only: no document text, no embeddings;
   - every identifier the graph returns is re-loaded from Postgres under row-level security;
   - traversal is limited to the user's allowed services, computed from Postgres and passed as a parameter;
   - ownership, risk and permissions are never read from the graph.
4. Keep **Postgres as the system of record**. Validated extractions are stored in Postgres, and the graph is an idempotent projection from an outbox that can be rebuilt without re-running extraction.
5. Run graph reads only through **fixed, parameterised Cypher templates** in read-only sessions. No model-written Cypher.
6. **Do not build community summaries.**

## Consequences

- Multi-hop questions become answerable, and the retrieval ablation measures whether the graph actually improves results.
- Adding the graph does not widen what any user can see: every security decision still rests on Postgres RLS and code.
- We give up some SDK conveniences (its writer and text-returning retrievers) and own the projector and query templates ourselves.
- Extraction costs model calls, but only once per document version; rebuilds are free.
- Two stores must stay consistent. The outbox, idempotent projection, rebuild command and corpus-generation bump handle this.

## Alternatives considered

- **Recursive SQL over a dependency table, no graph database:** simpler, but weaker for multi-hop knowledge over extracted entities, and less representative of how knowledge graphs are built in practice.
- **Apache AGE (graph inside Postgres):** would inherit RLS, but we found no support for the extension on Supabase's hosted platform.
- **Schema-free or model-inferred extraction:** the graph's shape would depend on the model and on whatever documents say, including planted content.
- **Text-to-Cypher retrieval:** a direct injection path into the database.
- **Community summaries:** model-written text that mixes content from documents with different access lists, so no single access list is correct for it.
- **Neo4j Context Engine or Aura Agent:** hosted and in preview or proprietary, so a public repository could not be reproduced. Their agent runtimes would also bypass our deterministic harness.
- **Neo4j Enterprise for fine-grained access control:** licence cost, and it would split permission logic across two systems instead of keeping one authority.
