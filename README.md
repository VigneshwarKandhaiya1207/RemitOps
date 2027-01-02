# RemitOps

**IT incident agents that act only within your remit.**

RemitOps is a public reference implementation of governed AI agents for IT operations: multi-agent incident triage and remediation where every permission check and guardrail is enforced deterministically in code, never delegated to the language model.

> **Status:** the foundation, sign-in, permission checks on every route, row-level security for runbooks and the background workers are in place; what is still planned is marked as such. See the [roadmap](docs/superpowers/plans/2026-12-20-roadmap.md), the [product requirements](docs/PRD.md) and the [technical design](docs/superpowers/specs/2026-12-20-remitops-design.md).

## The model proposes, code decides

An agent that investigates incidents for people with different permissions must never be its own police: a model can be talked out of its rules by an instruction planted in a log line or a runbook. So every permission and guardrail is a deterministic check in code, in layers, so that no single mistake grants access ([ADR-0001](docs/adr/0001-deterministic-enforcement.md)).

| Layer | Enforces | Status |
|---|---|---|
| 0. Import contracts | Agent code cannot import the code that performs actions | **In place** since S0-2, checked in CI (below) |
| 1. Route dependency | Every API route requires an authenticated user with the right role | **In place** since S1-10: each route names its permission, and every refusal is audited |
| 2. Tool visibility | The model is only shown the tools the user's role allows | Planned (S4-5) |
| 3. Tool call re-check | Every tool call is checked again, with its arguments, before it runs | Planned (S4-6) |
| 4. Row-level security | Postgres returns only rows the user may see, whatever query runs | **In place** since S2-3, for runbooks |

## What exists today

