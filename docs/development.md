# Developing RemitOps

Running the platform, the checks and the evaluations. The [README](../README.md) has the short version.

## Set up and run the platform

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

Keycloak runs at <https://auth.remitops.localhost> with the `remitops` realm imported from [`infra/keycloak/realm-remitops.json`](../infra/keycloak/realm-remitops.json). Every demo user's password is `REMITOPS_KEYCLOAK_DEMO_PASSWORD` from your `.env`.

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
  uv run pytest -m platform -v
```

A test whose variable is not set is skipped: without `REMITOPS_JAEGER_URL` (after `dc up`, with no Jaeger) the two trace tests, without `REMITOPS_APP_URL` the edge and sign-in tests, without `REMITOPS_KEYCLOAK_URL` the Keycloak tests, without `KEYCLOAK_ADMIN_PASSWORD` the refresh tests, without `REMITOPS_PLATFORM_REDIS_URL` the two sign-in tests that look up the session (they only read). The `export` line takes only the Keycloak variables from `.env`, not the whole file.

If the HTTPS tests time out although the pages open in a browser, check that `python -c "import socket; print(socket.gethostbyname('auth.remitops.localhost'))"` prints `127.0.0.1`. If not, the hosts file entry from the quick start is missing; VPN and security software sometimes restore an older copy of that file.

### The demo

The README's demo signs in as `vera.viewer` and `adam.admin` through the real login flow, asks the search route the same question as both, and prints what each got back. It needs the stack running and the local CA:

```bash
export $(grep -E '^REMITOPS_KEYCLOAK_DEMO_PASSWORD=' .env | xargs)
REMITOPS_APP_URL=https://remitops.localhost \
REMITOPS_TLS_CA="$(git rev-parse --show-toplevel)/infra/tls/export/remitops-local-ca.crt" \
uv run python -m tests.platform.demo_search ["another question"]
unset REMITOPS_KEYCLOAK_DEMO_PASSWORD
```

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
