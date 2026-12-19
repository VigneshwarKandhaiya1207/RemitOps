# RemitOps architecture diagrams

The editable source of every diagram lives in Lucidchart. The PNGs in this folder are exports of those documents. When a diagram changes in Lucid, export it again and replace the PNG here in the same commit.

| # | Diagram | PNG | Editable source |
|---|---|---|---|
| 1 | System architecture | [01-system-architecture.png](01-system-architecture.png) | [Lucid: RemitOps - Architecture, page 1](https://lucid.app/lucidchart/bd4c6b10-c7ea-4faf-8da7-28db45ad94c9/edit) |
| 2 | Incident workflow (LangGraph) | [02-incident-workflow.png](02-incident-workflow.png) | [Lucid: RemitOps - Architecture, page 2](https://lucid.app/lucidchart/bd4c6b10-c7ea-4faf-8da7-28db45ad94c9/edit) |
| 3 | Permission model | [03-permission-model.png](03-permission-model.png) | [Lucid: RemitOps - Architecture, page 3](https://lucid.app/lucidchart/bd4c6b10-c7ea-4faf-8da7-28db45ad94c9/edit) |
| 4 | Flow A: login, token refresh, revocation | [04-flow-a-auth.png](04-flow-a-auth.png) | [Lucid: Flow A](https://lucid.app/lucidchart/f8405fa9-f29f-4ee7-8ca3-6d5e9b628f8e/edit) |
| 5 | Flow B: incident lifecycle, steps 1-22 | [05-flow-b-incident-part1.png](05-flow-b-incident-part1.png) | [Lucid: Flow B](https://lucid.app/lucidchart/6eef3748-a6e0-4179-ac68-6df55c86edfd/edit) |
| 6 | Flow B: incident lifecycle, steps 23-44 | [06-flow-b-incident-part2.png](06-flow-b-incident-part2.png) | [Lucid: Flow B](https://lucid.app/lucidchart/6eef3748-a6e0-4179-ac68-6df55c86edfd/edit) |
| 7 | Data model (ERD), top half | [07-data-model-erd-part1.png](07-data-model-erd-part1.png) | [Lucid: RemitOps - Data model (ERD)](https://lucid.app/lucidchart/9db22dfd-1559-4fad-a5ce-4e00a6bfb40a/edit) |
| 8 | Data model (ERD), bottom half: graph outbox, extractions, corpus state | [07-data-model-erd-part2.png](07-data-model-erd-part2.png) | [Lucid: RemitOps - Data model (ERD)](https://lucid.app/lucidchart/9db22dfd-1559-4fad-a5ce-4e00a6bfb40a/edit) |

Flow B and the data model are exported in two parts each because the full diagram is larger than Lucid's PNG export limit.

**Pending diagram updates.** These changes from 2026-12-20 are in the PRD and design spec but not yet drawn: the Redis cache box on diagram 1 should read "embeddings + retrieval chunk IDs only; keys include corpus generation, model and ACL fingerprint; no answers cached" (design spec §7.1), the data tier on diagram 1 should show Supabase Postgres (schema `remitops`, Data API off; ADR-0003) instead of Neon, and needs a Neo4j box (ontology-guided knowledge graph, a projection of Postgres holding IDs only; see design spec §7.2 and ADR-0002); and the permission table on diagram 3 needs the row "Approve low (where the autonomy ceiling requires it)". The text documents are authoritative until the diagrams are redrawn.

## System architecture

![System architecture](01-system-architecture.png)

## Incident workflow

![Incident workflow](02-incident-workflow.png)

## Permission model

![Permission model](03-permission-model.png)

## Flow A: authentication

![Flow A](04-flow-a-auth.png)

## Flow B: incident lifecycle

![Flow B part 1](05-flow-b-incident-part1.png)
![Flow B part 2](06-flow-b-incident-part2.png)

## Data model

Tables are grouped by area: identity, policy and audit; incidents, agent runs and evaluation; actions and approvals; chat and call ledgers; knowledge. LangGraph checkpoint tables are created and managed by the LangGraph Postgres checkpointer and are not drawn.

![Data model, top half](07-data-model-erd-part1.png)
![Data model, bottom half](07-data-model-erd-part2.png)