- **API skeleton** (FastAPI): liveness `/healthz`, and readiness `/readyz` that checks Postgres, both Redis instances and Neo4j in parallel, each with a timeout; connections are warmed up at start-up.
- **Configuration** with pydantic-settings: typed, validated at start-up, secrets never printed.
- **Structured JSON logs** with secrets redacted, carrying the OpenTelemetry `trace_id`.
- **Postgres on Supabase or locally**, safe behind a transaction pooler: a least-privilege application role, a separate schema-owner role used only for migrations, an ingestion role that alone writes runbooks, only for the readers the reviewed sources file names, may update only the columns a run writes so that no written row can be moved to other readers, and can reach nothing else, and a dedicated schema the Supabase Data API cannot reach ([ADR-0003](docs/adr/0003-supabase-postgres-dedicated-schema.md)). Alembic migrations refuse to run as any other role.
- **Local platform** in Docker Compose: Postgres with pgvector, two Redis instances (state and cache), Neo4j, a one-shot database setup, the API in a non-root container, and two Celery workers (urgent and normal work in one, bulk work in the other). Images pinned by digest; ports on `127.0.0.1` only.
- **Traces and metrics**: an OpenTelemetry Collector, Jaeger, Prometheus and Grafana, in an optional overlay. The API and each worker process push their metrics to the Collector, which sends them on to Prometheus, so no `/metrics` endpoint is opened: cache lookups by result, chunks a cached search left out under row-level security, embedding-cache texts cached or sent, cache failures, and HTTP requests by route. No label holds a person, a question or a document.
- **Edge**: Traefik as the only public entrance, serving `https://remitops.localhost` (the app) and `https://auth.remitops.localhost` (Keycloak) with TLS 1.2+ and strict SNI, security headers (HSTS, a strict Content-Security-Policy and others), no server-software headers, a 1 MB request body limit, and health probes kept off the public side. Certificates come from a local CA that is name-constrained to `*.localhost`, so its key could not be used for any real site.
- **Identity provider**: Keycloak, configured entirely by a realm file in the repository: six roles, team groups, a web client limited to the authorization code flow with PKCE, client-credentials service accounts, short-lived tokens with rotating refresh tokens, a password policy and brute-force protection. Every one of those settings is checked by tests, against the file and against the running Keycloak.
- **Sign-in**: the OpenID Connect authorization code flow with PKCE, run by the API, so tokens never reach the browser. The browser holds one `HttpOnly`, `SameSite=Strict` session cookie; the tokens stay in Redis, encrypted with AES-256-GCM. Each login works once, only in the browser that started it, and token signatures, issuer, audience and nonce are verified before a session exists. Query strings, which carry the one-time code, are kept out of the API's access log, the traces and the edge's log.
- **Silent refresh**: about a minute before the 5-minute access token expires, the API renews it, re-reads the user's roles and teams from Keycloak, and moves the session to a new ID. A role removed in Keycloak is gone within about 5 minutes; a disabled user is signed out. Simultaneous requests cause exactly one refresh, and a Keycloak outage does not sign anyone out.
- **Sign-out**: signing out ends the session in RemitOps and in Keycloak; if Keycloak is down, the RemitOps session still ends. When an administrator signs a user out in Keycloak, Keycloak sends the API a signed logout token and the session ends at once, without touching the user's other devices. To remove someone's access immediately, disable the account and sign the user out: disabling alone does not notify applications and takes effect at the next refresh.
- **CSRF protection**: a request that changes something needs the session's secret token in a header, and is refused if the browser says it comes from another origin, including a neighbouring subdomain. The check is part of finding out who the user is, so no route can skip it.
- **`GET /api/v1/me`**: the signed-in user's roles, teams and permissions under the active policy version, and the CSRF token. The web UI will use the permissions only to decide what to show; every request is still checked. Everything under `/api/v1` requires a session.
- **Permission checks on every route**: each route under `/api` names the permission it needs, or says that any signed-in user may call it. If one says neither, the API does not start. A refusal answers 403 without saying what is missing, and is logged with the user, the permission, the reason and the policy version.
- **`GET /api/v1/admin/policy`**: the active policy with its version and fingerprint, for administrators only.
- **Knowledge tables** for runbooks: sources (open-source ones with their licence and the commit fetched, or the company's own), documents, who may read each one, and their chunks with a full-text index. Row-level security is on and forced, so not even the tables' owner reads their content without a rule that allows it.
- **Who is asking, in every transaction**: one helper sets the user's subject, roles, teams and capabilities, and a time limit, for that transaction only, so nothing is left for the next user of a pooled connection. A test lists the few places allowed to open a transaction without it.
- **Row-level security for runbooks**: Postgres itself returns only the documents, sections, chunks, code units and links a user may read, through access entries naming their team, their role or them, and only when the policy lets them read runbooks. Each demo user's view is tested in full.
- **Declared sources only**: [`sources/sources.yaml`](sources/sources.yaml) lists the three open-source runbook collections RemitOps may read, each pinned to a full commit, with an allowed licence and who may read it. A source that is not certain is refused, and [`SOURCES.md`](SOURCES.md) credits each one. Fetching takes only the declared folder at that commit, checks every file's Git hash against it and the licence file again, and refuses the whole source if anything does not match. `python -m remitops.workers.ingest --all` queues one run per source on the bulk worker: each writes what changed (new, changed and removed documents) in one transaction, under a lock per source, with the readers, owner team and classification of the registry that setup writes from the file, and the database refuses any other. A second run at the same commit changes nothing.
- **Heading-aware chunking** ([ADR-0004](docs/adr/0004-heading-aware-chunking.md), [ADR-0007](docs/adr/0007-two-level-chunking.md)): Hugo shortcodes rendered as the site shows them, then runbooks cut at their headings, each chunk carrying its heading path from the title down, never cutting a table row, and cutting a code block only above a ceiling (1,500 tokens), and then only where its structure allows: YAML between documents and keys, with the keys above each part repeated, never inside a block scalar; shell between commands, never inside a continued line or a heredoc; never inside a line. Each part is fenced again and numbered. A lead-in such as "Run this:" stays with its code and a command with its output, a long step is split at its own sub-steps with its first sentence repeated on each piece, and every code block is also kept whole as a code unit, with its steps, lead-in and output, for reading at the parent. Every line is quoted from the rendered document as written. Random Markdown checks the rules, and a recorded snapshot of sample runbooks fails any change in output until the chunker's version is raised.
- **Embeddings** ([ADR-0008](docs/adr/0008-embedding-providers.md), [ADR-0009](docs/adr/0009-openai-embeddings-by-default.md)): a provider protocol with OpenAI's `text-embedding-3-small` by default, and a local model, `nomic-embed-text-v1.5` served by Hugging Face's Text Embeddings Inference (pinned image, revision and pooling), behind a Compose profile for machines with memory to spare. A chunk is embedded whole or not at all: truncation is off on every request, a model that cannot hold the largest chunk is refused before any text is sent, and every answer must hold one finite vector of the right length per text. Vectors live in one table per model, registered with the active model in `embedding_models`, under the same row-level security as chunks. They are written by a job of their own on the bulk queue after each ingestion. The job sends only chunks without a vector, of exactly the text whose hash was stored, never inside a transaction, and within a per-run budget. A new model is registered by a migration with a table of its own, filled while search keeps reading the active one. `python -m remitops.knowledge.switch_model <model> <dimensions>` makes it active only when every chunk has a vector, under a lock that stops any chunk or vector from being added or removed meanwhile.
- **Hybrid search** (`knowledge/search.py`): the nearest vectors of the active model and the best full-text matches, each ranked and fused by weighted reciprocal rank fusion, with the weights as settings: the text list weighs half, set from evaluation. Full text matches an alert's name whether the runbook writes it whole (`etcdMembersDown`) or as words ("Kube Pod Crash Looping"), and ranks the chunks matching every word of the question first, then those matching every name. Every row is read as the user, so row-level security filters both lists before fusion and a chunk the user cannot read is never even a candidate. The question is redacted before it is embedded or searched, and is embedded only by the model whose vectors are searched. Golden tests replay vectors the real model made, so rankings are the model's own. `POST /api/v1/runbooks/search` serves it behind `runbook.read`, with the question in the body so it never sits in a URL or an access log; a model switch takes effect at the next search, with no restart.
- **Retrieval cache** ([ADR-0006](docs/adr/0006-retrieval-cache-ids-only.md), `knowledge/retrieval_cache.py`): a search's ranking kept for 10 minutes as chunk IDs only, under a key holding the corpus generation read with the search, the active model, the ranking settings, who is asking and the redacted question. A hit makes no model call, and its chunks are read again under row-level security, so a chunk whose access was withdrawn is never returned from it. Without Redis, search answers from Postgres.
- **Embedding cache** (`knowledge/embedding_cache.py`): every vector kept for 30 days under the model that served it, the purpose and a hash of the text, as the 32-bit floats pgvector stores. The search and the embed job send a provider only the texts it does not already hold, so a question asked again after the corpus changes, or a table filled again, makes no model call.
- **Evidence gate** (`harness/guardrails.py`): code, not a model, decides whether retrieval is strong enough to ask a model at all. The best hit's similarity must reach a threshold calibrated per embedding model on recorded questions, and enough distinct documents must support it, a copy of a runbook in another repository counting once. Below it, no model call is made and the status is `insufficient_evidence`; the only path to a model with evidence goes through the gate.
- **Retrieval evaluation** (`src/remitops/evaluation/`, `eval/`): questions over the real runbooks, each labelled by its document and exact sentences from the answer, so the labels hold when the chunking changes; a label that cannot be found stops the run instead of counting as a miss. Hit@k, MRR and nDCG for hybrid, vector-only and text-only search, by source and by how the question is asked, and the evidence gate's refusals, asked as a reader under row-level security with no cache. The first report, [`eval/reports/2027-01-01-baseline.md`](eval/reports/2027-01-01-baseline.md), shows vector-only search ahead of hybrid (Hit@8 0.950 against 0.867) and the gate refusing 23 of 24 off-corpus questions. [`eval/reports/2027-01-02-full-text.md`](eval/reports/2027-01-02-full-text.md) measures full text that finds names: text-only Hit@8 rose from 0.400 to 0.617. A question that names nothing is now answered by the vector list alone, and hybrid matches vector-only search: Hit@8 0.950 and MRR 0.793 ([`eval/reports/2027-01-02-without-names-0.md`](eval/reports/2027-01-02-without-names-0.md)). A held-out set of 40 questions, 30 asked by symptom, confirmed it ([`eval/reports/2027-01-02-holdout.md`](eval/reports/2027-01-02-holdout.md)) and showed such questions are harder than the main set suggests: Hit@8 0.700. A comparison of chunk targets of 300, 500 and 800 tokens, with and without the heading prefix ([`eval/reports/2027-01-01-chunking-comparison.md`](eval/reports/2027-01-01-chunking-comparison.md)), kept 500 tokens and the prefix: without it, vector-only Hit@8 fell from 0.950 to 0.817.
- **Incremental ingestion** ([ADR-0005](docs/adr/0005-incremental-ingestion.md)): each document records the chunking key (chunker version, limits, token counter) and redaction version its chunks were made with, and each chunk the SHA-256 of its embedded text. Sections and code units are stored too, matched the same way, with each chunk's links to the sections it covers and the code it holds; a link between two documents' rows is refused by the database. A changed runbook keeps the rows and IDs of the chunks whose text did not change, new limits or detectors re-chunk everything without a new version, and a second run writes no row, checked through Postgres row versions. A file whose Git blob hash in the tree is the stored one is not downloaded at all, so a second run of the same commit downloads only the licence file; every file that is downloaded is still hash-checked.
- **Redaction before storage** ([`guardrails/redaction.yaml`](guardrails/redaction.yaml)): emails, public IP addresses, card numbers (Luhn), phone numbers, US SSNs, Aadhaar numbers (Verhoeff), IBANs (mod 97), private keys, JWTs, cloud and API tokens, and the values after a password, secret or Bearer name replaced by `[REDACTED:<kind>]`, while private addresses, example domains, commit hashes and image digests that runbooks need are kept. A match that fails its checksum is tried shorter at a space, so a card followed by its expiry is still caught, and placeholders such as `${PASSWORD}` are kept. Each detector's own examples run whenever the file loads, so a detector that misfires is never used.
- **Background workers** (Celery on Redis core): three queues, each receiving only its own tasks; a task is acknowledged only after it finishes, so one interrupted by a dead worker runs again, but a task that kills every worker is given up after three deliveries; only errors marked temporary are retried (a database outage by its SQLSTATE, never a refused privilege or a refused row), at most five times with growing waits; messages are JSON only, and a task that could receive anything but identifiers stops the worker from starting.
- **Flower** (observability overlay) at `https://remitops.localhost/ops/flower/`: live queues and workers, for admin only and read-only. Traefik asks the API before every request (`/auth/verify`), and only reading requests reach Flower.
- **Grafana** (observability overlay) at `https://remitops.localhost/ops/grafana/`: the Caches dashboard, for admin only, checked by the API the same way. Whoever gets through is an anonymous Viewer: Grafana has no account and no password sign-in, and its data source and dashboards are files it cannot change. Prometheus, behind it, publishes no port.
- **A tamper-evident audit log** in Postgres: sign-ins, sign-outs, sessions ended by Keycloak, every 403, and every ingestion run or refused source, with who, when and why. Each database role records only its own events. Entries are only ever added: the application cannot change or delete them, and a trigger stops the table's owner too. Each entry holds the hash of the one before, calculated by the database, so a changed or removed entry breaks the chain. If the log cannot be written, sign-in is refused, while signing out still works. `GET /api/v1/audit/verify` (auditors and admins) and `python -m remitops.audit.verify` recalculate every hash and report the first broken entry, or the latest hash: keep a copy of it, because a log rewritten from its first entry, or cut short, would still form a chain. Normal logs hold only a hash of the user's ID.
- **One policy file**, [`policy/policy.yaml`](policy/policy.yaml): what each role and agent may do, what each tool requires, and how risky each action is. An unknown name, a missing part or a duplicate entry refuses the whole file, and some rules hold whatever it says: an administrator never operates, an agent never approves. Each deployed version is kept in Postgres with its rules; reusing a version for other rules stops the deployment. The API does not start with an invalid policy. One set of pure functions answers "may this person, through this agent, do this?" from it, and property tests attack those answers with random policies. Every API route asks them; agent tools do not yet.
- **Checks on every pull request**: secret scan of the full history, file hygiene, Ruff, mypy (strict), import contracts, unit tests, integration tests against a real Postgres and Redis, and smoke tests of the whole platform: the image is built, every service started, and a request's trace followed into Jaeger.

## Quick start

You need Docker (with Compose v2), [uv](https://docs.astral.sh/uv/) and Git Bash or another POSIX shell.

```bash
git clone https://github.com/VigneshwarKandhaiya1207/RemitOps.git
cd RemitOps
cp .env.example .env              # local defaults; .env is git-ignored
uv sync                           # Python 3.12 and every dependency, from uv.lock
uv run pre-commit install         # run the checks on every commit
```

Browsers resolve every `*.localhost` name to your own machine, but most other tools (Python, the tests) do not. Add the two host names to your hosts file once (`C:\Windows\System32\drivers\etc\hosts` on Windows, as administrator; `/etc/hosts` elsewhere). It affects only these two names:

```
127.0.0.1  remitops.localhost auth.remitops.localhost
```

Every Compose command needs the file **and** `--env-file .env` (Compose would otherwise look for `.env` next to the compose file, in `infra/`, and stop on the first missing variable). Two shell functions save the typing; add them to `~/.bashrc` if you like:

```bash
dc()  { docker compose -f infra/compose.yaml --env-file .env "$@"; }
dco() { docker compose -f infra/compose.yaml -f infra/compose.observability.yaml --env-file .env "$@"; }
```

Start the platform, then check it is ready:

```bash
dc up -d --build --wait           # certificates, stores, Keycloak, setup, the API, the edge
curl -s http://127.0.0.1:8001/readyz
# {"status":"ok","checks":{"neo4j":"ok","postgres":"ok","redis_cache":"ok","redis_core":"ok"}}
```

The app is served at <https://remitops.localhost> and Keycloak at <https://auth.remitops.localhost>, with a certificate from the local CA. The CA certificate is exported to `infra/tls/export/remitops-local-ca.crt` (its key never leaves its Docker volume). Until you trust it, browsers show a warning; to trust it for your Windows user only:

```bash
certutil -user -addstore Root infra/tls/export/remitops-local-ca.crt
# to remove it: certutil -user -delstore Root "RemitOps local development CA"
```

The CA can only vouch for `*.localhost` names. Deleting the `tls` volume (`down -v`) creates a new CA, which you would trust again. Health probes are not public: they answer only on the operator port, `127.0.0.1:8001`.

With traces: start with `dco` instead of `dc`, open Jaeger at <http://127.0.0.1:16686>, choose the service `remitops-api`, and find the trace of a `/readyz` request. Every API log line carries its `trace_id`, so you can also paste one from `dco logs api` into Jaeger's search box. Signed in as an admin, open the cache dashboard at <https://remitops.localhost/ops/grafana/d/caches>. Traefik and the Collector read their configuration files only when they start: after changing one, restart that service.

`dc` and `dco` are not interchangeable on a running stack: whichever ran last decides whether the API sends traces. Use one of them per session.

Stop with `dc down` (or `dco down`); add `-v` to delete the data volumes as well.

### Identity (Keycloak)

Keycloak runs at <https://auth.remitops.localhost> with the `remitops` realm imported from [`infra/keycloak/realm-remitops.json`](infra/keycloak/realm-remitops.json). Every demo user's password is `REMITOPS_KEYCLOAK_DEMO_PASSWORD` from your `.env`.

| User | Role | Team |
|---|---|---|
| `vera.viewer` | viewer | payments |
| `rhea.responder` | responder | payments |
| `sam.responder` | responder | storefront |
| `owen.owner` | service_owner | payments |
| `cora.approver` | change_approver | platform |
| `aria.auditor` | auditor | |
| `adam.admin` | admin | |

- Account console (sign in as a demo user): <https://auth.remitops.localhost/realms/remitops/account>
- Admin console: <https://auth.remitops.localhost/admin>, user `admin`, password `KEYCLOAK_ADMIN_PASSWORD`

To sign in to RemitOps itself, open <https://remitops.localhost/auth/login?next=/api/v1/me>; it returns to a page showing who is signed in. Without `next`, sign-in lands on `/`, which returns 404 until the web UI is built.

The realm is imported on first start only; Keycloak keeps an existing realm. After changing the realm file, recreate Keycloak's database: `dc rm -sf keycloak keycloak-db && docker volume rm remitops_keycloak-db && dc up -d --wait`. This deletes everything added in the admin console. The first start with a new database takes several minutes on a busy computer.

### Run the API outside Docker

```bash
uv run uvicorn --factory remitops.api.app:create_app --port 8000
```

It reads `.env` from the repository root, so point the URLs there at the Compose ports (`localhost:5433`, `6379`, `6380`, `7687`), which is what `.env.example` already does. It refuses to start without the session key and the `REMITOPS_OIDC__` settings. Logins complete only through <https://remitops.localhost>, which leads to the API container.

## Running the checks

```bash
uv run pre-commit run --all-files   # everything below, plus file hygiene and the secret scan
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run lint-imports
uv run pytest tests/unit
```

**Integration tests** need a Postgres and a Redis they are allowed to destroy: they create and drop roles and schemas, and empty the Redis database. Use separate containers (ports 5434 and 6381), never the Compose stores or Supabase; the tests refuse any host that is not on this machine.

```bash
docker run -d --name remitops-pg-it -e POSTGRES_PASSWORD=local-admin-pw -p 127.0.0.1:5434:5432 \
  pgvector/pgvector:pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061
docker run -d --name remitops-redis-it -p 127.0.0.1:6381:6379 \
  redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2
export REMITOPS_TEST_ADMIN_URL=postgresql+psycopg://postgres:local-admin-pw@localhost:5434/postgres
export REMITOPS_TEST_REDIS_URL=redis://127.0.0.1:6381/0
uv run pytest -m integration
docker rm -f remitops-pg-it remitops-redis-it   # when you are done
```

Without `REMITOPS_TEST_ADMIN_URL` the Postgres tests are skipped, and without `REMITOPS_TEST_REDIS_URL` the Redis tests; skipped, not failed. CI always runs both.

**The Data API boundary** on a hosted Supabase project: the same check the integration tests run, read-only, as the administrator. It prints what each API role could reach, and what it could not check, and exits 1 on any finding. Pass the URL for this one command, with the session pooler (port 5432), rather than exporting it:

```bash
read -rs ADMIN_URL   # postgresql+psycopg://postgres.<project>:<password>@<pooler-host>:5432/postgres
REMITOPS_BOOTSTRAP_ADMIN_URL="$ADMIN_URL" uv run python -m remitops.core.data_api_boundary
unset ADMIN_URL
```

Supabase keeps the Data API's exposed schemas outside Postgres, so check them in the project's settings: `remitops` must not be among them. After an upgrade that adds a database role, run `python -m remitops.core.db_bootstrap` again before `alembic upgrade head`.

**Platform smoke tests** check the running stack from the outside: liveness, readiness of every dependency, the trace path, the edge (redirects, TLS, strict SNI, security headers, body limit, internal paths not public), Keycloak (which flows each client may use, and what a demo user's tokens contain), signing in end to end (the session created, no token sent to the browser, replayed and foreign callbacks refused), refreshing (a removed role disappears, a disabled user is refused) and signing out, by the user and by Keycloak. The refresh and Keycloak sign-out tests create a temporary Keycloak user and delete it afterwards. HTTPS is always verified against the local CA, never switched off. Each trace test sends its own W3C `traceparent`, so it knows exactly which trace to look up in Jaeger. They are selected with `-m platform`, also when you name a test file.

```bash
dco up -d --build --wait
export $(grep -E '^(REMITOPS_KEYCLOAK_[A-Z_]+|KEYCLOAK_ADMIN_PASSWORD)=' .env | xargs)
REMITOPS_TLS_CA="$(git rev-parse --show-toplevel)/infra/tls/export/remitops-local-ca.crt" \
  REMITOPS_APP_URL=https://remitops.localhost REMITOPS_KEYCLOAK_URL=https://auth.remitops.localhost \
  REMITOPS_PLATFORM_URL=http://127.0.0.1:8001 REMITOPS_JAEGER_URL=http://127.0.0.1:16686 \
  REMITOPS_PLATFORM_REDIS_URL=redis://127.0.0.1:6379/0 \
  uv run pytest -m platform -v      # 65 passed
```

A test whose variable is not set is skipped: without `REMITOPS_JAEGER_URL` (after `dc up`, with no Jaeger) the two trace tests, without `REMITOPS_APP_URL` the edge and sign-in tests, without `REMITOPS_KEYCLOAK_URL` the Keycloak tests, without `KEYCLOAK_ADMIN_PASSWORD` the refresh tests, without `REMITOPS_PLATFORM_REDIS_URL` the two sign-in tests that look up the session (they only read). The `export` line takes only the Keycloak variables from `.env`, not the whole file.

If the HTTPS tests time out although the pages open in a browser, check that `python -c "import socket; print(socket.gethostbyname('auth.remitops.localhost'))"` prints `127.0.0.1`. If not, the hosts file entry from the quick start is missing; VPN and security software sometimes restore an older copy of that file.

**Retrieval evaluation** runs against the stack's corpus, as a reader role, and writes a new report (an existing one is never replaced). Rebuild the API image first so it holds the current code; `eval/` is mounted so the report lands in the repository:

```bash
dc build api
MSYS_NO_PATHCONV=1 dc run --rm --no-deps -v "$(pwd)/eval:/app/eval" api \
  python -m remitops.evaluation --output eval/reports/<date>-<name>.md
```

It embeds each question with the configured model (OpenAI by default), so it needs the embedding key in `.env`. `--role` asks as another role; `--retrieval` and `--abstention` take other sets. `--retrieval eval/datasets/retrieval-holdout.yaml` runs the held-out set, which confirms a change chosen on the main set rather than choosing one. A setting can be tried without changing `.env`, for that run only: `-e REMITOPS_RETRIEVAL__WEIGHT_TEXT_WITHOUT_NAMES=0.25` after `dc run`.

Run it in a shell with no `REMITOPS_*` variable exported: Compose takes exported variables before `.env`, so one left from another command (the sweep's below, or the integration tests') points the run at the wrong database or passwords, and it fails to sign in.

**Comparing chunk limits** (`python -m remitops.evaluation.sweep`) chunks the corpus six ways, so it runs against a throwaway Postgres of its own and refuses any database that is not on this machine and named `remitops_eval`. It runs on the host with `uv`, reading `.env` for everything but the database, in a shell of its own: exported variables take precedence over `.env`, for Compose too, so left in a shell they would point the stack's own commands at the throwaway database's passwords:

```bash
docker run -d --name remitops-pg-eval -e POSTGRES_PASSWORD=eval-admin-pw -e POSTGRES_DB=remitops_eval \
  -p 127.0.0.1:5435:5432 \
  pgvector/pgvector:pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061
export REMITOPS_BOOTSTRAP_ADMIN_URL=postgresql+psycopg://postgres:eval-admin-pw@127.0.0.1:5435/remitops_eval
export REMITOPS_BOOTSTRAP_MIGRATOR_PASSWORD=eval-migrator-password \
  REMITOPS_BOOTSTRAP_APP_PASSWORD=eval-app-password REMITOPS_BOOTSTRAP_INGEST_PASSWORD=eval-ingest-password
export REMITOPS_DB__MIGRATOR_URL=postgresql+psycopg://remitops_migrator:eval-migrator-password@127.0.0.1:5435/remitops_eval
export REMITOPS_DB__APP_URL=postgresql+psycopg://remitops_app:eval-app-password@127.0.0.1:5435/remitops_eval
export REMITOPS_DB__INGEST_URL=postgresql+psycopg://remitops_ingest:eval-ingest-password@127.0.0.1:5435/remitops_eval
uv run python -m remitops.core.db_bootstrap && uv run alembic upgrade head \
  && uv run python -m remitops.harness.policy_versions && uv run python -m remitops.knowledge.registry
uv run python -m remitops.evaluation.sweep --name <date>-chunking --baseline eval/reports/<baseline>.md
docker rm -f remitops-pg-eval && exit   # when the reports are written
```

Each source is downloaded once, so the sweep stays well within GitHub's 60 requests an hour for a client without a token. The stack's own setting runs first and must reproduce the baseline, or the sweep stops; it writes a report per setting and a comparison, never replacing one.

**Secret scan of the full history**, as CI runs it:

```bash
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd):/repo" \
  zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f \
  git /repo --redact --verbose     # ... no leaks found
```

## Windows notes

- **Running uvicorn directly on Windows**: add `--loop asyncio:SelectorEventLoop`. Uvicorn uses the Proactor event loop on Windows, which the async Postgres driver does not support. Not needed in Docker or WSL.
- **curl in Git Bash** uses Windows' own TLS library (Schannel), which trusts only the Windows certificate store and ignores `--cacert` for the local CA. Trust the CA as shown above, or check HTTPS with `openssl s_client` or Python.
- **Git Bash rewrites paths** such as `/repo` in Docker arguments into Windows paths; prefix the command with `MSYS_NO_PATHCONV=1`, as above.
- Line endings are normalised to LF by `.gitattributes` and a pre-commit hook, so a Windows checkout produces no spurious diffs.

## Security starts at the import layer

The core principle is **the model proposes, code decides**. The first place that principle is enforced is the code structure itself: the agent layer cannot import the code that executes actions, and the enforcement layer cannot import the code it polices. These are not conventions. They are [import-linter](https://import-linter.readthedocs.io/) contracts, checked on every pull request, and a pull request that breaks one cannot be merged.

![RemitOps import contracts](docs/architecture/import-contracts.svg)

| # | Contract | Forbids | Why |
|---|---|---|---|
| 1 | Core is the bottom layer | `core` importing any other RemitOps package | Settings and clients stay reusable, with no circular dependencies at the foundation. |
| 2 | Harness depends only on core and identity | `harness` importing `knowledge`, `agents`, `actions`, `audit`, `api`, `workers` | The enforcement layer never depends on what it polices, so a change to agent code cannot weaken a permission check. |
| 3 | Agents can never reach actions or the composition roots | `agents` importing `actions`, `api`, `workers` | Agents can only *propose*. The only route from a proposal to an executed action is the policy and approval path wired in the composition roots. |
| 4 | Only the composition roots import `api` and `workers` | Every other package importing `api` or `workers` | Wiring stays in two places, so no layer can quietly pull in the whole application. |

Contracts also catch indirect imports: if `agents` imported `knowledge` and `knowledge` imported `actions`, contract 3 would still fail.

### How it is enforced

1. The contracts live in [`pyproject.toml`](pyproject.toml) under `[tool.importlinter]`.
2. CI runs `uv run lint-imports` on every pull request and every push to `main`.
3. Branch protection on `main` requires CI to pass, so a broken contract blocks the merge.

### Verify it yourself

```bash
uv sync
uv run lint-imports            # Contracts: 4 kept, 0 broken.
```

Then add a forbidden import to `src/remitops/harness/__init__.py`:

```python
import remitops.agents  # noqa: F401
```

and run `uv run lint-imports` again. It reports `Contracts: 3 kept, 1 broken.` and names *harness depends only on core and identity* with the import chain. Remove the line to restore the build.

## Decisions

Architecture decisions are recorded as ADRs in [`docs/adr`](docs/adr):

- [ADR-0001](docs/adr/0001-deterministic-enforcement.md): the model proposes, code decides
- [ADR-0002](docs/adr/0002-ontology-guided-graphrag.md): ontology-guided GraphRAG
- [ADR-0003](docs/adr/0003-supabase-postgres-dedicated-schema.md): Supabase Postgres, in a dedicated schema
- [ADR-0004](docs/adr/0004-heading-aware-chunking.md): runbooks chunked at their headings, each chunk carrying its heading path
- [ADR-0005](docs/adr/0005-incremental-ingestion.md): incremental ingestion, redoing only what changed
- [ADR-0006](docs/adr/0006-retrieval-cache-ids-only.md): a retrieval cache of chunk IDs only, read again under row-level security
- [ADR-0007](docs/adr/0007-two-level-chunking.md): two-level chunking, matching small units and reading whole sections and code blocks, so a fragment never drives an action
- [ADR-0008](docs/adr/0008-embedding-providers.md): embeddings from a pluggable provider, and a chunk embedded whole or not at all
- [ADR-0009](docs/adr/0009-openai-embeddings-by-default.md): OpenAI embeds by default; the local model is optional, because its CPU warm-up needs more than 3 GB

New ones start from the [template](docs/adr/0000-template.md).

## Licence

[MIT](LICENSE)
