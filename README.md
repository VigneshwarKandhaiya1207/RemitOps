# RemitOps

**IT incident agents that act only within your remit.**

RemitOps answers IT operations questions from runbooks, and shows each person only what they are allowed to read. Permissions are enforced in code and in the database, never by the model.

- **Built:** sign-in, a permission check on every route, a tamper-evident audit log, runbook ingestion from three open-source collections, hybrid search under row-level security, an evidence gate, and the evaluation that measures them.
- **Not built yet:** the incident agents, the knowledge graph and approvals. They are designed in the [technical design](docs/superpowers/specs/2026-12-20-remitops-design.md) and planned in the [roadmap](docs/superpowers/plans/2026-12-20-roadmap.md).

## Demo

One question on the running stack, from two demo users signed in through the real login flow ([how to run it](docs/development.md#the-demo)):

```text
Question: "A pod keeps restarting every few minutes. What should I check?"

vera.viewer (viewer, team payments)
  200: 8 hits, evidence gate passed
    1. content/en/docs/tasks/debug/debug-application/determine-reason-pod-failure.md (Determine the Reason for Pod Failure > Before you begin), similarity 0.58
    2. content/runbooks/kubernetes/KubePodCrashLooping.md (Kube Pod Crash Looping > Mitigation), similarity 0.57
    3. alerts/openshift-container-storage-operator/ODFCorePodRestarted.md (ODFCorePodRestarted), similarity 0.56

adam.admin (admin)
  403: refused, nothing searched
```

The viewer may read runbooks and gets them, with the evidence gate's verdict. The admin may not, because an administrator never operates: the request is refused before anything is searched or embedded, and the refusal is audited. Postgres also filters runbooks by team. Every reading role may read the three real collections, so that part is shown by the integration tests.

## How a question is answered

```mermaid
flowchart LR
    B[Browser: one session cookie] --> E[Traefik: TLS and headers]
    E --> A[API: session and CSRF]
    A --> P{runbook.read?}
    P -- no --> R[403, audited]
    P -- yes --> U[Transaction as the user]
    U --> S[(Postgres: row-level security)]
    S --> F[Vector and full-text lists, fused]
    F --> G{Evidence gate}
    G -- strong --> H[Hits]
    G -- weak --> I[insufficient_evidence]
```

Postgres filters both lists before they are fused, so no unreadable runbook is ever a candidate, and the gate decides in code whether to ask a model at all.

## Results

Retrieval on the real runbooks (457 documents, 1,783 chunks), asked as a reader under row-level security. Hit@8 means the answer is among the first eight results; MRR rewards finding it higher up.

| Run | Questions | Hybrid Hit@8 | Hybrid MRR | Vector-only Hit@8 | Vector-only MRR |
|---|---|---|---|---|---|
| [Baseline](eval/reports/2027-01-01-baseline.md) | 60 | 0.867 | 0.556 | 0.950 | 0.768 |
| [Full text finds alert names](eval/reports/2027-01-02-full-text-weight-0.5.md) | 60 | 0.900 | 0.691 | 0.950 | 0.768 |
| [Full text only for questions that name something](eval/reports/2027-01-02-without-names-0.md) | 60 | 0.950 | 0.793 | 0.950 | 0.768 |
| [Held-out questions](eval/reports/2027-01-02-holdout.md) | 40 | 0.700 | 0.582 | 0.700 | 0.582 |

The evidence gate refuses 23 of the 24 questions the runbooks do not answer, and 2 of the 60 they do.

## What I got wrong

- **Hybrid search started out worse than vector search alone.** The first evaluation found full-text matches pushing the right runbook down.
- **Tuning only narrowed the gap.** Finding alert names and halving the text weight still left hybrid behind, entirely on questions that describe a symptom. What closed it was not searching those by text at all.
- **The main question set flattered the search.** Forty held-out questions, over runbooks it never used, put Hit@8 at 0.700, not 0.950. Questions in a user's own words are the real weakness; a reranker is next.
- **The documentation claimed more than the code.** It said text repeated across runbooks supports an answer once. Each copy was hashed with its heading, so 42 of the 45 texts the real runbooks repeat counted as separate sources, mostly sections shared by sibling alerts. Fixed in S2-9c.
- **The hosted database had never been migrated.** The first [Data API boundary check](docs/adr/0003-supabase-postgres-dedicated-schema.md) on Supabase found a missing default privilege, before any data was there.

## How it stays safe

An agent that investigates incidents must never be its own police: a model can be talked out of its rules by an instruction planted in a log line or a runbook. So every permission is a deterministic check in code, in layers, so that no single mistake grants access ([ADR-0001](docs/adr/0001-deterministic-enforcement.md)).

| Layer | Enforces | Status |
|---|---|---|
| 0. Import contracts | Agent code cannot import the code that performs actions | **In place** since S0-2, checked in CI ([contracts](docs/architecture/import-contracts.md)) |
| 1. Route dependency | Every API route requires an authenticated user with the right role | **In place** since S1-10: each route names its permission, and every refusal is audited |
| 2. Tool visibility | The model is only shown the tools the user's role allows | Planned (S4-5) |
| 3. Tool call re-check | Every tool call is checked again, with its arguments, before it runs | Planned (S4-6) |
| 4. Row-level security | Postgres returns only rows the user may see, whatever query runs | **In place** since S2-3, for runbooks |

## Quick start

You need Docker with Compose v2, [uv](https://docs.astral.sh/uv/) and a POSIX shell such as Git Bash.

```bash
git clone https://github.com/VigneshwarKandhaiya1207/RemitOps.git && cd RemitOps
cp .env.example .env
uv sync
docker compose -f infra/compose.yaml --env-file .env up -d --build --wait
curl -s http://127.0.0.1:8001/readyz
```

To sign in, add two host names and trust the local certificate authority: see [development](docs/development.md).

## Learn more

- [What RemitOps does today](docs/features.md), area by area
- [Developing RemitOps](docs/development.md): the platform, the checks, the evaluation and the demo
- [Product requirements](docs/PRD.md), [technical design](docs/superpowers/specs/2026-12-20-remitops-design.md) and [roadmap](docs/superpowers/plans/2026-12-20-roadmap.md)
- [Architecture diagrams](docs/architecture/README.md), including what is planned
- [Decisions](docs/adr), one record each, from the [template](docs/adr/0000-template.md)
- [Runbook sources](SOURCES.md) and their licences

## Licence

[MIT](LICENSE)
