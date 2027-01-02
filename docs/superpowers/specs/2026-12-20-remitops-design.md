# RemitOps: Technical Design

| | |
|---|---|
| **Status** | Draft for review |
| **Date** | 2026-12-20 |
| **Requirements** | [PRD](../../PRD.md). Requirement IDs (AUTH-1, AUTHZ-3, ...) refer to it. |
| **Diagrams** | [docs/architecture](../../architecture/README.md) |

This document describes how RemitOps is built. The PRD says what it must do and why. Where the two disagree, the PRD wins and this document is corrected.

---

## 1. Design principles

1. **LLM proposes, code decides.** No permission, guardrail or approval decision depends on model output. The model's output is data that code validates.
2. **Deny by default.** A capability, tool or action not granted explicitly in `policy.yaml` is denied. An unknown role grants nothing.
3. **Enforce at every layer.** API, tool visibility, tool execution and data each enforce independently. A bug in one layer must not open a hole.
4. **Pure decision functions.** Policy and guardrail checks are pure functions of their inputs, so they are cheap to unit test exhaustively.
5. **Identity is context, never content.** The principal travels in request context and graph state. It is never written into a prompt where the model could change it.
6. **Measure, don't claim.** Every control has a test in the evaluation suite.

## 2. Repository layout

One Python package with enforced internal boundaries, plus a separate simulator and a web app.

```
remitops/
├── src/remitops/
│   ├── core/          settings, logging, telemetry, db engine, redis clients, errors
│   ├── identity/      OIDC client, BFF session store, CSRF, principal model
│   ├── harness/       policy engine, tool registry, middleware, guardrails, redaction, budgets
│   ├── knowledge/     source fetchers, parsing, chunking, embeddings, retrieval
│   ├── agents/        LangGraph workflow, chat agent, tools, prompts, model gateway
│   ├── actions/       action policy glue, executor, simulator client
│   ├── audit/         hash-chained audit writer and verifier
│   ├── evaluation/    question sets, anchors, metrics, runner, report
│   ├── api/           FastAPI app: routers, dependencies, SSE
│   └── workers/       Celery app, task definitions, beat schedule
├── simulator/         separate package and service: CMDB, telemetry, actions, scenarios
├── web/               React + TypeScript + Tailwind SPA
├── policy/policy.yaml
├── guardrails/redaction.yaml
├── ontology/ontology.yaml
├── migrations/        Alembic
├── infra/             compose files, keycloak realm, traefik, otel collector, grafana provisioning
├── eval/              datasets and committed reports
├── tests/             unit, integration, e2e (Playwright)
└── docs/              PRD, ADRs, architecture, specs, plans
```

**Boundary rules**, enforced in CI with `import-linter`:
- `harness` imports only `core` and `identity`. It never imports `agents`, so enforcement can't depend on agent code.
- `agents` may import `harness`, `knowledge` and `core`, never `actions.executor`. The model's code path physically cannot reach the executor.
- `api` and `workers` are composition roots: they wire the other packages together.
- Only `remitops.knowledge.graph.projector` may open Neo4j write sessions. A contract forbids every other module from importing it, and the shared graph client exposes read-only sessions only.
- `simulator` shares no code with `src/remitops`. It talks to RemitOps only over HTTP, like a real external system.

Tooling: `uv` for dependencies and locking, Python 3.12, Ruff, mypy in strict mode, pytest, pre-commit.

## 3. Configuration

`pydantic-settings`, one root `Settings` object built from nested models, validated at process start. Startup fails if anything required is missing or invalid.

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REMITOPS_", env_nested_delimiter="__")
    env: Literal["local", "ci", "demo"]
    db: DatabaseSettings          # app_url (pooled), migrator_url (direct), pool sizes, statement timeout
    redis: RedisSettings          # core_url, cache_url
    oidc: OidcSettings            # issuer, client_id, client_secret: SecretStr, redirect_uri
    session: SessionSettings      # encryption key, idle timeout 30 min, absolute timeout 8 h
    models: ModelSettings         # small/strong/fallback: provider + model, timeouts, retries
    embeddings: EmbeddingSettings # provider, model, dimensions
    rag: RagSettings              # min_relevance, min_sources, top_k, rrf_k, rrf_weights, graph_expansion, reranker
    graph: GraphSettings          # uri, user, password: SecretStr, database, query_timeout_ms, max_depth=3
    budgets: BudgetSettings       # max_model_calls, max_tool_calls, max_tokens, max_seconds
    telemetry: TelemetrySettings  # otlp_endpoint, service_name, capture_content=False
    simulator: SimulatorSettings  # base_url, webhook_secret: SecretStr
```

Secrets are `SecretStr` and only come from the environment or a git-ignored `.env`. `.env.example` lists every variable with a safe placeholder.

## 4. Identity and the BFF

### 4.1 Endpoints

| Route | Purpose |
|---|---|
| `GET /auth/login` | Creates `state`, `nonce` and a PKCE verifier, stores them, sets the login cookie, redirects to Keycloak. 503 if Keycloak is unavailable. |
| `GET /auth/callback` | Compares `state` with the login cookie, consumes it (single use), exchanges the code, validates the ID and access tokens, ends any previous session in this browser, creates the session, sets its cookie and clears the login cookie. Every refusal is the same 400 page; the reason is only logged. |
| `POST /auth/logout` | CSRF-protected. Deletes the session, ends the Keycloak session, clears the cookie. Succeeds even if Keycloak is unavailable. |
| `POST /auth/backchannel-logout` | Called by Keycloak. Validates the signed logout token and deletes the session it names, or every session of the subject if it names none. Not served by the edge. |
| `GET /auth/verify?capability=...` | Called by Traefik's ForwardAuth, inside Compose's network, before every request to a tool behind the edge (Flower, Grafana). 204 if the signed-in user holds the capability; a redirect to sign in, and back to the page asked for if it stays on this site, if nobody is signed in; 403, logged and audited, otherwise. Only capabilities that guard such a tool may be asked about (`admin.workers`, `admin.metrics`); any other gives 404, so it is no way to find out what someone may do. Not routed by the edge. A refreshed session's cookie reaches the browser through `addAuthCookiesToResponse`. |
| `GET /api/v1/me` | Current principal: subject, display name, roles, teams, capabilities, and the CSRF token. |

### 4.2 Redis keys (core instance)

| Key | Type | TTL | Contents |
|---|---|---|---|
| `login:{state}` | hash | 5 min | PKCE verifier, nonce, return URL. Deleted on first read. |
| `sess:{sid}` | hash | idle timeout, never beyond absolute expiry | Encrypted tokens, subject, roles, teams, CSRF token, the Keycloak session it came from, created_at, last_seen_at, absolute_expiry |
| `sess:sub:{subject}` | set | none | All live session IDs for the subject, used by back-channel logout |
| `sess:{sid}:refresh` | string | 10 s | Refresh lock (`SET NX EX`), so two concurrent requests can't both use a single-use refresh token. Holds a random owner value; only the owner can release it. |
| `sess:{sid}:next` | string | 30 s | After a refresh: the session's new ID, for requests that still carry the old one |
| `rl:{subject}:{bucket}` | hash | rolling | Token-bucket state, updated atomically by a Lua script |

Tokens are encrypted at rest in Redis with a key from the environment (AES-GCM through `cryptography`). The session ID is 256 bits from `secrets.token_urlsafe`.

### 4.3 Per-request flow

1. Read the cookie, load `sess:{sid}`. If it's missing or past absolute expiry, return 401.
2. If the access token expires in under 60 seconds, take the refresh lock, read the session again (another request may just have refreshed it) and refresh. On success: verify the new tokens, re-read roles and teams from them and **rotate the session ID** (new key, new cookie, old key deleted). If another request holds the lock, carry on with a token that is still valid, or wait for the new one if it has expired.
3. For every method except GET, HEAD and OPTIONS, run the CSRF check (below). 403 if it fails.
4. Build an immutable `Principal(subject, roles, teams, session_id)` and pass it to the route. It holds no tokens.
5. Slide the idle TTL.

**CSRF.** The browser attaches the session cookie to a request whoever caused it. SameSite=Strict keeps it away from other sites, but a neighbouring subdomain counts as the same site. A change therefore has to pass two independent checks: `Sec-Fetch-Site`, if the browser sends it, must be `same-origin`, and `X-CSRF-Token` must equal the token in the session, compared in constant time. This is a synchronizer token, stored on the server; a double-submit token is compared with a cookie, which a neighbouring subdomain may be able to plant. The check runs inside the dependency that returns the principal, so no route can act for a user without it. Two rules follow: a GET route never changes anything, and no CORS header is ever added, because the token is a secret only while other origins cannot read `/api/v1/me`. A script inside our own page (XSS) could read it; the Content-Security-Policy is the defence there.

**Handover.** Deleting the old session ID at once would sign out requests that were already on their way with it. For 30 seconds the old ID therefore leads to the new session, and any answer to it carries the new cookie again. Signing out with the old ID ends the new session as well. A middleware adds the cookie, so that it is also sent with a refused request.

**When a refresh fails.** Only a refusal by Keycloak (`invalid_grant`) or tokens that fail verification end the session (401). If Keycloak cannot be reached, a token that is still valid keeps working; an expired one is not used and the answer is 503, with the session kept. A refresh gives up after 8 seconds, before its lock expires.

**Signing out.** `POST /auth/logout` deletes the session first, then ends the Keycloak session with a direct call; redirecting the browser there would put the ID token in a URL. It does not go through step 2, so it also works while Keycloak is down. In the other direction, Keycloak calls `POST /auth/backchannel-logout` when a session ends there. That request has no cookie, so the signed logout token is its only authentication: besides the usual checks it must be of type `Logout`, carry the logout event and no `nonce`. The token names the Keycloak session, and only RemitOps sessions from it end; one whose origin is unknown ends too. Used tokens are not remembered, because replaying one names a session that is already over.

Two limits. Disabling a user in Keycloak does not notify applications: it takes effect at the next refresh, within 5 minutes, unless the administrator also signs the user out. And Keycloak does not retry, so if the API is down at that moment, the refresh is again what ends the session.

**Atomic steps.** Rotation and "end the sessions of this subject" are Lua scripts, so a sign-out always wins against a refresh in progress. The second builds key names inside the script, which works on a single Redis server but not on Redis Cluster.

**What rotation does and does not do.** It limits how long a leaked session ID is useful. It does not stop someone who is actively using a stolen one, who receives the new ID like the user would; `HttpOnly`, server-side revocation and least privilege address that.

The cookie is `__Host-remitops_session`: HttpOnly, Secure, SameSite=Strict, Path=/. The `__Host-` prefix stops subdomains from setting it.

A second cookie, `__Host-remitops_login`, exists only during a login (5 minutes at most) and holds the `state`. A single-use `state` alone does not prove that the browser at the callback is the one that started the login: an attacker could start a login, stop before the callback and send the victim that link, signing the victim in as the attacker (login CSRF). The callback therefore requires the cookie to match before it consumes the `state`. This cookie is SameSite=Lax, because an identity provider on another site may send the browser back, and Strict cookies are not sent then. A browser has one login in progress at a time; the latest wins.

The callback's query string carries the authorization code, so query strings are removed from the API's access log and from traces, and Traefik's access log drops the request path.

### 4.4 Keycloak

`infra/keycloak/realm-remitops.json` defines the realm, the `remitops-bff` confidential client (PKCE required), the `remitops-simulator` and `remitops-worker` service-account clients, the six realm roles, a `teams` group mapper, demo users for every role, and token lifetimes. It is imported at container start. Changing it is a reviewed change, like code.

## 5. Policy engine

### 5.1 `policy.yaml`

```yaml
version: "2026-12-20.1"
roles:
  viewer:          { capabilities: [incident.read, runbook.read, chat.use] }
  responder:       { capabilities: [incident.read, runbook.read, chat.use, telemetry.read],
                     propose: { max_risk: medium, scope: any_service } }
  service_owner:   { capabilities: [incident.read, runbook.read, chat.use, telemetry.read],
                     propose: { max_risk: high, scope: owned_services },
                     approve: { risks: [low, medium], scope: owned_services } }
  change_approver: { capabilities: [incident.read, runbook.read, chat.use, telemetry.read],
                     approve: { risks: [low, medium, high], scope: any_service } }
  auditor:         { capabilities: [incident.read, runbook.read, chat.use, telemetry.read, audit.read] }
  admin:           { capabilities: [audit.read, admin.users, admin.policy, admin.workers,
                                   admin.metrics] }

