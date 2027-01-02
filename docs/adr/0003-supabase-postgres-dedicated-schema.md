# ADR-0003: Supabase Postgres, with RemitOps data in a dedicated schema the Data API cannot reach

- **Status:** Accepted
- **Date:** 2026-12-20
- **Supersedes:** the Neon choice in the PRD and technical design

## Context

RemitOps needs a managed Postgres with pgvector and row-level security (RLS), reachable from a laptop and from a hosted demo. The design originally named Neon. The project now uses **Supabase**.

For our purposes Supabase is standard Postgres with pgvector and RLS, plus two things that matter for this design:

1. **Connection pooling through Supavisor.** The transaction pooler (port 6543) does not support server-side prepared statements. The session pooler (port 5432 on the pooler host) and the direct connection support them. Pooler logins take the form `<role>.<project-ref>`.
2. **An automatic HTTP API (the Data API, built on PostgREST) and a GraphQL API.** Any schema listed under "Exposed schemas" in the project's API settings can be queried over HTTP by anyone holding the project's public `anon` key, limited only by table grants and RLS. In 2026 Supabase stopped granting new `public` tables to the API roles automatically, but custom schemas keep whatever grants and default privileges they are given, and exposure is a dashboard setting that can change at any time.

RemitOps enforces every permission in its own code and in RLS keyed on settings that only the application sets (`remitops.subject`, `remitops.roles`, `remitops.teams`). A request that reached our tables through the Data API would bypass the FastAPI layer, the policy engine, the guardrails and the audit log. Even with RLS on, that path must not exist.

## Decision

1. **Use Supabase** as the hosted Postgres (pgvector, RLS). Local development and CI keep a `pgvector/pgvector` container, so neither needs a Supabase project.
2. **All RemitOps tables, views, functions and sequences live in a dedicated `remitops` schema.** Nothing is created in `public`.
3. **Three independent layers keep the Data API away from that schema:**
   - **Not exposed:** `remitops` is never added to "Exposed schemas". The project's Data API should be switched off entirely, since RemitOps does not use it.
   - **No grants:** the first migration revokes everything on schema `remitops` from `PUBLIC`, `anon` and `authenticated`, and sets default privileges so that future objects are not granted to them either. `service_role` gets no grants either: RemitOps never uses Supabase keys.
   - **RLS still forced:** every table holding team, service or owner data keeps `FORCE ROW LEVEL SECURITY`, so even a misconfigured grant returns no rows without the application's session settings.
4. **Dedicated database roles, as before:** `remitops_migrator` owns the schema and runs Alembic through the session pooler or the direct connection. `remitops_app` has only the grants it needs, is not the owner, and connects through the transaction pooler. `remitops_ingest`, added with ingestion, is held only by the bulk worker. It may write documents, their access entries and their chunks, read the registry of sources and their readers, and record its own runs in the audit log without reading it, and nothing else; the database checks each row it writes against that registry, which only the migrator writes. All set `search_path = remitops`, and none is a member of another.
5. **The application engine disables prepared statements** (`prepare_threshold=None`), as already required for any transaction pooler.
6. **A test proves the boundary.** An integration test connects as `anon` and asserts that it can neither see the `remitops` schema's tables nor read a row from them. It runs in CI against the container, where the Supabase roles are created by a fixture, and can be run against the hosted project. Since S2-15 one checker does both (`remitops/core/data_api_boundary.py`): from the catalog, no privilege of `anon`, `authenticated`, `service_role` or `PUBLIC` on the schema, its tables, views, sequences, columns or functions, and no default privilege that would grant them one; then, as each role, no table listed or read. Against the hosted project it runs as `python -m remitops.core.data_api_boundary`, read-only. Supabase keeps the exposed schemas outside Postgres, so that layer is checked in the project's settings. First checked on 2027-01-02: the Data API is on, with two schemas exposed and `remitops` not among them.

## Consequences

- The Data API bypass is closed three ways, and the test fails if any future migration or grant reopens it.
- Supabase's own dashboard tools (table editor, auto-generated API docs) will not show RemitOps data unless a developer connects with the migrator role. That is acceptable: the application and Alembic are the only clients.
- Free Supabase projects pause after about a week without database activity. A paused demo project must be restored from the dashboard before a demo; CI is unaffected because it uses a container.
- Supabase's database branching is a paid feature, so CI does not create a database per run. The container gives each CI run a fresh database instead.
- Moving to another Postgres host later needs only new connection strings: nothing in the code depends on Supabase.

## Alternatives considered

- **Neon:** a good fit technically. Not chosen because the project uses Supabase; Neon is in use elsewhere.
- **Tables in `public`, protected by RLS only:** relies on a single control and on Supabase's default grants, which changed during 2026. Rejected.
- **Use the Data API as RemitOps' data layer:** would move authorisation into Postgres roles and JWT claims managed by Supabase, bypassing our deterministic harness and audit trail. Rejected.
- **Self-hosted Postgres:** full control, but more operational work for a reference project. Kept possible: the code is host-neutral.