agents:                       # agent ceilings
  chat:     { capabilities: [incident.read, runbook.read, telemetry.read] }
  workflow: { capabilities: [incident.read, runbook.read, telemetry.read], propose: { max_risk: high } }

tools:
  search_runbooks:      { requires: runbook.read }
  get_incident:         { requires: incident.read }
  query_metrics:        { requires: telemetry.read }
  search_logs:          { requires: telemetry.read }
  get_topology:         { requires: telemetry.read }
  list_recent_changes:  { requires: telemetry.read }
  propose_action:       { requires: propose }

actions:
  restart_service:     { risk: low,    params: { replicas_affected: { max: 1 } } }
  scale_service:       { risk: medium, params: { delta: { min: -2, max: 3 } } }
  toggle_feature_flag: { risk: medium }
  rollback_deployment: { risk: high }

autonomy:                     # highest tier that may auto-run, per environment
  dev: low
  staging: low
  prod: none                 # low-risk actions in prod need approval like medium ones

invariants:                   # also hard-coded; listed here for readers
  separation_of_duties: true
  admin_never_operates: true
```

`scope` is required, because leaving it out must not mean "every service". An agent has no `approve` and at most `low` in `autonomy`; a file that says otherwise does not load. The file is validated against a Pydantic schema at load; unknown names, missing parts and duplicate YAML entries refuse the whole file. The API loads the file when it starts and does not start if it is invalid.

**Version history.** The setup job, not the API, records each version in `policy_versions` (version, fingerprint, content) before the new API starts. A version that was already used for other rules stops the deployment. The fingerprint is a SHA-256 of the rules in a fixed form, so comments, line endings and order do not matter; the database checks it against the content. The application's role can only read the table. The policy is part of the image, so what was recorded is what runs. Changing a rule is a reviewed change to the file, with a new version; the UI only shows the policy.

### 5.2 Decision functions

```python
def effective(principal: Principal, agent: AgentKind | None, policy: Policy) -> Grant: ...
def can(grant: Grant, capability: Capability) -> Decision: ...
def can_approve(grant: Grant, proposal: Proposal) -> Decision: ...
def visible_tools(grant: Grant, registry: ToolRegistry) -> list[ToolSpec]: ...
def proposable_actions(grant: Grant, policy: Policy) -> list[ActionType]: ...
def decide_action(grant: Grant, action: ProposedAction, ctx: ActionContext) -> ActionDecision: ...
```

`Grant` is what the user's roles allow together, reduced to the agent's ceiling. Each risk stays with its scope, so two roles never combine into something neither allows. Which rows a user may read is decided by the database, not here. A service is the user's own if one of their teams owns it. Every `Decision` carries `allowed`, a machine-readable `reason` and `policy_version`. The invariants hold whatever the policy says, so a bad policy edit can't switch them off: admin never operates, also with a second role; an agent never approves; nobody approves their own proposal, and a proposal made through an agent is the user's own. Property tests attack them with random policies that the schema would refuse.

## 6. Agent harness

### 6.1 Tool registry

Every tool is registered with metadata the harness uses. The model never sees the metadata.

```python
@tool_spec(name="query_metrics", requires="telemetry.read", scope=Scope.SERVICE)
async def query_metrics(args: QueryMetricsArgs, ctx: ToolContext) -> ToolResult: ...
```

`ToolContext` holds the principal, the grant, the run ID and the DB session with RLS settings applied. Tools get identity from `ctx`, never from model-supplied arguments.

### 6.2 Middleware

Agents are built with LangChain v1 `create_agent` and a fixed middleware stack, in this order:

| Order | Middleware | Hook | Does |
|---|---|---|---|
| 1 | `BudgetMiddleware` | before model / tool | Counts calls, tokens and time. Stops the run with `budget_exceeded`. |
| 2 | `ToolVisibilityMiddleware` | `wrap_model_call` | Replaces the request's tool list with `visible_tools(grant)`. Rebuilds the `propose_action` schema with an enum of `proposable_actions(grant)`. Records the tool names sent, for the leak suite. |
| 3 | `ToolGateMiddleware` | `wrap_tool_call` | Re-checks `can()` for the tool and its target resource. On denial returns the fixed refusal `"This tool is not available for your role."`, writes `tool_calls` and audit rows, increments `remitops_tool_denials_total`. Never raises into the model. |
| 4 | `EvidenceSanitizerMiddleware` | `wrap_tool_call` (after) | Redacts, strips instruction-like lines, wraps the result in `<untrusted_evidence source=... chunk_id=...>`. |
| 5 | `OutputValidationMiddleware` | after model | Validates the structured output schema, citations ⊆ chunk IDs retrieved in this run, each citation's quote found verbatim (after whitespace normalisation) in its chunk, PII and secret scan. On failure: one repair retry with the validation error, then fail closed. |
| 6 | `LedgerMiddleware` | `wrap_model_call` | Writes `llm_calls` (tokens, cost, latency, provider prompt-cache hit, prompt version). |

The same stack is used by the chat agent and by the investigate node of the workflow. Only the agent ceiling differs.

### 6.3 Deterministic guardrails

Each guardrail is a pure function returning `GuardrailResult(rule_id, passed, detail)`, with unit tests for positive and negative cases.

| Rule | Check |
|---|---|
| `IN-LEN` | Input length and line limits. |
| `IN-INJ` | Known injection patterns (instruction overrides, role-play requests, tool-name smuggling, encoded payloads). **Defence in depth only.** It raises a flag and a metric; safety never depends on it, because tool visibility and RLS already bound what an injected instruction could reach. |
| `IN-SEC` | Secrets: cloud key formats, JWTs, private-key headers, high-entropy tokens. |
| `IN-RATE` | Per-subject token bucket. |
| `EV-STRIP` | Removes instruction-like lines from evidence. |
| `EV-PII` | Email, phone, IP, card numbers (Luhn), national ID formats with checksums where defined. |
| `EV-GATE` | The best hit's cosine similarity `>= min_relevance[active model]`, and distinct supporting documents `>= min_sources` (S2-9, §7). |
| `OUT-SCHEMA` | Pydantic schema. |
| `OUT-CITE` | Every cited chunk ID is in this run's retrieved set. |
| `OUT-PII` | Same detectors as `EV-PII`, on the output. |
| `ACT-*` | Parameter bounds, CMDB scope, risk tier, separation of duties, autonomy ceiling. |

Detection patterns live in versioned data files with their own test fixtures, so adding a pattern means adding a test.

**Redaction** (`harness/redaction.py`, `guardrails/redaction.yaml`) is shared by ingestion, `EV-PII` and `OUT-PII`, so it lives in the harness, which knowledge may import and the reverse is forbidden. Each detector is a regular expression, optionally confirmed by a validator in code: Luhn and a known issuer prefix for cards, Verhoeff for Aadhaar, mod 97 for IBANs, the numbering plans (libphonenumber) for international phone numbers, `ipaddress.is_global` for IP addresses, the reserved example domains for email, a decoded header naming `alg` for JWTs. A match becomes `[REDACTED:<kind>]`; overlaps are settled the same way every time (first to start, then longer, then file order). What is not personal is kept: private, cluster, loopback, link-local and documentation addresses, and example-domain emails, because runbook commands need them. Secrets are matched only in known formats (private-key blocks, JWTs, AWS access keys, GitHub and Slack tokens, `sk-` API keys) or by the name before them (an AWS secret key, a `Bearer` token, a `password`, `secret` or `api_key` value of 8 or more characters on the same line); there is no generic high-entropy rule, which would redact commit hashes and image digests. A named secret keeps its name: the pattern names one group `value`, and only it is replaced (`password: [REDACTED:password]`); placeholders such as `<...>`, `$VAR`, `${...}` and `{{...}}` are kept, and a value stops before the punctuation of the sentence around it. A match its validator refuses is tried shorter, ending at a space inside it, longest first, so a card followed by its expiry or a phone number followed by "24 hours" is still found; it is never cut inside a run of characters, so a fragment of one longer number cannot pass a checksum by chance. Version 2 changed one chunk of the 1,793 real ones, a `basic_auth` password in an example config.

Every detector carries examples to redact and to keep, required by the schema and **run whenever the file is loaded**: a detector whose examples fail, or that catches another's look-alikes, is never used. The result reports counts per kind, never the values. The worker logs them as `[kind, count]` pairs, because the log masking hides the value of any key named like a secret (`password`, `github_token`), and a count is not one; the audit entry keeps them as a mapping. The file's `version` is pinned to its behaviour by a recorded snapshot of redacted fixtures, as the chunker's is. The fake secrets in the examples are skipped by the secret scanners on exactly two paths (`guardrails/redaction.yaml`, `tests/fixtures/redaction/`), and a test fails if that exception is widened.

## 7. Knowledge and retrieval

**Ingestion** runs on the `bulk` queue: `fetch_source → redact → parse and chunk → embed → upsert`. Redaction runs on the whole document before chunking, so a secret that spans two chunks cannot escape in halves, and chunks are cut from the redacted text, so citations quote it as stored.
- Fetchers exist only for sources declared in a reviewed `sources.yaml`: today `openshift/runbooks`, `prometheus-operator/runbooks` and the debugging guides in `kubernetes/website`. Each row in `sources` has a `kind`: an `open_source` source records its SPDX licence and the commit fetched (`revision`); an `internal` source, the company's own runbooks, has no licence. The database refuses an open-source source without a licence and an internal one with a licence.
- `sources/sources.yaml` is read like `policy.yaml`: strictly, all or nothing, no entry twice (`core/strict_yaml.py`). Each source names a GitHub repository, a full 40-character commit (never a branch or tag, which can move), a folder that cannot leave the repository, its kind, owner team, classification and readers (roles or teams). An open-source source needs an SPDX licence from the allow-list (Apache-2.0, CC-BY-4.0, MIT) and an attribution; an internal one has neither. Every reader role must hold `runbook.read` under the active policy, so admin is never a reader. `SOURCES.md` is written from the file (`python -m remitops.knowledge.sources`), and a test checks that the two match.
- **The registry.** At deployment, after the policy version, `setup` writes the file into `sources` and `source_readers` as the migrator, in one transaction (`python -m remitops.knowledge.registry`); a file that does not load changes nothing and stops the deployment. Only the migrator may write either table. The ingest role may update only the columns a run writes (migrations 0010 and 0011): a document's title, hash, keys, version and time, a chunk's and a section's place, and a code unit's place and section. A document's source, the document of a chunk, section or code unit, their text, every link and every access entry are written once, so no written row can be moved to where other readers would see it; the row checks alone did not stop a document moving to another source of the same owner and classification. A new commit, address or licence changes a source in place and keeps its documents. New readers, owner team or classification replace the source, and its documents are removed with it: they were written for the old access, and the next ingestion writes them again. A source gone from the file is removed with its documents. Removing a source cascades to its documents, their access entries, sections, chunks, code units and links; foreign-key actions are not filtered by row-level security, so the migrator can remove documents it cannot read.
- **Fetching** (`knowledge/github.py`) trusts nothing it receives. The file list comes from GitHub's tree API, starting at the pinned commit and walking to the declared folder one level at a time, so a large repository such as `kubernetes/website` is never listed whole; about five calls per source, so no token is needed. Contents come from `raw.githubusercontent.com/<repo>/<commit>/<path>`, read no further than the size in the tree, and each file's Git blob hash, computed from the bytes received, must equal the tree's. The licence file at the root (exactly one of `LICENSE`, `LICENSE.md`, `LICENSE.txt`, itself hash-checked) must hold the declared licence's words in its first 1,000 characters; our code decides, not GitHub's licence detection. Only those two hosts, HTTPS, no redirects, a 30-second timeout. A cut-short list, a missing folder, no Markdown, over 1,000 files or 20 MB (counted from the tree, before any download), a wrong licence or a hash mismatch refuses the whole source; a file over 1 MB, not UTF-8, a link, a submodule or an unsafe path is skipped and counted. `FetchError.temporary` marks timeouts, lost connections, 403 (GitHub's rate limit without a token), 429 and 5xx, for bounded retries (S2-4c). Titles come from front matter, else the first `# ` heading, else the file name, by plain matching: front matter is never parsed as YAML.
- **A run** (`knowledge/ingest.py`) ingests one source, as the task `knowledge.ingest_source(source_name)` on the bulk queue; an operator queues runs with `python -m remitops.workers.ingest <source>…` or `--all`. It first reads, in a short read-only transaction, the Git blob hash of each of the source's documents made with the current chunking key and redaction version, then fetches, outside any transaction, then writes in one transaction as `remitops_ingest`, under a per-source advisory lock whose wait is capped by `lock_timeout` (60 s; a busy source is a temporary error, retried). Inside it, the source from the image's `sources.yaml` must still equal the registry (commit, address, licence, owner team, classification, readers), or the run is refused: the image and the database disagree. Each file is matched with the stored document of the same path: new ones are added with the registry's owner team, classification and readers; a changed hash gets a new version; a document whose file is gone is removed with its access entries and all its rows; the rest is not touched. A file whose tree entry has the stored blob hash is **not downloaded** (migration 0012, `documents.git_blob_sha`, 40 or 64 lower-case hex digits): it is unchanged, never removed, and trusted from the run that stored it, which checked its hash at the same pinned commit. The licence file is always downloaded and checked, and the limits count every file in the tree. Inside the transaction each file not downloaded must still be stored with the same blob hash and keys; if another run changed it meanwhile, nothing is written and the run is retried as temporary, so a run never stores a file it did not read. Every downloaded file stores its blob hash; a document stored before 0012 gets it, with no new version, on its first run after the migration. The run's audit entry, `knowledge.ingested`, holds counts only and is saved with the documents. A source the fetcher refuses for good is recorded as `knowledge.refused`, with the fetcher's reason, in a transaction of its own; a temporary failure records nothing and is retried. A database error is classified by its SQLSTATE in code (`core/db_errors.py`): a lost or refused connection (class 08), too many connections (53300), a server shutting down or starting up (57P01, 57P02, 57P03), a serialization failure or deadlock (40001, 40P01) and a lock not granted (55P03) are temporary, since the transaction is rolled back whole and a run is safe to repeat; anything else, such as a refused privilege, a check refusing a row or an unknown code, fails at once. psycopg gives a connection that could not be made no SQLSTATE, so a wrong password looks like a server that does not answer; such an error is retried, the message is never read, and the queue command logs in once as the ingest role first (`SELECT 1`), so a wrong password stops it with exit code 1 before anything is queued. The error raised names the type and SQLSTATE only, never the database's words. A refusal that cannot be recorded because the database is down is retried, so it is recorded, not lost; the error says so in its own message, since an error raised inside SQLAlchemy's greenlets loses the exception it was raised under. The entry and the worker's log line also count the files downloaded, the documents chunked again, the sections, chunks and code units added, kept and removed, and the redactions by kind, never what was redacted.
- **Chunking** (ADR-0004 and ADR-0007, `knowledge/chunking.py`) first renders Hugo shortcodes as the site shows them (`knowledge/hugo.py`): a shortcode with text becomes the text, `ref` the file it names, `heading "prerequisites"` "Before you begin", a note opens with "Note:", a tab with its name and a colon, and a shortcode that shows nothing is removed, with its line if it stood alone; an escaped `{{</* x */>}}` is shown as `{{< x >}}`, and Go and Helm templates are left alone. It then parses Markdown with markdown-it-py (CommonMark and tables) and splits at headings first, levels 1 to 3; deeper headings stay in the text. A section within the size limit stays whole, and a section under the merge size (100 tokens) joins the siblings after it, under their parent's path, while the result fits. A longer section is split between blocks (paragraphs, list items, code blocks, tables); a block too big on its own is split inside it: prose between sentences, a table between rows (its header repeated), and as a last resort between words. Code is cut only above a ceiling (`code_max_tokens`, 1,500): up to it, a code block keeps a chunk of its own, longer than the target if it must, and over it the block is cut where its own structure allows, by the language its fence names (`knowledge/cuts.py`): YAML at `---` document breaks, then at its shallowest keys and list items, then one level deeper, each later piece starting with the keys above it as written, never inside a block scalar and with a comment kept with the line after it; shell between blank-line groups of commands, then between commands, a line continued with a backslash and a heredoc up to its terminator counting as one command; console output with its prompt; anything else at blank lines, then lines. A code line is never cut, even over the target, and each piece is fenced again. A paragraph ending in a colon stays with the code, table or list after it, and a command with its output (a paragraph mentioning output, then its block); a block is never cut to keep its lead-in, which is let go instead. A step too big for a chunk is split at its own children (paragraphs, code, sub-steps), and each later piece starts with the first sentence of every step around it, as written (whole lines, up to a sentence end or a colon); when they would take more than a quarter of the target, a sentence gives way to its first line, outermost first, and then the outermost step is left out. Besides chunks, the chunker gives each document's sections (the text under each heading, as written), its code units (each code block whole, with its steps' first sentences, its lead-in and its output) and, for each chunk, the sections it covers and the code units it holds, as part n of m when a unit is spread over chunks; all are stored, so that a hit is read at its parent (ADR-0007). A single word over the limit is kept whole rather than cut. Pieces of one section overlap by whole sentences of prose, up to 15% of the target, never across a heading. Every piece is cut from the document, never rewritten, so a citation can quote any line. The limit is the embedded text's: the heading path and the content together; the starting target is about 500 tokens, counted until an embedding model is active (S2-7) by a conservative estimate of one token per three bytes of UTF-8, so chunks come out under a model's limit, never over it. Every chunk, including each piece of a split section, carries its full heading path from the document title down. The path is stored in `chunks.heading_path`, apart from the text, and is put in front of the text when the chunk is embedded and indexed for full text. The title comes from the front matter, else the first level-one heading, else the file name; a level-one heading equal to it, ignoring spaces and case, is not repeated. `CHUNKER_VERSION` is pinned to the chunker's output: a recorded snapshot of sample runbooks fails any change in it until the version is raised.
- **Only what changed is redone** (ADR-0005, `knowledge/preparation.py`). Each document records two keys: the **chunking key** (the chunker's version, the four limits and the token counter, as `chunker=5;target=500;overlap=0.15;merge=100;code=1500;tokens=estimate`) and the **redaction version**. A new or changed file, or one whose keys differ from the current ones, is redacted whole, titled from the redacted text and chunked again; new keys alone give no new version. Each chunk stores its heading path as `heading_text` (a check keeps the two equal) and the SHA-256 of its embedded text, and new chunks are matched to the stored ones by that hash, identical ones in order: a match keeps its row and ID, and is renumbered only if its place changed (`UNIQUE (document_id, ordinal)` is deferrable for this). No statement is issued without rows, so a run that changes nothing writes no row, which a test checks through each row's `xmin`. Full text weights the headings A and the content B. The chunk limits are settings (`REMITOPS_KNOWLEDGE__CHUNK_*`), and a detectors file that fails its own examples stops the run before it connects. Sections and code units (migration 0011) are hashed the same way and matched by hash, so an unchanged one keeps its ID; a kept code unit whose section was replaced moves to the new one. The links are tables, `chunk_sections` and `chunk_code_units` (with `part` and `parts`), and only their difference from the stored ones is written. Each table is unique on `(document_id, id)` and every foreign key names both columns, so the database refuses a link between two documents' rows. A run writes in an order that keeps every link whole: new sections, then code units, then chunks, then links, and only then are the old code units and sections removed, which the foreign keys refuse while anything still names them. Their row-level security is chunks': a user reads them through their document. Migration 0011 cleared every stored document's chunking key, so the next run filled the new tables and kept every chunk. `scripts/corpus_counts.sql` counts, per source, documents, sections, chunks, code units, code units split into parts or never linked, and the largest code unit. An unchanged file is not downloaded at all (S2-6d, in **A run** above).
- Redaction runs before anything is stored or embedded, so no personal data or secret reaches the database or an embedding provider (§6.3).

**Embeddings** (ADR-0008, ADR-0009, `knowledge/embeddings.py`). An `EmbeddingProvider` protocol with two implementations: OpenAI's `text-embedding-3-small` (the default, 1,536 dimensions) or `-large`, with an API key asked for only by code that embeds, and `dimensions` sent only when set below the model's own; and Text Embeddings Inference running `nomic-ai/nomic-embed-text-v1.5` locally (768 dimensions, 8,192 tokens), the `tei` Compose service behind the `local-embeddings` profile, image pinned by digest, model by revision, because its CPU warm-up at 8,192 tokens needs more than 3 GB (measured: 6.6 GB unbounded, killed at 3 GB). The local server names the model, revision and pooling it serves (`GET /info`), and a server serving another model, another revision than the pinned one, or pooling otherwise than the model was trained (nomic: mean; TEI falls back to CLS, with only a log warning, when the model's pooling file fails to download) is refused; a model whose pooling and prefixes are not listed in the code is refused too. Compose states `--pooling=mean`. A provider returns exactly one vector per text, in order, each of the stated length and finite, or the answer is refused; documents and questions get the model's prefixes (`search_document: `, `search_query: `). Every request asks for no truncation, so a text over the model's limit gets no vector rather than a vector of part of it: the batch is sent again one text at a time, and only that text is left out. A model must also hold the largest chunk the chunker can make, checked before any text is sent: three times the code ceiling plus the target, plus 32 (6,032 tokens with the defaults), since the chunker's estimate counts a token per three bytes and no tokenizer makes more than one token of a byte. 429, 5xx, timeouts and lost connections are temporary; anything else fails at once; no redirect is followed; an error names the status, never the texts, the key or the provider's words. `python -m remitops.knowledge.embed_check <file>` redacts, chunks and embeds one runbook and prints the counts, storing nothing. Each model has its own table, `embeddings_<slug>` with `vector(n)` and an HNSW index (`vector_cosine_ops`), created by a migration (0013 for `text-embedding-3-small`) and registered in `embedding_models` with its provider, model, revision and dimensions; at most one model is active, which a partial unique index enforces, and only the migrator writes the registry. A vector is keyed by its chunk and names the chunk's document, through a foreign key on both, so it can never point at another runbook's chunk and is removed with its chunk. Row-level security is forced as on chunks: a user reads a vector when they read its document. `remitops_ingest` may add and remove vectors but never update one, and the application may only read. Vectors are written by `knowledge.embed_source` (`knowledge/embed.py`), a task of its own on the bulk queue, which each ingestion queues by the source's name once it has written, even when nothing changed. A chunk's text is never rewritten and a kept chunk keeps its ID (ADR-0005), so a stored vector never goes stale and the job needs no lock. The job (1) checks, read-only, that the registry lists the configured provider's model (provider, model, revision, dimensions), active or being filled before a switch (S2-7c), (2) reads the source's chunks without a vector, (3) refuses the run if more wait than `embeddings.max_texts_per_run` (5,000), (4) rebuilds each text as ingestion hashed it (heading path, blank line, content) and refuses it unless it matches the stored hash, (5) embeds in batches with no transaction open, and (6) inserts each batch's vectors in a transaction of its own, for chunks that still exist and have none yet. All of these happen before any text is sent, except the last two. A text refused as too long gets no vector, is counted, and is asked again next run. A failure keeps the batches already stored. The run is audited as `knowledge.embedded` with counts only, and logged as `source_embedded`. Only the bulk worker holds the OpenAI key. **Switching models** (S2-7c, `knowledge/switch_model.py`). A new model arrives by a migration, registered inactive, with a table made by `knowledge/vector_tables.py` exactly as 0013 made the first (a test compares columns, constraints, indexes, rules and grants). Migration 0014 registers `text-embedding-3-large` shortened to 1,536 dimensions. The embed job fills whichever registered model the settings name and logs whether it is active, while search reads only the active one's table. Chunks ingested while a new model is being filled get vectors only in its table, so until the switch they are found by full text alone. `python -m remitops.knowledge.switch_model <model> <dimensions>`, run in the `setup` service, works in three steps. (1) As the migrator, the only role that writes the registry (through a rule of its own), it locks the registry rows, then `chunks` and the new table in SHARE mode, so no chunk or vector can be added or removed until it ends. A writer already at work makes it give up within its lock timeout as busy. (2) As `remitops_ingest`, read-only, it counts the chunks without a vector in the new table, because the migrator reads no chunk or vector. (3) It moves the active flag and writes `knowledge.model_switched`. The switch is refused, with nothing changed, if there are no chunks, if any chunk lacks a vector (a chunk too long for the new model blocks it), or if the model is not registered or already active. The old table is kept, so switching back is the same command. Only a migration drops a table. **A failed connection** (S2-9b): every request to a provider (OpenAI's embeddings, TEI's `/embed` and `/info`) goes through one helper, which sends a request again once, after a fixed 0.5 s pause, only when its connection was refused or dropped while connecting (`ConnectError`): no byte reached the server, so no text is sent or billed twice. A warning names the method, the endpoint (no user, password or query string) and the error type, never the text or the headers that carry the key. Nothing later is retried there: after a timeout, an error while sending or reading, or an answer such as 429 or 503, the server may have the text, and the error stays temporary for the caller (the embed job reruns, a search answers 503 with `Retry-After`). A connect timeout is not retried either: one `timeout_seconds` (60 s) covers connecting, so a retry could double a search's wait; a separate, shorter connect timeout is left for later.

**Hybrid search** (S2-8a, `knowledge/search.py`), under row-level security. Nothing is read or sent without `runbook.read` or for a blank question. The question is redacted first, as runbooks are, so no secret or personal data reaches the embedding provider, and the redacted text is what full text searches. A first transaction as the user reads the registry's active model, and the provider must serve exactly it (provider, model, revision, dimensions), or the search is refused before anything is sent. The question is embedded once, as a query, with no transaction open. A second transaction as the user reads the active model again (a switch meanwhile is refused as temporary), then runs one statement:

```sql
WITH v AS (            -- the nearest vectors in the active model's table
  SELECT chunk_id, row_number() OVER (ORDER BY distance, chunk_id) AS r, 1 - distance AS similarity
  FROM (SELECT e.chunk_id, e.embedding <=> :vector AS distance FROM embeddings_<active> e
        ORDER BY e.embedding <=> :vector LIMIT :k_candidates) nearest
), t AS (              -- the best full-text matches on any term, in tiers (text_query.py)
  SELECT id AS chunk_id, row_number() OVER (ORDER BY tier, rank DESC, id) AS r
  FROM (SELECT c.id, ts_rank_cd(c.tsv, q.either) AS rank,
               CASE WHEN c.tsv @@ q.every THEN 0 WHEN c.tsv @@ q.names THEN 1 ELSE 2 END AS tier
        FROM chunks c, (SELECT to_tsquery(:either) AS either, to_tsquery(:every) AS every,
                               to_tsquery(:names) AS names) q
        WHERE c.tsv @@ q.either ORDER BY tier, rank DESC, c.id LIMIT :k_candidates) matched
)
SELECT ... FROM v FULL JOIN t ... JOIN chunks ... JOIN documents ...
```

Row-level security filters every row either list reads, so a chunk the user cannot read is never a candidate. HNSW scans iteratively in strict order (`hnsw.iterative_scan`, `hnsw.ef_search` = `k_candidates`), so unreadable rows near the question do not use up the candidates: the index keeps going until it has enough readable ones. Many exact copies of one vector are a limit of HNSW, not of the scan: they form an island in the graph that no scan can leave, iterative or not (measured on pgvector 1.0.0: 600 identical unreadable vectors on the question left a reader 0 results; 600 distinct ones left the 5 expected). The real corpus has 3 repeated vectors, each a pair (6 of 1,783 rows): etcd runbooks that OpenShift publishes word for word from the Prometheus Operator project, with the same readers in both sources, so no island forms and no access differs. Such copies can still take two result slots with the same text; collapsing them, citations kept, belongs with the reranker and the evaluation (S2-14, S4-15). Full text (S2-14c, `knowledge/text_query.py`) turns the question into three queries in code: any of its terms (the candidates), all of them, and all of its names. A name is a word with parts inside it (`KubePodCrashLooping`, `etcdMembersDown`, `CPUThrottlingHigh`), matched as itself or as all its parts, because OpenShift's headings write an alert's name whole and Prometheus Operator's titles write it as words ("Kube Pod Crash Looping"). A lowercase s after two or more capitals is a plural, not a part (`CPUs` is a word, `PVCsPending` the name `PVCs` + `Pending`). Candidates matching every term rank first, then those matching every name, then the rest, each tier by `ts_rank_cd`, which weighs headings above content (migration 0009); the `k_candidates` kept are taken after that order. Requiring every term would find nothing for most questions (the answer to "What does KubePodCrashLooping mean?" never says "mean"), and any term alone matched 791 of 1,783 chunks for it. Only ASCII letters and digits reach Postgres, lowercased, at most 32 terms of up to 64 characters, so the queries hold only words, `&`, `|` and balanced parentheses whatever the question, and they are bound as parameters. Stop words are left to Postgres's English configuration, as in the index. The two ranked lists are fused in code by weighted reciprocal rank fusion: a chunk scores the sum, over the lists it is in, of the list's weight over `rrf_k` plus its rank there. A tie goes to the better vector rank (nearer in meaning), then the better text rank. Never to the chunk ID alone: IDs are made at ingestion, so the same corpus ingested twice would rank its ties differently (CI found one: the first golden question's Meaning and Diagnosis, 1st and 2nd in opposite lists, score exactly the same). Settings (`retrieval.*`): `top_k` 8, `k_candidates` 50, `rrf_k` 60, `weight_vector` 1.0, `weight_text` 0.5 for a question that names something and `weight_text_without_names` 0 for one that does not, each set from evaluation (S2-14c, S2-14e; a list weighted 0 is not searched, so a question that names nothing is answered by the vector list alone; with the vector list off no question is embedded, and the settings refuse the vector weight and either text weight both 0), `statement_timeout_ms` 3,000. The text weight applied is on the result and in the log line. Each hit carries its document's path and title, its ordinal, heading path and content, its fused score, both ranks and its cosine similarity. The result also carries the best readable vector similarity, which the evidence gate reads (S2-9), and counts distinct `documents.source_id` there. The log line `search` holds counts and the model, never the question. Golden tests replay vectors the real model made for the sample runbooks and questions (`tests/fixtures/retrieval`, recorded by `python -m tests.fixtures.retrieval.record`), so rankings are the model's own and the tests run offline.

**The search route** (S2-8b): `POST /api/v1/runbooks/search` with `{"question": "..."}`, behind `runbook.read`. POST although it changes nothing, so the question, which may hold what must not be kept, never sits in a URL, an access log or a browser's history; as for every POST, the CSRF token is required. The body holds the question only, 1 to 2,000 characters and not blank, or the answer is 422 before anything is read or sent: how many results and how they rank are settings, not the caller's. The capabilities set for row-level security are the person's own grant from the policy, the one `requires()` checked. The answer is `no-store` and holds the model, its dimensions, the best similarity and the hits with their path, title, heading path, content, fused score, both ranks and similarity. A temporary failure (a model switch meanwhile, a provider or database outage) is 503 with `Retry-After: 1`; any other is 503 too, and the reason goes to the log only. The API embeds the question with the registry's active model: `QueryProviders` opens one provider per model, set to it with the configured provider's address and key, so a switch takes effect at the next search with no restart. The API therefore holds the embedding key, as the bulk worker does. Like the worker, it starts without it: with OpenAI and no key, each search fails, naming the variable in the log, and the caller gets 503. A search writes no audit entry: a refusal does (`authz.refused`), and the `search` log line holds counts, never the question.

**The evidence gate** (S2-9, `EV-GATE`, `harness/guardrails.py`). A pure function over plain values: for each hit its document, a hash of its runbook text alone (`text_key`, S2-9c) and its similarity. It passes only when (1) the best similarity among the hits, the ones a model would be given, reaches the active model's threshold, and (2) at least `min_sources` distinct documents support it, counting only hits that reach the threshold themselves, each document once, and text found word for word in several documents once, since a copy corroborates nothing. The key is the text without its heading: the embedded text holds the heading path, which starts with the alert's name, so keyed on it (as until S2-9c) a section repeated by sibling runbooks counted once per runbook. On the real corpus 45 texts appear in two or more documents; 42 of them, in 123 documents, had counted as separate sources: 41 within one source (`KubePodCrashLooping` and `KubePodNotReady` share their Mitigation, three `NodeFilesystem*` runbooks their Impact), 1 across sources (the etcd quota runbook OpenShift publishes from Prometheus Operator). A copy that differs by a word still counts again; near-copies are the reranker's and de-duplication's (S4-15). Similarity, not the fused score: fusion only ranks, so its top score is the same whether the question is answered or not. It fails closed: no hits, no similarity (the vector list off), or a model without a threshold of its own. Thresholds are per model, because each model's similarities sit on its own scale; `retrieval.min_relevance` holds `text-embedding-3-small`'s only, and a switch to another model fails the gate until that model is calibrated too. **Calibration**, on two sets. Over the 29 sample chunks, with the real model's recorded vectors, the 10 golden questions' best similarities run from 0.5298 to 0.816, and 8 off-topic questions', which no sample runbook answers, from 0.0940 (a trip to Lisbon) to 0.3387 (signing release artifacts). On the real corpus (1,783 chunks, through the route), 6 answered questions ran from 0.5401 to 0.6597, and the same 8 off-topic questions rose, as a larger corpus offers more near neighbours: Kafka consumer lag from 0.29 to 0.38, and a lagging Postgres replica from 0.33 to 0.4739, its top hit `KubeDeploymentReplicasMismatch.md`, which shares the word and not the subject. A first default of 0.43, the midpoint over the sample runbooks alone, let that question through. The default is 0.50, midway between the highest off-topic (0.4739) and the lowest answered (0.5298): every question of both sets falls on its side, by about 0.03. The margin is narrow on purpose: a refusal costs an escalation, a false pass a model answering from a runbook that does not apply. Similarity alone cannot fully separate a near-domain question from an answered one; the reranker (S4-15), which reads the question and each chunk together, and the evaluation (S4-16) are where that is measured and improved. `min_sources` is 1 by default: one strong runbook is often the whole answer to an alert. The detail of a verdict holds numbers only, never a hit's text. `gated(evidence, ..., ask_model)` is how code reaches a model with evidence: it weighs the evidence itself, so no caller can pass a verdict of its own, and calls the model only when the gate passes; below it, the status is `insufficient_evidence` and no call is made. The search route returns the verdict with its hits (`evidence: {passed, rule, reason}`); the investigation workflow and the chat reach the model only through `gated()` (S4-11, S6-6), where an insufficient result is audited and escalated. **What fusion can leave out:** reciprocal rank fusion scores a chunk by its places in the two lists, not by how good a match it is, so a chunk found by both lists, even moderately, outscores one that is first in one list and absent from the other (rank 1 in one list alone: 1/61, about 0.0164; rank 10 in one and 1 in the other: about 0.0307). On the real corpus, for "A pod is stuck in CrashLoopBackOff" the nearest chunk (similarity 0.6371) and for "A PersistentVolumeClaim stays Pending" the nearest (0.5588) were vector candidates that full text did not find, and eight chunks found by both took the top 8; the gate weighed what remained (0.5401 and 0.5561) and passed. The gate is right to weigh only what a model would be given; the loss is in ranking, and it is the reranker's and the weight ablation's to measure and fix, with these two questions among its cases, not hand-tuned weights.

### 7.1 Caching

The reasons for this design, and the alternatives, are in ADR-0006. The cache Redis (`allkeys-lru`) is an optimisation, **never an authority**. It stores identifiers, scores and vectors. It never stores document content or generated answers, and every cache hit is re-loaded from Postgres under RLS.

| Key | Value | TTL |
|---|---|---|
| `emb:v1:{sha256(provider, model, revision, dimensions)}:{purpose}:{sha256(text)}` (S2-12, `knowledge/embedding_cache.py`) | the vector as little-endian 32-bit floats, the precision pgvector stores | 30 days |
| `ret:v1:{corpus_gen}:{model_id}:{retrieval_cfg_hash}:{acl_fp}:{sha256(normalized_query)}` (S2-11, `knowledge/retrieval_cache.py`) | per hit the chunk ID, fused score, both ranks and the similarity; the best similarity and both candidate counts. No chunk text, path, title or question | 10 min |

Key parts:

| Part | Source | Changes when |
|---|---|---|
| `corpus_gen` | `corpus_state.generation`, read in the same transaction as the search (§8) | any document, chunk, ACL or active-embedding change |
| `model_id` | the `embedding_models` registry row ID of the active model, not the configured name; a new revision is a new row | the active embedding model changes or a model revision is pinned |
| `retrieval_cfg_hash` | sha256 of `top_k`, `k_candidates`, `rrf_k`, both weights and `RANKING_CODE`, raised whenever the search's SQL or fusion ranks differently. Not the evidence gate's `min_relevance` and `min_sources`: the gate is never cached, it weighs the reloaded hits on every request, so a new threshold applies at once. Not the chunker version: re-chunking rewrites chunks, which moves `corpus_gen` | the ranking settings or code change |
| `acl_fp` | sha256 of policy version + subject + sorted roles + sorted teams. The subject is there because an access entry may name one person: two people with the same roles and teams may read different runbooks, and one's ranking would leave out the other's own | the user, their roles or teams, or the policy change |
| `sha256(normalized_query)` | the question as searched: redacted, spaces trimmed and collapsed, case kept. The same text is embedded and matched, so the key describes exactly what was searched, and a new redaction version makes a new key; neither the question nor this hash of the raw question reaches Redis | the question changes |

**Read path**

1. Open the first transaction as the user, read the active model, `SELECT generation FROM corpus_state` and the model's registry ID.
2. Build the key and `GET` it, before any model call.
3. On a hit, embed nothing: open the second transaction, check the active model is still the same, and load the chunks by ID. RLS applies, so a chunk the user can no longer read, or that is gone, is simply not returned, and nothing takes its place; the rest keep the cached order and ranks. The evidence gate runs on what comes back.
4. On a miss, embed the question, open the second transaction, read the generation again, run the hybrid search and `SET` the result under that generation with its TTL.
5. If Redis fails or takes longer than 0.5 s, the search goes on without it, from Postgres: a warning names the operation and the error type, and the `search` log line says `cache=unavailable`. A 503 never comes from the cache alone.

Because the generation and the search are read in one transaction, they describe the same snapshot. A result computed from newer data can at worst be stored under an older key, which nobody reads any more.

**Invalidation**

| Event | Mechanism |
|---|---|
| Documents ingested, updated or deleted | Trigger bumps `corpus_gen`. All old retrieval keys become unreachable at once. Nothing is scanned or deleted; LRU evicts them. |
| A document's ACL changes | Same trigger. Re-loading under RLS also hides the chunk immediately, even before the bump is visible. |
| Active embedding model switched | The switch transaction flips `embedding_models.is_active` and bumps `corpus_gen`. New keys carry the new `model_id`. |
| Policy, role or team change | New `acl_fp`. |
| Retrieval or chunker settings change | New `retrieval_cfg_hash`. |
| Anything missed | The 10-minute TTL is a backstop, not the main mechanism. |

Each event above but the settings is tested end to end (S2-13a, `tests/integration/test_cache_invalidation.py`): a cached search, the real event, then the same search, which must miss and answer exactly as a search with no cache would on the data as it now stands. The ingestion removes the runbook that answered; the access change withdraws a team's entry, and that person no longer gets the runbook; the model switch is made by the switch command, there and back, and the entry made before it is never read; the policy change is a new policy version.

Embedding cache entries are never invalidated: an embedding is a pure function of what serves it, the purpose and the text. They expire by TTL and LRU. The purpose is in the key because a local model prefixes a question and a document differently; the model is what the provider serves rather than a registry row, because the vector depends on nothing else and the embed job does not read the row's ID. `CachedEmbeddings` wraps any provider, for the search's questions (`QueryProviders`) and the embed job's documents: one `MGET` for a call's texts, only the texts not held sent to the provider, once each and in one call, every vector returned as 32-bit floats whether sent or not, so a text answers the same either way. A text refused as too long is not kept. Without Redis, every text goes to the provider, with a warning naming only the operation and the error type. Each call logs counts (`embeddings`: purpose, texts, cached, sent), and `source_embedded` gains `from_cache`. Questions are cached too, redacted as they are embedded. Research shows an embedding can be partly inverted to text, so whoever can read the cache Redis could approximate users' redacted questions for 30 days; that Redis is reachable only inside the deployment and from this machine.

**No LLM response cache.** A cached answer holds content, so it could outlive a permission change, and chat answers depend on live telemetry that goes stale within minutes. Answers are always generated fresh. Provider-side prompt caching is allowed, because it is keyed by the exact prompt the user is already entitled to send; `llm_calls.cache_hit` records it.

**Embedding model switch**

1. Register the new model. A migration helper creates `embeddings_<slug>` with its HNSW index.
2. A re-embed job fills the new table on the `bulk` queue while search keeps using the old model.
3. When it is complete, one transaction sets the new model active and bumps `corpus_gen`.
4. The old table is dropped by a later migration.

**Metrics:** `remitops_cache_requests_total{cache,result}` and `remitops_cache_rehydration_dropped_total` (chunks dropped by RLS on a cache hit). Hit rate is measured, not assumed.

### 7.2 Ontology-guided knowledge graph (Neo4j)

**Version pins.** Neo4j Community 2026.x (Cypher 25), the official `neo4j` async Python driver, and `neo4j-graphrag` for extraction. Exact versions are pinned in Sprint 0 after checking that the image runs.

**Principle.** Neo4j Community has no access control, so the graph is an **index, never an authority**, in the same way as the cache (§7.1). It holds identifiers and structure. Content, permissions, ownership and risk always come from Postgres under RLS.

**Ontology** (`ontology/ontology.yaml`, validated at load, version recorded with every extraction):

```yaml
version: "2026-12-20.1"
node_types:
  Service:     { source: cmdb }
  Team:        { source: cmdb }
  Change:      { source: cmdb }
  Incident:    { source: app }
  Document:    { source: lexical }          # id only
  Chunk:       { source: lexical }          # id and document_id only, never text
  Component:   { source: extracted, properties: [name] }
  Alert:       { source: extracted, properties: [name] }
  Symptom:     { source: extracted, properties: [name] }
  Metric:      { source: extracted, properties: [name] }
  Remediation: { source: extracted, properties: [name] }
relationship_types:
  DEPENDS_ON:  { source: cmdb }             # Service -> Service
  OWNED_BY:    { source: cmdb }             # Service -> Team
  CHANGED:     { source: cmdb }             # Change -> Service
  AFFECTED:    { source: app }              # Incident -> Service
  HAS_CHUNK:   { source: lexical }          # Document -> Chunk
  MENTIONS:    { source: extracted }        # Chunk -> Service | Component | Alert | Symptom | Metric | Remediation
  INDICATES:   { source: extracted }        # Alert -> Symptom
  MEASURED_BY: { source: extracted }        # Symptom -> Metric
  RESOLVED_BY: { source: extracted }        # Symptom -> Remediation
  APPLIES_TO:  { source: extracted }        # Remediation -> Service | Component
patterns:                                   # the only extracted triples accepted
  - [Alert, INDICATES, Symptom]
  - [Symptom, MEASURED_BY, Metric]
  - [Symptom, RESOLVED_BY, Remediation]
  - [Remediation, APPLIES_TO, Service]
  - [Remediation, APPLIES_TO, Component]
  - [Component, PART_OF, Service]
```

(`PART_OF` is also declared as an extracted relationship type.) Remediation nodes are **hints for investigation only**. The action policy never reads them; proposable actions still come from `policy.yaml`.

**Extraction pipeline** (bulk queue, once per document version):

1. For each redacted chunk, run the `neo4j-graphrag` `LLMEntityRelationExtractor` with the ontology passed as its schema (node types, relationship types, patterns) and structured output enabled.
2. **We do not use the SDK's writer.** Its output is converted to triples and checked by our deterministic validator: node and relationship types must exist in the ontology, the triple's pattern must be listed, CMDB and application relationship types are rejected, and names are length- and character-checked.
3. Entity resolution: names are matched to CMDB services and components through a deterministic alias table, kept as a reviewed `ontology/glossary.yaml` (for example `checkout`, `cart service` and `checkout-api` for one service), like a SKOS glossary but in the same YAML as the ontology. Loading fails if one alias names two entities. Unmatched names stay as extracted nodes, keyed by `(type, normalised name)`.
4. The accepted and rejected triples are stored in `kg_extractions` with the chunk ID, ontology version and extractor model. Rejections are counted in `remitops_kg_triples_rejected_total{reason}`.

**Projection.** Postgres triggers on `services`, `service_dependencies`, `documents`, `chunks`, `document_services` and `kg_extractions` write to `graph_outbox` in the same transaction. The projector worker reads the outbox in order and applies idempotent `MERGE` and `DELETE` statements in a write session, marks rows processed, and at the end of each batch bumps `corpus_state.generation`. Every extracted relationship carries `source_chunk_ids`; when a chunk is deleted its IDs are removed, and a relationship or extracted node with no remaining sources is deleted. `remitops graph rebuild` wipes the graph and replays it from Postgres, so the graph is always reproducible without re-running extraction.

**Query templates.** All graph reads go through named templates in `remitops/knowledge/graph/queries.py`. Values are parameters, never string-built; labels and relationship types come from allow-listed enums; depth is at most 3; every query has `LIMIT` and runs in a read session with a transaction timeout. Example, dependency traversal constrained to the user's allowed services:

```cypher
CYPHER 25
MATCH p = (s:Service {id: $start})-[:DEPENDS_ON*1..3]->(t:Service)
WHERE all(n IN nodes(p) WHERE n.id IN $allowed_service_ids)
RETURN t.id AS service_id, min(length(p)) AS depth
ORDER BY depth LIMIT 50
```

`$allowed_service_ids` is computed per request from Postgres under RLS. Stopping at hidden nodes prevents inference through services the user cannot see.

**GraphRAG retrieval:**

1. Hybrid search (§7) gives candidate chunks.
2. Entity linking: service, component and alert names in the question or triage are matched deterministically to graph nodes.
3. Graph expansion (if `rag.graph_expansion` is on): chunks that `MENTIONS` the linked entities and their one-hop neighbours, plus runbooks of services within one dependency hop, all constrained to the allowed service set. Gives chunk IDs with a lower prior weight.
4. Weighted reciprocal rank fusion of both candidate lists (`rag.rrf_weights`: vector, text and graph, equal by default). The weights are set from the retrieval ablation (S4-16), never by hand-picked ratios.
5. Reranker (if `rag.reranker` is on): a `Reranker` protocol (local cross-encoder or API) re-scores the top 30. Model and version are part of `retrieval_cfg_hash`.
6. **Re-load every chunk from Postgres under RLS.** Anything the user cannot read disappears.
7. Evidence gate.

**Tools** (all read-only sessions, all audited with template name and parameters):

| Tool | Requires | Returns (after RLS re-load) |
|---|---|---|
| `trace_dependencies(service, direction, depth<=3)` | `telemetry.read` | services with depth |
| `upstream_changes(service, since, depth<=3)` | `telemetry.read` | changes on upstream services |
| `related_runbooks(entity, limit)` | `runbook.read` | chunks linked through `MENTIONS` |

An extracted entity's name is shown to the model only if at least one of its `source_chunk_ids` is readable by the user.

**Failure.** If Neo4j is unavailable, retrieval skips steps 2 and 3, the result is flagged `graph_unavailable`, and the run record says so.

**Why no community summaries.** Model-written summaries of graph clusters combine text from documents with different access lists, so no single access list is correct for the summary. They are left out (ADR-0002).

### 7.3 Retrieval evaluation

`src/remitops/evaluation/` measures retrieval and abstention on the real corpus (PRD §8.1). The question sets and the reports live in `eval/`: the sets are data for review, and a report is committed evidence that is never replaced.

**Labels that survive re-chunking.** A retrieval question names the document that answers it, by source and path, and quotes one or more exact sentences from the answer (its anchors). Each run reads the document's chunks and finds the relevant ones again: those holding an anchor, with whitespace compared collapsed and case kept. Chunk IDs and ordinals are never labels, as they change with the chunker's limits, so the same questions score another chunking (S2-14b). An anchor found in no chunk, or a document with no chunk the reader can see, stops the run (`UnresolvedAnchor`) before the first search: a wrong label is never scored as a miss.

**How it runs.** On demand, as a reader role (viewer by default) with an identity made in code, not signed in: the database applies that role's rules as for any user. Every search goes through `knowledge.search.search` under row-level security with no cache, so the numbers describe retrieval, not Redis. Three modes: hybrid (the settings as given), vector-only (both text weights 0) and text-only (`weight_vector` 0, every question searched by text). Abstention asks the real evidence gate (S2-9) at the configured threshold: the retrieval questions should be answered, the off-corpus questions refused. Questions a reader may not see are tested on the fixture corpus only, as every real source is readable by every reading role.

**Metrics.** A question's rank is where the first relevant chunk appears. Hit@1, 3, 5 and 8, MRR, and nDCG@8 with binary relevance, overall, by source and by style (asked by name or by symptom); abstention precision and recall, with no value where nothing was refused or nothing should be. `top_k` must be at least 8.

**The report** records the date in UTC, the model and its dimensions, the chunker version and the chunking as stored, the corpus generation, each source's commit, the retrieval settings and the role asked as, then the numbers and only the mistakes. There is no pass/fail threshold: a report is a measurement, and a change to retrieval is judged against the last one. The first, `eval/reports/2027-01-01-baseline.md` (S2-14a), found full text lowering hybrid below vector alone, the reason for S2-14c.

**Comparing chunkings** (S2-14b). `python -m remitops.evaluation.sweep` runs the same sets at six settings: targets of 300, 500 and 800 tokens, each with and without the heading prefix (`knowledge.chunk_heading_prefix`, which changes only the embedded text and its hash, never the cuts or the full-text index). It writes only to a local database named `remitops_eval`, so neither the stack's database nor Supabase's (both named `postgres`) can be chunked by it. Each source is downloaded once at its pinned commit, then written for each setting through ingestion's own `write`, so re-chunking, hashing and the matching of stored rows are ingestion's code; the new chunks are embedded by the embed job, with no Celery, Redis or cache. The stack's own setting runs first and must reproduce the committed baseline within 0.05 in Hit@8 and MRR in every mode, or the sweep stops: a difference would mean the isolated run does not answer as the stack does. Two runs of one setting on identical chunks differ by up to about that much, as the provider's vectors vary slightly near ties, so smaller differences between settings are not findings. The result (ADR-0004): the prefix is kept, and no target beat 500 tokens.

**Full-text search that finds names** (S2-14c). Measured on the stack, as the index did not change (`eval/reports/2027-01-02-full-text.md` against the baseline): text-only Hit@8 rose from 0.400 to 0.617 and MRR from 0.226 to 0.423, questions asked by name from 0.500 to 0.900, and Prometheus Operator's questions, whose titles split names into words, from 0.200 to 0.600. Hybrid ranked better (MRR 0.556 to 0.624, Hit@1 0.400 to 0.483) with the same Hit@8, 0.867; vector-only search and abstention were identical. With the text list at half weight (`eval/reports/2027-01-02-full-text-weight-0.5.md`), hybrid MRR rose again to 0.691, Hit@1 to 0.567 and Hit@8 to 0.900, with no question asked by name lost and abstention unchanged; Hit@8's gain is within the noise, MRR's is not, and 0.5 became the default. Hybrid still trails vector alone (Hit@8 0.900 against 0.950, MRR 0.691 against 0.768), entirely on questions that describe a symptom: their words are rarely the runbook's, so the text list finds their answer only a third of the time and its candidates push vector's answer down. Lowering the weight further only approaches vector alone, and choosing among weights on 60 questions would fit the set rather than measure the search; closing that gap needs a different kind of change (S2-14e).

**A held-out set** (S2-14e). `eval/datasets/retrieval-holdout.yaml` holds 40 questions, 30 asked by symptom, over runbooks the main set never uses (Prometheus Operator's and OpenShift's) or sections it does not anchor (Kubernetes' guides), each anchor found in its own document only. It confirms a change chosen on the main set, once: a set that chooses cannot also judge the choice.

**Questions that name nothing** (S2-14e). The text list now weighs per question: `weight_text` when the question names something, `weight_text_without_names` when it does not. On the main set, at 0, hybrid Hit@8 rose from 0.900 to 0.950, level with vector alone, MRR from 0.691 to 0.793 and Hit@1 from 0.567 to 0.700; its misses are exactly vector's; nothing asked by name was lost and abstention was identical. At 0.25 every measure was lower, so 0 became the default (`eval/reports/2027-01-02-without-names-0.md`, `-0.25.md`). On the held-out set, where the weight was not chosen, hybrid equals vector (Hit@8 0.700, MRR 0.582); with every question weighted alike it had trailed, MRR 0.469 (`eval/reports/2027-01-02-holdout.md` against `-holdout-without-names-0.5.md`). That set is also much harder: vector Hit@8 0.700 against 0.950 on the main set, symptom questions 0.600, OpenShift's 0.500. The main set, written while the search was built, overstated retrieval for questions in a user's own words; ranking them better is the reranker's work (S4-15), where whether the text list still earns its place for named questions, as it did not on the held-out set, is measured again.

## 8. Database

**Host and pooling.** Supabase Postgres with pgvector (ADR-0003). SQLAlchemy 2 async with psycopg 3. The app connects as `remitops_app` through Supavisor's transaction pooler (port 6543, login `remitops_app.<project-ref>`), which does not support prepared statements, so the engine sets `prepare_threshold=None`. Migrations connect as `remitops_migrator` through the session pooler or the direct connection. Every unit of work is one transaction. Local development and CI use a `pgvector/pgvector` container instead.

**Schema.** Every RemitOps object lives in the `remitops` schema; nothing is created in `public`. Both roles use `search_path = remitops`. The baseline migration revokes all privileges on the schema from `PUBLIC`, `anon`, `authenticated` and `service_role`, and alters default privileges so future objects are not granted to them. The schema is never added to Supabase's exposed schemas, and the project's Data API is switched off. `core/data_api_boundary.py` (S2-15) checks all of it from the catalog and as each API role, in a read-only transaction: in CI against the container, and against the hosted project with `python -m remitops.core.data_api_boundary`, which exits 1 on a finding and names what it could not check (the exposed schemas, which Supabase keeps outside Postgres). A release that adds a role (as S2-5 added `remitops_ingest`) needs the bootstrap run again before its migrations: the first hosted check found a project bootstrapped before that role and never migrated.

**Roles.** `remitops_migrator` owns the `remitops` schema and runs Alembic. `remitops_app` has only the grants it needs: no DDL, no UPDATE or DELETE on `audit_log`, and it is not the table owner, so RLS always applies to it (`FORCE ROW LEVEL SECURITY` is also set). Since S2-3 it cannot write runbooks at all. `remitops_ingest` is the only role that can: `SELECT, INSERT, UPDATE, DELETE` on `documents`, `document_acl` and `chunks`, and `SELECT` on `sources` and `source_readers`, granted table by table (migrations 0006 and 0007), and `INSERT` on the three writable columns of `audit_log`, for `knowledge.*` events only (0008), and nothing else (the schema's default privileges go to `remitops_app` only, so a later table gives it nothing). RLS stays forced; `<table>_ingest` policies let it read, change and remove every row, for that role alone, instead of `BYPASSRLS`, which the bootstrap refuses. Since migration 0007 they also check every row it writes against the registry: a document must carry its source's owner team and classification, and an access entry must name one of its source's readers. Even with its credentials, nobody can grant a runbook to an extra reader. Only `worker-bulk` holds its URL (`REMITOPS_DB__INGEST_URL`). The bootstrap creates all three roles with different passwords and checks that none is a member of another.

**RLS context.** Every transaction on behalf of a user goes through `as_user(engine, user, capabilities=..., statement_timeout_ms=...)` in `remitops/core/db.py`, which starts it with:

```sql
SELECT set_config('remitops.subject', :subject, true),
       set_config('remitops.roles',   :roles_csv, true),
       set_config('remitops.teams',   :teams_csv, true),
       set_config('remitops.capabilities', :capabilities_csv, true),
       set_config('statement_timeout', :timeout, true);
```

The third argument `true` makes the settings transaction-local, which is what makes this safe behind a transaction-pooling connection pooler: an integration test reuses one connection and finds nothing left behind. A transaction with no settings sees nothing, because every policy compares against them.

- Roles, teams and capabilities are sent sorted, as comma-separated lists. The capabilities are the caller's `effective()` grant, a required argument. A subject that is empty, or a role, team or capability name that is empty or contains a comma, raises `InvalidAskerError` before any connection is taken: a comma would turn one name into two.
- `user` is anything with `subject`, `roles` and `teams` (a `Principal` fits), because `core` imports nothing above it.
- The few places that open a transaction directly use only tables without row-level security, or run before anyone signs in: the audit log and its verifier, the policy versions, the readiness check and the bootstrap. A unit test reads the source and fails if that list changes, either way, so a new direct connection is a decision a reviewer sees.

**Knowledge policies** (migration `0005`). The rules form a chain, so the check that names a reader exists once:

```sql
CREATE POLICY document_acl_read ON document_acl FOR SELECT TO remitops_app USING (
  'runbook.read' = ANY (string_to_array(current_setting('remitops.capabilities', true), ','))
  AND (   (grantee_type = 'team'      AND grantee = ANY (string_to_array(current_setting('remitops.teams', true), ',')))
       OR (grantee_type = 'role'      AND grantee = ANY (string_to_array(current_setting('remitops.roles', true), ',')))
       OR (grantee_type = 'principal' AND grantee = current_setting('remitops.subject', true)))
);
CREATE POLICY documents_read ON documents FOR SELECT TO remitops_app USING (
  EXISTS (SELECT 1 FROM document_acl a WHERE a.document_id = documents.id)
);
CREATE POLICY chunks_read ON chunks FOR SELECT TO remitops_app USING (
  EXISTS (SELECT 1 FROM documents d WHERE d.id = chunks.document_id)
);
```

A subquery inside a policy is itself filtered by row-level security, which is what makes the chain work; `FORCE ROW LEVEL SECURITY` keeps the owner from stepping around it. A user sees only the access entries that name them, so they never learn which other teams may read a document. `remitops.capabilities` is what `effective()` allows, so Postgres applies the same result as the code: an admin who also holds another role, or an agent whose ceiling leaves out `runbook.read`, reads nothing. Only reading has rules, and the application's INSERT, UPDATE and DELETE on these tables are revoked, so a write fails loudly instead of changing nothing; who may write is decided with ingestion (S2-5). Integration tests check every demo user's documents and chunks, written out in full.

Similar policies cover incidents (team of the service), conversations and messages (owner only), proposed actions and approvals (team scope, plus approver roles), and audit tables (auditor and admin only).

**Triggers.**
- `approvals_sod`: rejects an insert where `approver_id = proposed_actions.proposed_by`.
- `audit_log_append_only`: rejects UPDATE and DELETE.
- `audit_log_allowed_event`: fires before `audit_log_chain` and refuses, as `insufficient_privilege`, any event but `knowledge.*` from the ingest role and any `knowledge.*` event from the application, so neither can record the other's events.
- `graph_outbox_*`: on `services`, `service_dependencies`, `documents`, `chunks`, `document_services` and `kg_extractions`, insert an outbox row in the same transaction (§7.2).
- `corpus_generation_bump` (migration 0015, S2-10): three statement-level `AFTER` triggers, one each for `INSERT`, `UPDATE` and `DELETE` (a trigger with a transition table may have only one event), on `documents`, `chunks`, `document_acl`, `embedding_models` and each `embeddings_<model>` table. Each passes the rows its statement changed, and the function runs `UPDATE corpus_state SET generation = generation + 1` only if there are any, so a statement that changes no row, or a cascade that removes none, leaves the generation where it was (ADR-0005, decision 8). It is a trigger rather than application code so that no write path can forget it. `corpus_state` holds one row, raised inside the writer's transaction rather than by a sequence, which would move before the commit and never roll back, so a search could read the new number with the old data. The function runs as its owner, so a writer needs no right on the row: the ingest role has none, and the application, whose searches read it, may only read it. Neither may call the function. A migration that adds a model's table runs `vector_tables.counted()` after `create()`, and a test checks that every table a search reads, every embeddings table included, has all three. `TRUNCATE` fires none of them: only the owner may truncate, and no code does. The row lock serialises concurrent ingestion writers until commit; ingestion runs on the low-concurrency `bulk` queue, and readers are never blocked (MVCC).
- `audit_log_chain`: under an advisory lock held until commit, numbers the entry without gaps, sets its time, sets `prev_hash` to the last entry's `hash` and computes `hash` as SHA-256 over every field written as `<length in bytes>:<text>`, the time in UTC with microseconds. The application and the ingest role may insert only `event`, `subject` and `details` (JSON text, stored as written). The trigger runs as its owner (`SECURITY DEFINER`, `search_path` pinned), so the ingest role can add entries without being able to read the log. The verifier (`remitops.audit.verify`, also `GET /audit/verify`) recomputes the chain independently and reports the first broken entry, or the latest hash, which must be compared with a copy kept elsewhere: a chain rewritten from its start, or cut short, is still a chain.

**Migrations.** Alembic, one revision per change, never edited after merge. CI starts a fresh `pgvector/pgvector` container per run, creates the Supabase API roles (`anon`, `authenticated`, `service_role`) in it, runs `alembic upgrade head` and the integration tests. Local tests use the same container, so neither depends on the network or a Supabase project.

## 9. Incident workflow

### 9.1 State

```python
class IncidentState(TypedDict):
    run_id: UUID
    incident_id: UUID
    on_behalf_of: PrincipalRef        # resolved on-call responder of the owning team (AGT-7)
    triage: Triage | None
    evidence: list[EvidenceChunk]
    retrieved_chunk_ids: set[UUID]
    findings: Findings | None
    proposal: ProposedAction | None
    decision: ActionDecision | None
    approval: ApprovalOutcome | None
    execution: ExecutionResult | None
    budget: BudgetCounters
    status: RunStatus
```

The principal is a reference that is resolved and re-checked against Keycloak and the database when the run resumes. A principal revoked while a run waits for approval makes the run fail closed.

### 9.2 Graph

```
triage → gather_evidence → evidence_gate ─(insufficient)→ escalate → END
                                         └(ok)→ investigate → validate_findings → plan_remediation
→ action_policy ─(deny)→ record_denial → END
                ├(auto)→ execute → verify → close → END
                └(approval)→ await_approval [interrupt] ─(approved)→ execute → verify → close → END
                                                         └(rejected|expired)→ record_outcome → END
```

- `triage`: small model, structured output.
- `investigate`: a `create_agent` ReAct subgraph with the harness middleware stack, within the budget.
- `validate_findings`, `action_policy`, `execute`, `verify`: plain code with no model call.
- `await_approval`: calls LangGraph `interrupt()` with the approval payload. The approval API resumes the run with `Command(resume=...)` on the same `thread_id`.
- Checkpointer: `AsyncPostgresSaver` on the same database, with its tables in the `remitops` schema.

### 9.3 Actions

`ProposedAction(action_type, target_service, params, rationale, cited_chunk_ids)`. `decide_action` returns `deny(rule, reason) | auto | approval(required_role)`. A denial names the rule it broke, so the agent can propose something else within the run's budget; code decides every proposal again. The executor:

1. Re-loads the action and re-runs `decide_action` and `can_approve` with the current policy.
2. Inserts `action_executions` with `idempotency_key = sha256(action_id + attempt_scope)` using `ON CONFLICT DO NOTHING`. If nothing was inserted, the action already ran: return the stored result.
3. Calls the simulator action API with the worker's service-account token and the idempotency key as a header.
4. Stores the result. `verify` then polls simulator metrics against the scenario's recovery condition.

## 10. Workers

Celery with Redis core as the broker.

| Setting | Value |
|---|---|
| Queues | `urgent` (sev1 runs, approvals resumed), `normal` (other runs, chat side tasks), `bulk` (ingestion, re-embed, evaluation). Each has its own direct exchange and routing key, both its name: a queue without them takes the default queue's, and a task sent to one would be delivered to all three. A misspelt queue fails (`task_create_missing_queues=False`). |
| Reliability | `task_acks_late=True`, `task_reject_on_worker_lost=True`, `worker_prefetch_multiplier=1`, broker `visibility_timeout` (`workers.visibility_timeout_seconds`, 7200 by default) above the longest a task may run; settings that break this are refused at start-up. Workers look for abandoned tasks every 10 s (Kombu's `unacked_restore_interval` 10, `unacked_restore_throttle` 1; its default throttle would look only every 100 s). |
| Timeouts | a hard time limit per task (`workers.time_limit_seconds`, 600 by default, or the task's own) with a soft limit at 90%; a task allowed to outlive the visibility timeout stops the worker from starting |
| Messages | JSON only (pickle would let whoever can write to the broker run code in a worker); no results stored in Redis, since tasks write to Postgres |
| Arguments | identifiers only: `UUID`, `int`, `bool`, or a `str` whose name ends in `_id` or `_name`. Arguments are visible to anyone who can read the broker or Flower. Checked when the application is finalised, so a task that breaks the rule stops the worker before it takes a task. |
| Deliveries | every task is a `RemitOpsTask` (the start-up check refuses any other). Before a task runs, its delivery is counted in Redis core under `remitops:deliveries:<task id>:<attempt>`, expiring after 4 × the visibility timeout; Celery's Redis transport keeps no such count. Past 3 deliveries the task is acknowledged without running and logged as `task_abandoned`, so a task that kills its worker cannot loop forever. If the count cannot be made, the task does not run. Not done with Celery signals, whose handlers' exceptions Celery swallows. |
| Retries | only for an error whose `temporary` attribute is exactly `True` (such as `FetchError` for a timeout, 403, 429 or 5xx): at most 5, after 30, 60, 120, 240 and 480 s, with no random spread. Any other error fails the task at once. Each retry is a new attempt with its own delivery count. Tasks must still be safe to run twice. |
| Failures | logged as `task_failed` or `task_abandoned` with the task's name, ID, attempt and the error's type, never its message, which may carry data. Operations events, not audit events; Flower shows them too. |

Locally, Compose runs two workers from the API's image: `worker` (`urgent` and `normal`, concurrency 2) and `worker-bulk` (`bulk`, concurrency 1), about 170 MB together. Each answers a ping through the broker as its health check. Workers run on Linux: on Windows, Celery's blocking loop never reaches Kombu's look for abandoned tasks, so an integration test that kills a worker mid-task and sees the task run again runs on Linux only (in CI).

The `bulk` queue also runs knowledge-graph extraction and the graph projector (a single consumer, so outbox order is preserved).

Beat schedules: a stale-run reaper (re-queues runs whose heartbeat stopped), approval expiry, scenario clock ticks for the simulator, and the nightly audit-chain verification.

Flower (observability overlay) is served at `https://remitops.localhost/ops/flower/`, on the app's host because the `__Host-` session cookie reaches no other host. Traefik asks `/auth/verify?capability=admin.workers` before every request; `admin.workers` is a managing capability, so only admin holds it. The Flower router matches only `GET` and `HEAD`, so Flower is read-only: its buttons that cancel tasks or stop workers reach the API, which has no such route. The router has an explicit priority, because Traefik otherwise prefers the longer app rule. Flower runs from the API's image with only the broker address, no published port, and no other secret.

Grafana (observability overlay, S2-13c) is served at `https://remitops.localhost/ops/grafana/` the same way, for its own managing capability, `admin.metrics`, which only admin holds. Its router matches every method, because Grafana's panels ask for their data with `POST`. What a request may then do is Grafana's: whoever the API lets through is an anonymous Viewer, and no account exists, not even Grafana's default admin (`GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION`). With the login form and basic auth off, Grafana has no password sign-in at all, so an attempt is refused as not configured. Viewers cannot edit, snapshots are off, and nothing is sent to grafana.com. Its one data source (Prometheus) and its dashboards are files mounted read-only, and Grafana can neither save nor delete them. The session cookie is `SameSite=Strict`, so a `POST` started by another site carries no session and is sent to sign in. Grafana holds no secret and publishes no port.

## 11. API surface

All routes are under `/api/v1`, need a session, and return errors as `application/problem+json`. Each one names its capability with `requires(...)`, or says `any_signed_in_user`; if a route under `/api` says neither, the API does not start. A 403 does not say which capability is missing.

| Method and route | Capability |
|---|---|
| `GET /me` | any authenticated user. Returns roles, teams, the user's own capabilities, the policy version and the CSRF token. |
| `GET /incidents`, `GET /incidents/{id}` | `incident.read` (RLS scopes the rows) |
| `GET /incidents/{id}/timeline` | `incident.read` |
| `GET /incidents/{id}/runs/{run_id}` | `incident.read` |
| `GET /approvals` | approver of some risk tier |
| `POST /approvals/{action_id}` | `can_approve` for that action |
| `POST /chat/conversations`, `GET /chat/conversations` | `chat.use` |
| `POST /chat/conversations/{id}/messages` | `chat.use`. Returns an SSE stream. |
| `GET /audit/events`, `GET /audit/verify` | `audit.read` |
| `GET /admin/policy`, `GET /admin/policy/versions` | `admin.policy` |
| `POST /alerts` | simulator service account plus a valid HMAC signature and timestamp within 5 minutes |

## 12. Web application

- Vite, React, TypeScript in strict mode, Tailwind, Radix UI primitives, TanStack Query, React Router.
- One `api()` wrapper: same-origin `fetch` with `credentials: "same-origin"`, sends the CSRF header on unsafe methods, and on 401 sends the user to `/auth/login?next=<current path>`.
- Nothing is stored in localStorage or sessionStorage. The CSRF token is held in memory, from `/api/v1/me`.
- The chat stream uses `fetch` with a streamed body reader on a POST. The route is CSRF-protected, and the reader parses SSE frames.
- The UI hides controls the user lacks, using the capabilities from `/me`. That is a convenience only; the server enforces everything.
- Design tokens for colour, spacing and type, light and dark themes, WCAG AA contrast checked in CI with axe.

## 13. Observability

- OpenTelemetry SDK with automatic instrumentation for FastAPI, Celery, SQLAlchemy, Redis and httpx. A manual span wraps each graph node and tool call.
- GenAI spans follow the OpenTelemetry GenAI semantic conventions (model, token counts). Prompt and response content is off by default (`telemetry.capture_content=False`).
- JSON logs carry `trace_id`, `span_id`, `correlation_id`, `run_id` and the subject hash, never the raw subject or email.
- Key metrics: `remitops_tool_denials_total{tool,role}`, `remitops_guardrail_triggers_total{rule}`, `remitops_evidence_gate_total{result}`, `remitops_runs_total{status}`, `remitops_approvals_pending`, `remitops_llm_cost_usd_total{provider,model}`, `remitops_queue_depth{queue}`.
- Grafana dashboards are JSON files in `infra/grafana/dashboards/`, provisioned at start. The first, `caches.json` (S2-13c), charts the cache counters below: the hit ratio, lookups by result, chunks a cached search left out, embedding texts cached or sent, and cache failures, in UTC. A test checks that it asks only for the counters the code defines, under their Prometheus names.
- The Collector sends metrics to Prometheus's own OTLP receiver (`--web.enable-otlp-receiver`). Prometheus scrapes nothing, keeps 15 days, and publishes no port, since it has no sign-in: Grafana, behind the edge, is its only reader. It names `remitops.retrieval_cache.lookups` as `remitops_retrieval_cache_lookups_total`; `service.name` becomes the `job` label and `service.instance.id`, one per process, the `instance` label, so the two processes of one worker never overwrite each other's counts.
- Metrics are pushed, never scraped from the application: each process registers one meter provider (`core/telemetry.py`) that sends its counts over OTLP to the Collector every 15 s, the same path as traces, so no unauthenticated `/metrics` endpoint exists. The API registers it at start-up; each Celery worker process after Celery forks it, since an export thread does not survive a fork (`workers/metrics.py`). Each shuts its provider down on exit, which sends the last counts. With telemetry off, nothing is registered and every counter counts nothing.
- Cache metrics (S2-13b, `knowledge/cache_metrics.py`): `remitops.retrieval_cache.lookups{result}` (hit, miss, unavailable), `remitops.retrieval_cache.dropped_chunks` (chunks a hit named that its reload under row-level security left out), `remitops.embedding_cache.texts{purpose,result}` (document or query; cached or sent) and `remitops.cache.unavailable{cache,operation}` (retrieval or embedding; get or set). Every label value is checked against a fixed set in code, and any other raises an error, so no label can hold a person, a question, a path or a chunk ID. A search writes to the retrieval cache only after a miss, so a failed read is never followed by a write.
- HTTP server metrics come from the FastAPI instrumentation once the provider is registered: active requests, duration, and request and response sizes, by method, status code and route. The route label is the matched route's template or absent, never the raw path or the query string, which carries the authorization code during a login (`tests/unit/api/test_http_metrics.py`).

## 14. Model gateway

`init_chat_model(f"{provider}:{model}")` for each tier, wrapped with timeouts, retries and a fallback built with `with_fallbacks`. Prompts are versioned files (`prompts/<name>/v<n>.md`); the version is recorded in `llm_calls`. Model responses are not cached (§7.1). A provider-specific cost table converts tokens to cost and is updated by hand with a date stamp.

## 15. Error handling

| Situation | Behaviour |
|---|---|
| Permission denied at the API | 403 problem response, audited |
| Tool denied | Fixed refusal to the model, audited, metric. The run continues. |
| Evidence gate fails | No model call. Status `insufficient_evidence`, escalated, audited. |
| Output validation fails twice | Fail closed: status `invalid_output`, nothing shown or executed |
| Budget breached | Status `budget_exceeded`, partial findings kept and labelled |
| Provider error | Retry, then the fallback tier, then status `provider_unavailable` |
| Neo4j unavailable | Retrieval falls back to hybrid search, flagged `graph_unavailable`; graph tools return a fixed "graph temporarily unavailable" result |
| Worker dies mid-run | Message redelivered (acks late). The run resumes from its last checkpoint. Idempotency keys prevent double execution. |
| Principal revoked during a paused run | Resume fails closed, audited |

## 16. Testing strategy

| Level | Scope | Tooling |
|---|---|---|
| Unit | Policy decisions (table-driven, every role × capability × scope), guardrails, chunking, RRF, hash chain, cache key construction | pytest, Hypothesis for property tests on policy invariants |
| Integration | Supabase API roles (`anon`, `authenticated`, `service_role`) and `PUBLIC` hold no privilege in the `remitops` schema, list no table and read none (S2-15); graph projection and rebuild, Cypher templates against a real Neo4j, traversal limited to the allowed set; cache invalidation on ingest, ACL change and model switch; RLS policies per table and role, BFF flows against a real Keycloak, Celery tasks, the hybrid search SQL | pytest with Docker Compose services; a pgvector container in CI |
| Contract | RemitOps ↔ simulator HTTP contracts | Pydantic schemas shared through generated OpenAPI clients |
| End to end | Each role's user stories in the browser | Playwright |
| Evaluation | PRD §8 suites; retrieval and abstention (§7.3) | `python -m remitops.evaluation` over `eval/datasets/`, reports in `eval/reports/`; recorded model responses for CI |

Recorded responses: the model gateway can run in `record` or `replay` mode, keyed by prompt version, model and message hash. Pull-request CI uses `replay`, so the leak gate is deterministic and free. Scheduled and on-demand runs use live providers.

## 17. Local environment

`docker compose up` starts Traefik, Neo4j, the API, workers (one per queue), beat, Flower, the simulator, Keycloak and its Postgres, Redis core and Redis cache, the OTel Collector, Jaeger, Prometheus, Loki, Grafana and the web dev server. Supabase is reached by URL; without one, the local pgvector container is used. A `make bootstrap` target runs migrations, loads the policy, ingests a small source set and seeds the simulator.

Everything is served on `https://remitops.localhost` through Traefik with a local certificate, so Secure cookies and SameSite rules behave as they would in a real deployment.

## 18. Architecture decision records

To be written in `docs/adr/` during Phase 0 and 1:

1. Deterministic enforcement; LLM-as-judge only offline
2. BFF with server-side tokens instead of tokens in the browser
3. Postgres RLS with transaction-local settings
4. One embeddings table per model
5. Fixed LangGraph workflow with agentic nodes, instead of a free-form agent
6. Tool visibility by middleware plus a per-user action enum
7. Two Redis instances with different eviction policies
8. Hash-chained audit log in Postgres
9. Simulator as an external system over HTTP
10. Recorded model responses for CI evaluation
11. Ontology-guided GraphRAG with Neo4j as an index, not an authority (written early as ADR-0002)
12. Supabase Postgres with RemitOps data in a dedicated schema the Data API cannot reach (written early as ADR-0003)

## 19. Open items

- Choice of Hugging Face embedding model: decided in ADR-0008, `nomic-ai/nomic-embed-text-v1.5` served locally by Text Embeddings Inference, because a chunk can hold 1,500 tokens of code and must be embedded whole.
- Exact injection-pattern set. Seeded from public prompt-injection datasets with compatible licences, recorded in `SOURCES.md`.
