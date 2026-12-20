# Sprint 0: Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Python project, local platform and CI pipeline that every later sprint builds on, ending with a traced `/readyz` request visible in Grafana.

**Architecture:** One `remitops` package under `src/` with sub-packages whose import boundaries are enforced by `import-linter`. A FastAPI app factory wires settings, logging, tracing, and the Postgres and Redis clients. Docker Compose runs the platform services. GitHub Actions runs every check.

**Tech stack:** Python 3.12, uv, FastAPI, Neo4j (async driver), pydantic-settings, structlog, OpenTelemetry, SQLAlchemy 2 async with psycopg 3, redis-py asyncio, Alembic, pytest, Ruff, mypy, import-linter, Docker Compose, Traefik, OTel Collector, Tempo, Loki, Prometheus, Grafana, Keycloak.

**Branch:** `sprint-0-foundation`

**Scope note:** settings models for OIDC, sessions, models, embeddings, RAG and budgets are **not** added here. Each is added in the sprint that first uses it (YAGNI).

---

## File map

| File | Responsibility |
|---|---|
| `pyproject.toml` | Dependencies, tool configuration, import contracts |
| `.python-version`, `.gitignore`, `.env.example` | Toolchain pin, ignores, documented settings |
| `src/remitops/__init__.py` | Package version |
| `src/remitops/{identity,harness,knowledge,agents,actions,audit,workers}/__init__.py` | Empty sub-packages with a docstring stating their responsibility |
| `src/remitops/core/settings.py` | Typed configuration |
| `src/remitops/core/logging.py` | JSON logging with trace correlation |
| `src/remitops/core/telemetry.py` | Tracer provider construction |
| `src/remitops/core/db.py` | Async engine factory |
| `src/remitops/core/resources.py` | Opens and closes Postgres and Redis clients, exposes readiness checks |
| `src/remitops/api/app.py` | FastAPI app factory |
| `src/remitops/api/health.py` | `/healthz` and `/readyz` |
| `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_baseline.py` | Migrations |
| `infra/compose.yaml` and `infra/{otel,tempo,prometheus,grafana,traefik}/…` | Local platform |
| `Dockerfile`, `.dockerignore` | API image |
| `.github/workflows/ci.yml` | CI |
| `.pre-commit-config.yaml` | Local hooks |
| `docs/adr/0000-template.md`, `docs/adr/0001-deterministic-enforcement.md` | Decision records |
| `README.md` | Project overview and quick start |
| `tests/conftest.py`, `tests/unit/…`, `tests/integration/…` | Tests |

---

### Task 1: Project tooling

**Files:**
- Create: `pyproject.toml`, `.python-version`, `src/remitops/__init__.py`, `tests/__init__.py`, `tests/unit/__init__.py`, `tests/unit/test_package.py`
- Modify: `.gitignore`

- [ ] **Step 1: Create the branch**

```bash
git checkout -b sprint-0-foundation
```

- [ ] **Step 2: Write `pyproject.toml`**

```toml
[project]
name = "remitops"
version = "0.1.0"
description = "Permission-scoped multi-agent incident reasoning for IT operations (reference implementation)"
requires-python = ">=3.12"
license = { text = "MIT" }
dependencies = [
  "fastapi>=0.115",
  "uvicorn[standard]>=0.32",
  "pydantic>=2.9",
  "pydantic-settings>=2.6",
  "structlog>=24.4",
  "sqlalchemy[asyncio]>=2.0.36",
  "psycopg[binary]>=3.2",
  "alembic>=1.14",
  "redis>=5.2",
  "neo4j>=6.0",
  "opentelemetry-sdk>=1.28",
  "opentelemetry-exporter-otlp-proto-grpc>=1.28",
  "opentelemetry-instrumentation-fastapi>=0.49b0",
]

[dependency-groups]
dev = [
  "pytest>=8.3",
  "pytest-asyncio>=0.24",
  "httpx>=0.28",
  "ruff>=0.8",
  "mypy>=1.13",
  "import-linter>=2.1",
  "pre-commit>=4.0",
]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/remitops"]

[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "S", "ASYNC", "RUF"]

[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S101"]

[tool.mypy]
strict = true
python_version = "3.12"
plugins = ["pydantic.mypy"]
mypy_path = "src"

[[tool.mypy.overrides]]
module = ["opentelemetry.instrumentation.*"]
ignore_missing_imports = true

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
markers = ["integration: needs the docker compose services"]
addopts = "-m 'not integration'"
```

- [ ] **Step 3: Pin Python and extend `.gitignore`**

`.python-version`:
```
3.12
```

Append to `.gitignore`:
```
.venv/
*.egg-info/
build/
```

- [ ] **Step 4: Write the failing test** `tests/unit/test_package.py`

```python
import remitops


def test_version_is_exposed() -> None:
    assert remitops.__version__ == "0.1.0"
```

Create empty `tests/__init__.py` and `tests/unit/__init__.py`.

- [ ] **Step 5: Install and run the test to see it fail**

```bash
uv sync
uv run pytest tests/unit/test_package.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops'` or `AttributeError: __version__`.

- [ ] **Step 6: Implement** `src/remitops/__init__.py`

```python
"""RemitOps: permission-scoped multi-agent incident reasoning."""

__version__ = "0.1.0"
```

- [ ] **Step 7: Run checks**

```bash
uv sync
uv run pytest -v
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```
Expected: 1 passed. Ruff and mypy report no issues.

- [ ] **Step 8: Commit**

```bash
git add pyproject.toml uv.lock .python-version .gitignore src tests
git commit -m "chore: set up Python project with uv, ruff, mypy and pytest"
```

---

### Task 2: Package skeleton and import boundaries

**Files:**
- Create: `src/remitops/{core,identity,harness,knowledge,agents,actions,audit,api,workers}/__init__.py`
- Modify: `pyproject.toml` (append import contracts)

- [ ] **Step 1: Create the sub-packages**, each `__init__.py` with exactly one docstring line:

| Package | Docstring |
|---|---|
| `core` | `"""Settings, logging, telemetry, database and Redis clients. Imports nothing else from remitops."""` |
| `identity` | `"""OIDC client, BFF sessions, CSRF and the Principal model."""` |
| `harness` | `"""Deterministic enforcement: policy engine, tool registry, middleware, guardrails, budgets."""` |
| `knowledge` | `"""Ingestion, chunking, redaction, embeddings, retrieval and caching."""` |
| `agents` | `"""LangGraph workflow, chat agent, tools, prompts and the model gateway."""` |
| `actions` | `"""Action policy glue, executor and simulator client. Never imported by agents."""` |
| `audit` | `"""Hash-chained audit writer and verifier."""` |
| `api` | `"""FastAPI application: routers, dependencies, SSE. A composition root."""` |
| `workers` | `"""Celery application and tasks. A composition root."""` |

- [ ] **Step 2: Append the import contracts to `pyproject.toml`**

```toml
[tool.importlinter]
root_package = "remitops"

[[tool.importlinter.contracts]]
name = "core is the bottom layer"
type = "forbidden"
source_modules = ["remitops.core"]
forbidden_modules = [
  "remitops.identity", "remitops.harness", "remitops.knowledge", "remitops.agents",
  "remitops.actions", "remitops.audit", "remitops.api", "remitops.workers",
]

[[tool.importlinter.contracts]]
name = "harness depends only on core and identity"
type = "forbidden"
source_modules = ["remitops.harness"]
forbidden_modules = [
  "remitops.knowledge", "remitops.agents", "remitops.actions",
  "remitops.audit", "remitops.api", "remitops.workers",
]

[[tool.importlinter.contracts]]
name = "agents can never reach actions or the composition roots"
type = "forbidden"
source_modules = ["remitops.agents"]
forbidden_modules = ["remitops.actions", "remitops.api", "remitops.workers"]
```

- [ ] **Step 3: Prove a contract fails when broken.** Temporarily add `import remitops.agents  # noqa: F401` to `src/remitops/harness/__init__.py`, then run:

```bash
uv run lint-imports
```
Expected: `Contracts: 2 kept, 1 broken.` naming "harness depends only on core and identity".

- [ ] **Step 4: Remove the temporary import and re-run**

```bash
uv run lint-imports
```
Expected: `Contracts: 3 kept, 0 broken.`

- [ ] **Step 5: Commit**

```bash
git add src pyproject.toml
git commit -m "chore: add package skeleton with enforced import boundaries"
```

---

### Task 3: Typed configuration

**Files:**
- Create: `src/remitops/core/settings.py`, `tests/unit/core/__init__.py`, `tests/unit/core/test_settings.py`, `.env.example`

- [ ] **Step 1: Write the failing tests** `tests/unit/core/test_settings.py`

```python
import os

import pytest
from pydantic import ValidationError

from remitops.core.settings import Settings

BASE_ENV = {
    "REMITOPS_DB__APP_URL": "postgresql+psycopg://app:pw@localhost:5433/remitops",
    "REMITOPS_DB__MIGRATOR_URL": "postgresql+psycopg://mig:pw@localhost:5433/remitops",
    "REMITOPS_REDIS__CORE_URL": "redis://localhost:6379/0",
    "REMITOPS_REDIS__CACHE_URL": "redis://localhost:6380/0",
    "REMITOPS_GRAPH__URI": "bolt://localhost:7687",
    "REMITOPS_GRAPH__PASSWORD": "pw-local-only",
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in list(os.environ):
        if key.startswith("REMITOPS_"):
            monkeypatch.delenv(key)
    for key, value in BASE_ENV.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


def test_loads_nested_settings_from_environment(env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.env == "local"
    assert settings.db.pool_size == 5
    assert settings.redis.cache_url.get_secret_value().endswith(":6380/0")
    assert settings.telemetry.capture_content is False


def test_missing_required_setting_fails(env: pytest.MonkeyPatch) -> None:
    env.delenv("REMITOPS_DB__APP_URL")
    with pytest.raises(ValidationError, match="app_url"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_rejects_database_url_without_psycopg_driver(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_DB__APP_URL", "postgresql://app:pw@localhost/remitops")
    with pytest.raises(ValidationError, match=r"postgresql\+psycopg://"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_rejects_non_redis_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_REDIS__CORE_URL", "http://localhost:6379")
    with pytest.raises(ValidationError, match="redis"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_rejects_non_bolt_graph_uri(env: pytest.MonkeyPatch) -> None:
    env.setenv("REMITOPS_GRAPH__URI", "http://localhost:7474")
    with pytest.raises(ValidationError, match="bolt://"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_secrets_are_not_rendered(env: pytest.MonkeyPatch) -> None:
    rendered = repr(Settings(_env_file=None))  # type: ignore[call-arg]
    assert "pw@" not in rendered
    assert "pw-local-only" not in rendered
```

Create empty `tests/unit/core/__init__.py`.

- [ ] **Step 2: Run to see it fail**

```bash
uv run pytest tests/unit/core/test_settings.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops.core.settings'`.

- [ ] **Step 3: Implement** `src/remitops/core/settings.py`

```python
"""Typed configuration. Every process builds one Settings object at start-up and fails fast."""

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseModel):
    app_url: SecretStr
    migrator_url: SecretStr
    pool_size: int = Field(default=5, ge=1, le=50)
    statement_timeout_ms: int = Field(default=15_000, ge=100)

    @field_validator("app_url", "migrator_url")
    @classmethod
    def _psycopg_driver(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("database URLs must start with postgresql+psycopg://")
        return value


class RedisSettings(BaseModel):
    core_url: SecretStr
    cache_url: SecretStr

    @field_validator("core_url", "cache_url")
    @classmethod
    def _redis_scheme(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("redis URLs must start with redis:// or rediss://")
        return value


class GraphSettings(BaseModel):
    uri: str
    user: str = "neo4j"
    password: SecretStr
    database: str = "neo4j"
    query_timeout_ms: int = Field(default=5_000, ge=100)

    @field_validator("uri")
    @classmethod
    def _bolt_scheme(cls, value: str) -> str:
        if not value.startswith(("bolt://", "bolt+s://", "neo4j://", "neo4j+s://")):
            raise ValueError("graph URI must use bolt:// or neo4j:// (with +s for TLS)")
        return value


class TelemetrySettings(BaseModel):
    enabled: bool = True
    otlp_endpoint: str = "http://localhost:4317"
    service_name: str = "remitops-api"
    capture_content: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REMITOPS_",
        env_nested_delimiter="__",
        env_file=".env",
        extra="ignore",
    )

    env: Literal["local", "ci", "demo"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    db: DatabaseSettings
    redis: RedisSettings
    graph: GraphSettings
    telemetry: TelemetrySettings = TelemetrySettings()


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
```

- [ ] **Step 4: Run tests**

```bash
uv run pytest tests/unit/core/test_settings.py -v
```
Expected: 6 passed.

- [ ] **Step 5: Write `.env.example`**

```dotenv
# Copy to .env for local development. Never commit .env.
REMITOPS_ENV=local
REMITOPS_LOG_LEVEL=INFO

# Local pgvector from infra/compose.yaml. For Supabase, use the transaction pooler (port 6543)
# for APP_URL and the session pooler for MIGRATOR_URL, both with the postgresql+psycopg:// scheme.
REMITOPS_DB__APP_URL=postgresql+psycopg://postgres:postgres@localhost:5433/remitops
REMITOPS_DB__MIGRATOR_URL=postgresql+psycopg://postgres:postgres@localhost:5433/remitops

REMITOPS_REDIS__CORE_URL=redis://localhost:6379/0
REMITOPS_REDIS__CACHE_URL=redis://localhost:6380/0

# Local Neo4j from infra/compose.yaml. For AuraDB use neo4j+s://<id>.databases.neo4j.io
REMITOPS_GRAPH__URI=bolt://localhost:7687
REMITOPS_GRAPH__USER=neo4j
REMITOPS_GRAPH__PASSWORD=change-me-local-only

REMITOPS_TELEMETRY__ENABLED=true
REMITOPS_TELEMETRY__OTLP_ENDPOINT=http://localhost:4317
REMITOPS_TELEMETRY__SERVICE_NAME=remitops-api

# Used by infra/compose.yaml only
KEYCLOAK_ADMIN_PASSWORD=change-me-local-only
KEYCLOAK_DB_PASSWORD=change-me-local-only
GRAFANA_ADMIN_PASSWORD=change-me-local-only
NEO4J_PASSWORD=change-me-local-only
```

- [ ] **Step 6: Commit**

```bash
git add src/remitops/core/settings.py tests/unit/core .env.example
git commit -m "feat(core): add typed settings with fail-fast validation"
```

---

### Task 4: JSON logging with trace correlation

**Files:**
- Create: `src/remitops/core/logging.py`, `tests/unit/core/test_logging.py`

- [ ] **Step 1: Write the failing test** `tests/unit/core/test_logging.py`

```python
import json

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider

from remitops.core.logging import configure_logging


def _last_line(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    out = capsys.readouterr().out.strip().splitlines()
    return json.loads(out[-1])  # type: ignore[no-any-return]


def test_log_line_is_json_with_trace_ids(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("unit") as span:
        structlog.get_logger().info("hello", run_id="r-1")
        expected_trace = format(span.get_span_context().trace_id, "032x")

    line = _last_line(capsys)
    assert line["event"] == "hello"
    assert line["level"] == "info"
    assert line["run_id"] == "r-1"
    assert line["trace_id"] == expected_trace
    assert "timestamp" in line


def test_log_line_outside_span_has_no_trace_id(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    structlog.get_logger().info("no-span")
    assert "trace_id" not in _last_line(capsys)


def test_level_filtering(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING")
    structlog.get_logger().info("dropped")
    assert capsys.readouterr().out == ""
```

- [ ] **Step 2: Run to see it fail**

```bash
uv run pytest tests/unit/core/test_logging.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops.core.logging'`.

- [ ] **Step 3: Implement** `src/remitops/core/logging.py`

```python
"""Structured JSON logging. Lines carry trace and span IDs when emitted inside a span."""

import logging
import sys
from typing import Any

import structlog
from opentelemetry import trace
from structlog.typing import EventDict


def _add_trace_ids(_logger: Any, _method: str, event_dict: EventDict) -> EventDict:
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    numeric_level = logging.getLevelNamesMapping()[level]
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=numeric_level, force=True)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _add_trace_ids,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
```

- [ ] **Step 4: Run tests**

```bash
uv run pytest tests/unit/core/test_logging.py -v
```
Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add src/remitops/core/logging.py tests/unit/core/test_logging.py
git commit -m "feat(core): add JSON logging with trace correlation"
```

---

### Task 5: Tracer provider

**Files:**
- Create: `src/remitops/core/telemetry.py`, `tests/unit/core/test_telemetry.py`

- [ ] **Step 1: Write the failing test** `tests/unit/core/test_telemetry.py`

```python
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from remitops.core.settings import TelemetrySettings
from remitops.core.telemetry import build_tracer_provider


def test_spans_are_exported_with_service_resource() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(
        TelemetrySettings(service_name="remitops-test"), env="ci", exporter=exporter
    )
    with provider.get_tracer("t").start_as_current_span("work"):
        pass
    provider.force_flush()

    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["work"]
    assert spans[0].resource.attributes["service.name"] == "remitops-test"
    assert spans[0].resource.attributes["deployment.environment"] == "ci"


def test_disabled_telemetry_exports_nothing() -> None:
    provider = build_tracer_provider(TelemetrySettings(enabled=False), env="ci")
    with provider.get_tracer("t").start_as_current_span("work"):
        pass
    assert provider.force_flush() is True
```

- [ ] **Step 2: Run to see it fail**

```bash
uv run pytest tests/unit/core/test_telemetry.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops.core.telemetry'`.

- [ ] **Step 3: Implement** `src/remitops/core/telemetry.py`

```python
"""OpenTelemetry tracer provider. Content capture stays off unless explicitly enabled."""

from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from remitops.core.settings import TelemetrySettings


def build_tracer_provider(
    settings: TelemetrySettings, *, env: str, exporter: SpanExporter | None = None
) -> TracerProvider:
    resource = Resource.create(
        {"service.name": settings.service_name, "deployment.environment": env}
    )
    provider = TracerProvider(resource=resource)
    if exporter is None and settings.enabled:
        exporter = OTLPSpanExporter(endpoint=settings.otlp_endpoint, insecure=True)
    if exporter is not None:
        provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider
```

- [ ] **Step 4: Run tests**

```bash
uv run pytest tests/unit/core/test_telemetry.py -v
```
Expected: 2 passed.

- [ ] **Step 5: Commit**

```bash
git add src/remitops/core/telemetry.py tests/unit/core/test_telemetry.py
git commit -m "feat(core): add OpenTelemetry tracer provider"
```

---

### Task 6: Database engine, Redis clients and readiness checks

**Files:**
- Create: `src/remitops/core/db.py`, `src/remitops/core/resources.py`, `tests/unit/core/test_db.py`

- [ ] **Step 1: Write the failing test** `tests/unit/core/test_db.py`

```python
from pydantic import SecretStr

from remitops.core.db import create_engine
from remitops.core.settings import DatabaseSettings


def test_engine_uses_app_url_and_disables_prepared_statements() -> None:
    settings = DatabaseSettings(
        app_url=SecretStr("postgresql+psycopg://app:pw@db.example:5432/remitops"),
        migrator_url=SecretStr("postgresql+psycopg://mig:pw@db.example:5432/remitops"),
        pool_size=3,
    )
    engine = create_engine(settings)
    try:
        assert engine.url.host == "db.example"
        assert engine.url.username == "app"
        assert engine.pool.size() == 3  # type: ignore[attr-defined]
        assert engine.dialect.name == "postgresql"
    finally:
        engine.sync_engine.dispose()
```

- [ ] **Step 2: Run to see it fail**

```bash
uv run pytest tests/unit/core/test_db.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops.core.db'`.

- [ ] **Step 3: Implement** `src/remitops/core/db.py`

```python
"""Async SQLAlchemy engine.

prepare_threshold=None turns off psycopg server-side prepared statements, which are not safe
behind a transaction-pooling connection pooler such as Supabase's transaction pooler. The statement
timeout is applied per transaction with SET LOCAL (Sprint 2), because poolers reject the
`options` startup parameter.
"""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from remitops.core.settings import DatabaseSettings


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    return create_async_engine(
        settings.app_url.get_secret_value(),
        pool_size=settings.pool_size,
        pool_pre_ping=True,
        connect_args={"prepare_threshold": None},
    )
```

- [ ] **Step 4: Run test**

```bash
uv run pytest tests/unit/core/test_db.py -v
```
Expected: 1 passed. Creating an engine opens no connection, so no database is needed.

- [ ] **Step 5: Implement** `src/remitops/core/resources.py` (exercised by Task 7's tests and the Task 12 integration test)

```python
"""Process-wide clients and their readiness checks."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

from neo4j import AsyncDriver, AsyncGraphDatabase
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from remitops.core.db import create_engine
from remitops.core.settings import Settings

Check = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class Resources:
    engine: AsyncEngine
    redis_core: Redis
    redis_cache: Redis
    graph: AsyncDriver

    @classmethod
    def open(cls, settings: Settings) -> "Resources":
        return cls(
            engine=create_engine(settings.db),
            redis_core=Redis.from_url(settings.redis.core_url.get_secret_value()),
            redis_cache=Redis.from_url(settings.redis.cache_url.get_secret_value()),
            graph=AsyncGraphDatabase.driver(
                settings.graph.uri,
                auth=(settings.graph.user, settings.graph.password.get_secret_value()),
            ),
        )

    async def close(self) -> None:
        await self.redis_core.aclose()
        await self.redis_cache.aclose()
        await self.graph.close()
        await self.engine.dispose()

    def checks(self) -> dict[str, Check]:
        return {
            "postgres": self._check_postgres,
            "redis_core": self._ping(self.redis_core),
            "redis_cache": self._ping(self.redis_cache),
            "neo4j": self.graph.verify_connectivity,
        }

    async def _check_postgres(self) -> None:
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    @staticmethod
    def _ping(client: Redis) -> Check:
        async def check() -> None:
            await cast(Awaitable[bool], client.ping())

        return check
```

- [ ] **Step 6: Type-check and commit**

```bash
uv run mypy src
git add src/remitops/core/db.py src/remitops/core/resources.py tests/unit/core/test_db.py
git commit -m "feat(core): add pooler-safe async engine, Redis clients and Neo4j driver"
```
Expected: mypy reports `Success: no issues found`.

---

### Task 7: API app factory with liveness and readiness

**Files:**
- Create: `src/remitops/api/health.py`, `src/remitops/api/app.py`, `tests/conftest.py`, `tests/unit/api/__init__.py`, `tests/unit/api/test_health.py`

- [ ] **Step 1: Write the shared fixture** `tests/conftest.py`. psycopg's async driver cannot use the Proactor event loop that Windows uses by default, so the tests select the selector loop on Windows (the containers run Linux and are unaffected).

```python
import asyncio
import sys

import pytest
from pydantic import SecretStr

from remitops.core.settings import (
    DatabaseSettings,
    GraphSettings,
    RedisSettings,
    Settings,
    TelemetrySettings,
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@pytest.fixture
def settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        env="ci",
        db=DatabaseSettings(
            app_url=SecretStr("postgresql+psycopg://app:pw@localhost:5433/remitops"),
            migrator_url=SecretStr("postgresql+psycopg://mig:pw@localhost:5433/remitops"),
        ),
        redis=RedisSettings(
            core_url=SecretStr("redis://localhost:6379/0"),
            cache_url=SecretStr("redis://localhost:6380/0"),
        ),
        graph=GraphSettings(uri="bolt://localhost:7687", password=SecretStr("pw-local-only")),
        telemetry=TelemetrySettings(enabled=False),
    )
```

- [ ] **Step 2: Write the failing tests** `tests/unit/api/test_health.py`

```python
import asyncio

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from remitops.api import health
from remitops.api.app import create_app
from remitops.core.settings import Settings
from remitops.core.telemetry import build_tracer_provider


async def _ok() -> None:
    return None


async def _boom() -> None:
    raise ConnectionError("down")


async def _hang() -> None:
    await asyncio.sleep(10)


def test_healthz_is_always_ok(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={"postgres": _boom})) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_ok_when_all_checks_pass(settings: Settings) -> None:
    app = create_app(settings, checks={"postgres": _ok, "redis_core": _ok})
    with TestClient(app) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"postgres": "ok", "redis_core": "ok"}}


def test_readyz_503_when_a_check_fails(settings: Settings) -> None:
    app = create_app(settings, checks={"postgres": _ok, "redis_core": _boom})
    with TestClient(app) as client:
        response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {"postgres": "ok", "redis_core": "fail"}


def test_readyz_times_out_a_hanging_check(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.05)
    with TestClient(create_app(settings, checks={"postgres": _hang})) as client:
        response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {"postgres": "fail"}


def test_readyz_is_traced_and_healthz_is_not(settings: Settings) -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(settings.telemetry, env="ci", exporter=exporter)
    app = create_app(settings, tracer_provider=provider, checks={"postgres": _ok})
    with TestClient(app) as client:
        client.get("/healthz")
        client.get("/readyz")
    provider.force_flush()
    names = {span.name for span in exporter.get_finished_spans()}
    assert "GET /readyz" in names
    assert not any("healthz" in name for name in names)


def test_no_interactive_docs_exposed(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={})) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
```

Create empty `tests/unit/api/__init__.py`.

- [ ] **Step 3: Run to see it fail**

```bash
uv run pytest tests/unit/api -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'remitops.api.app'`.

- [ ] **Step 4: Implement** `src/remitops/api/health.py`

```python
"""Liveness and readiness probes. Internal only: Traefik does not route them publicly."""

import asyncio
from collections.abc import Mapping

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from remitops.core.resources import Check

CHECK_TIMEOUT_SECONDS = 2.0

router = APIRouter()
log = structlog.get_logger()


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    checks: Mapping[str, Check] = request.app.state.checks
    results: dict[str, str] = {}

    async def run(name: str, check: Check) -> None:
        try:
            await asyncio.wait_for(check(), timeout=CHECK_TIMEOUT_SECONDS)
        except Exception as exc:
            log.warning("readiness_check_failed", check=name, error=type(exc).__name__)
            results[name] = "fail"
        else:
            results[name] = "ok"

    await asyncio.gather(*(run(name, check) for name, check in checks.items()))
    healthy = all(value == "ok" for value in results.values())
    body = {"status": "ok" if healthy else "degraded", "checks": dict(sorted(results.items()))}
    return JSONResponse(body, status_code=200 if healthy else 503)
```

- [ ] **Step 5: Implement** `src/remitops/api/app.py`

```python
"""FastAPI application factory. Run with: uvicorn --factory remitops.api.app:create_app"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider

from remitops import __version__
from remitops.api.health import router as health_router
from remitops.core.logging import configure_logging
from remitops.core.resources import Check, Resources
from remitops.core.settings import Settings, get_settings
from remitops.core.telemetry import build_tracer_provider


def create_app(
    settings: Settings | None = None,
    *,
    tracer_provider: TracerProvider | None = None,
    checks: Mapping[str, Check] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    provider = tracer_provider or build_tracer_provider(settings.telemetry, env=settings.env)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resources: Resources | None = None
        if checks is None:
            resources = Resources.open(settings)
            app.state.checks = resources.checks()
        else:
            app.state.checks = dict(checks)
        try:
            yield
        finally:
            if resources is not None:
                await resources.close()
            provider.force_flush()

    app = FastAPI(
        title="RemitOps API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/v1/openapi.json",
    )
    app.include_router(health_router)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider, excluded_urls="healthz")
    return app
```

- [ ] **Step 6: Run tests and checks**

```bash
uv run pytest -v
uv run ruff check . && uv run mypy src && uv run lint-imports
```
Expected: 19 passed. No lint, type or contract errors.

- [ ] **Step 7: Commit**

```bash
git add src/remitops/api tests/conftest.py tests/unit/api
git commit -m "feat(api): add app factory with liveness and bounded readiness checks"
```

---

### Task 8: Alembic baseline

**Files:**
- Create: `alembic.ini`, `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_baseline.py`

- [ ] **Step 1: Write `alembic.ini`**

```ini
[alembic]
script_location = migrations
file_template = %%(rev)s_%%(slug)s
prepend_sys_path = src

[loggers]
keys = root

[handlers]
keys = console

[formatters]
keys = generic

[logger_root]
level = WARNING
handlers = console

[handler_console]
class = StreamHandler
args = (sys.stderr,)
formatter = generic

[formatter_generic]
format = %(levelname)s %(name)s %(message)s
```

- [ ] **Step 2: Write `migrations/env.py`.** The URL comes from settings, never from `alembic.ini`, so no credential is ever committed.

```python
"""Alembic environment. Migrations run as the migrator role over the direct (unpooled) URL."""

from alembic import context
from sqlalchemy import create_engine, pool

from remitops.core.settings import get_settings

if context.is_offline_mode():
    raise SystemExit("Offline migrations are not supported; run against a database.")

engine = create_engine(
    get_settings().db.migrator_url.get_secret_value(), poolclass=pool.NullPool
)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=None, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()
```

- [ ] **Step 3: Write `migrations/script.py.mako`**

```mako
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""

from alembic import op

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
```

- [ ] **Step 4: Write `migrations/versions/0001_baseline.py`**

```python
"""Baseline: required extensions.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS pgcrypto")
    op.execute("DROP EXTENSION IF EXISTS vector")
```

- [ ] **Step 5: Commit** (verified against a real database in Task 12)

```bash
git add alembic.ini migrations
git commit -m "feat(db): add Alembic baseline enabling vector and pgcrypto"
```

---

### Task 9: Local platform with Docker Compose

> **Superseded during delivery.** What was built differs from this task: core services plus a one-shot `setup` (bootstrap, then migrations) in `infra/compose.yaml`; traces through the OTel Collector into **Jaeger** (not Tempo and Grafana) in the overlay `infra/compose.observability.yaml`; Keycloak, Traefik, Prometheus, Grafana and Loki moved to the stories that first use them (see the roadmap). The text below is kept as the original plan.

**Files:**
- Create: `infra/compose.yaml`, `infra/otel/collector.yaml`, `infra/tempo/tempo.yaml`, `infra/prometheus/prometheus.yaml`, `infra/grafana/provisioning/datasources/datasources.yaml`, `infra/traefik/dynamic.yaml`, `Dockerfile`, `.dockerignore`

- [ ] **Step 1: Write `infra/compose.yaml`**

```yaml
name: remitops

services:
  redis-core:
    image: redis:7.4-alpine
    command: ["redis-server", "--appendonly", "yes", "--maxmemory-policy", "noeviction"]
    ports: ["127.0.0.1:6379:6379"]
    volumes: [redis-core:/data]
    healthcheck: { test: ["CMD", "redis-cli", "ping"], interval: 5s, retries: 10 }

  redis-cache:
    image: redis:7.4-alpine
    command: ["redis-server", "--maxmemory", "256mb", "--maxmemory-policy", "allkeys-lru",
              "--save", "", "--appendonly", "no"]
    ports: ["127.0.0.1:6380:6379"]
    healthcheck: { test: ["CMD", "redis-cli", "ping"], interval: 5s, retries: 10 }

  postgres:
    image: pgvector/pgvector:pg17
    environment: { POSTGRES_PASSWORD: postgres, POSTGRES_DB: remitops }
    ports: ["127.0.0.1:5433:5432"]
    volumes: [postgres:/var/lib/postgresql/data]
    healthcheck: { test: ["CMD-SHELL", "pg_isready -U postgres"], interval: 5s, retries: 10 }

  neo4j:
    # Community edition, Cypher 25. Confirm the tag exists with `docker pull` before committing;
    # if 2026.10.0 is not published, use the newest 2026.x "-community" tag and update this line.
    image: neo4j:2026.10.0-community
    environment:
      NEO4J_AUTH: neo4j/${NEO4J_PASSWORD:?set in .env}
      NEO4J_PLUGINS: "[]"
    ports: ["127.0.0.1:7474:7474", "127.0.0.1:7687:7687"]
    volumes: [neo4j:/data]
    healthcheck:
      test: ["CMD-SHELL", "cypher-shell -u neo4j -p '${NEO4J_PASSWORD}' 'RETURN 1' >/dev/null"]
      interval: 10s
      retries: 12

  keycloak-db:
    image: postgres:17-alpine
    environment:
      POSTGRES_DB: keycloak
      POSTGRES_USER: keycloak
      POSTGRES_PASSWORD: ${KEYCLOAK_DB_PASSWORD:?set in .env}
    volumes: [keycloak-db:/var/lib/postgresql/data]
    healthcheck: { test: ["CMD-SHELL", "pg_isready -U keycloak"], interval: 5s, retries: 10 }

  keycloak:
    image: quay.io/keycloak/keycloak:26.0
    command: ["start-dev"]
    environment:
      KC_DB: postgres
      KC_DB_URL: jdbc:postgresql://keycloak-db:5432/keycloak
      KC_DB_USERNAME: keycloak
      KC_DB_PASSWORD: ${KEYCLOAK_DB_PASSWORD:?set in .env}
      KC_BOOTSTRAP_ADMIN_USERNAME: admin
      KC_BOOTSTRAP_ADMIN_PASSWORD: ${KEYCLOAK_ADMIN_PASSWORD:?set in .env}
      KC_HEALTH_ENABLED: "true"
    ports: ["127.0.0.1:8080:8080"]
    depends_on: { keycloak-db: { condition: service_healthy } }

  otel-collector:
    image: otel/opentelemetry-collector-contrib:0.114.0
    command: ["--config=/etc/otel/collector.yaml"]
    volumes: ["./otel/collector.yaml:/etc/otel/collector.yaml:ro"]
    ports: ["127.0.0.1:4317:4317", "127.0.0.1:4318:4318"]
    depends_on: [tempo, loki]

  tempo:
    image: grafana/tempo:2.6.1
    command: ["-config.file=/etc/tempo/tempo.yaml"]
    volumes: ["./tempo/tempo.yaml:/etc/tempo/tempo.yaml:ro", "tempo:/var/tempo"]

  loki:
    image: grafana/loki:3.3.0
    command: ["-config.file=/etc/loki/local-config.yaml"]

  prometheus:
    image: prom/prometheus:v3.0.1
    command: ["--config.file=/etc/prometheus/prometheus.yaml"]
    volumes: ["./prometheus/prometheus.yaml:/etc/prometheus/prometheus.yaml:ro"]

  grafana:
    image: grafana/grafana:11.3.1
    environment:
      GF_SECURITY_ADMIN_PASSWORD: ${GRAFANA_ADMIN_PASSWORD:?set in .env}
      GF_AUTH_ANONYMOUS_ENABLED: "false"
    volumes: ["./grafana/provisioning:/etc/grafana/provisioning:ro"]
    ports: ["127.0.0.1:3000:3000"]
    depends_on: [prometheus, tempo, loki]

  traefik:
    image: traefik:v3.2
    command:
      - --entrypoints.web.address=:80
      - --providers.file.filename=/etc/traefik/dynamic.yaml
    volumes: ["./traefik/dynamic.yaml:/etc/traefik/dynamic.yaml:ro"]
    ports: ["127.0.0.1:8000:80"]

  api:
    build: { context: .., dockerfile: Dockerfile }
    env_file: [../.env]
    environment:
      REMITOPS_DB__APP_URL: postgresql+psycopg://postgres:postgres@postgres:5432/remitops
      REMITOPS_DB__MIGRATOR_URL: postgresql+psycopg://postgres:postgres@postgres:5432/remitops
      REMITOPS_REDIS__CORE_URL: redis://redis-core:6379/0
      REMITOPS_REDIS__CACHE_URL: redis://redis-cache:6379/0
      REMITOPS_TELEMETRY__OTLP_ENDPOINT: http://otel-collector:4317
      REMITOPS_GRAPH__URI: bolt://neo4j:7687
    ports: ["127.0.0.1:8001:8000"]
    depends_on:
      postgres: { condition: service_healthy }
      redis-core: { condition: service_healthy }
      redis-cache: { condition: service_healthy }
      neo4j: { condition: service_healthy }
      otel-collector: { condition: service_started }

volumes:
  redis-core: {}
  postgres: {}
  keycloak-db: {}
  neo4j: {}
  tempo: {}
```

Compose reads variables from a `.env` next to the compose file by default, so every command passes `--env-file .env` to use the repository-root file. Ports bind to `127.0.0.1` only. Port 8000 is the Traefik edge; port 8001 reaches the API directly for internal probes during development.

- [ ] **Step 2: Write `infra/otel/collector.yaml`**

```yaml
receivers:
  otlp:
    protocols:
      grpc: { endpoint: 0.0.0.0:4317 }
      http: { endpoint: 0.0.0.0:4318 }

processors:
  batch: {}

exporters:
  otlp/tempo:
    endpoint: tempo:4317
    tls: { insecure: true }
  prometheus:
    endpoint: 0.0.0.0:8889
  otlphttp/loki:
    endpoint: http://loki:3100/otlp

service:
  pipelines:
    traces: { receivers: [otlp], processors: [batch], exporters: [otlp/tempo] }
    metrics: { receivers: [otlp], processors: [batch], exporters: [prometheus] }
    logs: { receivers: [otlp], processors: [batch], exporters: [otlphttp/loki] }
```

- [ ] **Step 3: Write `infra/tempo/tempo.yaml`**

```yaml
server:
  http_listen_port: 3200

distributor:
  receivers:
    otlp:
      protocols:
        grpc:
          endpoint: 0.0.0.0:4317

storage:
  trace:
    backend: local
    local: { path: /var/tempo/traces }
    wal: { path: /var/tempo/wal }
```

- [ ] **Step 4: Write `infra/prometheus/prometheus.yaml`**

```yaml
global:
  scrape_interval: 15s

scrape_configs:
  - job_name: otel-collector
    static_configs:
      - targets: ["otel-collector:8889"]
```

- [ ] **Step 5: Write `infra/grafana/provisioning/datasources/datasources.yaml`**

```yaml
apiVersion: 1
datasources:
  - { name: Prometheus, type: prometheus, uid: prometheus, url: "http://prometheus:9090", isDefault: true }
  - { name: Tempo, type: tempo, uid: tempo, url: "http://tempo:3200" }
  - { name: Loki, type: loki, uid: loki, url: "http://loki:3100" }
```

- [ ] **Step 6: Write `infra/traefik/dynamic.yaml`.** Only `/api` is routed; probes stay internal. TLS and security headers arrive in Sprint 1 (S1-2).

```yaml
http:
  routers:
    api:
      rule: "PathPrefix(`/api`)"
      entryPoints: [web]
      service: api
  services:
    api:
      loadBalancer:
        servers:
          - url: "http://api:8000"
```

- [ ] **Step 7: Write `Dockerfile`**

```dockerfile
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 10001 app
USER app
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
CMD ["uvicorn", "--factory", "remitops.api.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
```

- [ ] **Step 8: Write `.dockerignore`**

```
.git
.venv
.env
.env.*
docs
tests
infra
web
**/__pycache__
**/.mypy_cache
**/.ruff_cache
**/.pytest_cache
```

- [ ] **Step 9: Validate the compose file**

```bash
cp .env.example .env
docker compose -f infra/compose.yaml --env-file .env config --quiet
```
Expected: no output and exit code 0.

- [ ] **Step 10: Commit**

```bash
git add infra Dockerfile .dockerignore
git commit -m "chore(infra): add local platform with compose, observability stack and API image"
```

---

### Task 10: CI pipeline

**Files:**
- Create: `.github/workflows/ci.yml`

- [ ] **Step 1: Write the workflow**

```yaml
name: ci

on:
  push: { branches: [main] }
  pull_request: {}

permissions:
  contents: read

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  checks:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: pgvector/pgvector:pg17
        env: { POSTGRES_PASSWORD: postgres, POSTGRES_DB: remitops }
        ports: ["5432:5432"]
        options: >-
          --health-cmd "pg_isready -U postgres" --health-interval 5s
          --health-timeout 5s --health-retries 10
      neo4j:
        image: neo4j:2026.10.0-community
        env: { NEO4J_AUTH: neo4j/ci-password-only }
        ports: ["7687:7687"]
        options: >-
          --health-cmd "cypher-shell -u neo4j -p ci-password-only 'RETURN 1'"
          --health-interval 10s --health-timeout 10s --health-retries 12
      redis:
        image: redis:7.4-alpine
        ports: ["6379:6379"]
        options: >-
          --health-cmd "redis-cli ping" --health-interval 5s
          --health-timeout 5s --health-retries 10
    env:
      REMITOPS_ENV: ci
      REMITOPS_DB__APP_URL: postgresql+psycopg://postgres:postgres@localhost:5432/remitops
      REMITOPS_DB__MIGRATOR_URL: postgresql+psycopg://postgres:postgres@localhost:5432/remitops
      REMITOPS_REDIS__CORE_URL: redis://localhost:6379/0
      REMITOPS_REDIS__CACHE_URL: redis://localhost:6379/1
      REMITOPS_GRAPH__URI: bolt://localhost:7687
      REMITOPS_GRAPH__PASSWORD: ci-password-only
      REMITOPS_TELEMETRY__ENABLED: "false"
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v4
        with: { enable-cache: true }
      - run: uv python install 3.12
      - run: uv sync --frozen
      - name: Lint
        run: uv run ruff check .
      - name: Format
        run: uv run ruff format --check .
      - name: Types
        run: uv run mypy src
      - name: Import contracts
        run: uv run lint-imports
      - name: Unit tests
        run: uv run pytest
      - name: Integration tests
        run: uv run pytest -m integration
```

- [ ] **Step 2: Commit**

```bash
git add .github/workflows/ci.yml
git commit -m "ci: run lint, types, import contracts, unit and integration tests"
```

---

### Task 11: Pre-commit, ADRs and README

**Files:**
- Create: `.pre-commit-config.yaml`, `docs/adr/0000-template.md`, `docs/adr/0001-deterministic-enforcement.md`, `README.md`

- [ ] **Step 1: Write `.pre-commit-config.yaml`**

```yaml
repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v5.0.0
    hooks:
      - id: check-yaml
        args: [--unsafe]
      - id: end-of-file-fixer
      - id: trailing-whitespace
      - id: detect-private-key
      - id: check-added-large-files
        args: [--maxkb=1024]
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.8.4
    hooks:
      - id: ruff
      - id: ruff-format
```

```bash
uv run pre-commit install
uv run pre-commit run --all-files
```
Expected: all hooks pass, possibly after the fixers make whitespace changes; re-run until clean.

- [ ] **Step 2: Write `docs/adr/0000-template.md`**

```markdown
# ADR-NNNN: Title

- **Status:** Proposed | Accepted | Superseded by ADR-NNNN
- **Date:** YYYY-MM-DD

## Context

What forces are at play, and what problem needs a decision.

## Decision

What we decided, stated in one or two sentences, then the details.

## Consequences

What becomes easier, what becomes harder, and what we must now do.

## Alternatives considered

Each alternative and why it was not chosen.
```

- [ ] **Step 3: Write `docs/adr/0001-deterministic-enforcement.md`**

```markdown
# ADR-0001: Deterministic enforcement; LLM-as-judge only offline

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

RemitOps lets agents investigate incidents and propose remediations on behalf of people with
different permissions. Many agent systems enforce safety with prompt instructions or by asking
a second model to judge the first. A model can be manipulated by content it reads, such as an
instruction planted in a log line or a runbook, so it cannot be trusted to police itself.

## Decision

Every permission check, tool-visibility decision, guardrail and action approval is made by
deterministic code: the policy engine, middleware, Postgres row-level security and schema
validation. The model's output is treated as untrusted data that code validates. LLM-as-judge
is used only in offline evaluation, never at runtime.

## Consequences

- Controls are testable with ordinary unit and property tests, and the permission-leak suite
  can assert exact outcomes.
- Some judgements a model could make (for example, nuanced content safety) are limited to what
  rules can express. We accept this; when a rule cannot decide, the system fails closed.
- Every control needs code, tests and a metric, which costs more up front.

## Alternatives considered

- **Prompt-based guardrails:** rejected; bypassable by prompt injection.
- **Runtime LLM judge:** rejected; it shares the failure modes of the model it judges, adds
  latency and cost, and is non-deterministic, so it cannot be a hard gate.
```

- [ ] **Step 4: Write `README.md`**

```markdown
# RemitOps

Permission-scoped, multi-agent incident reasoning for IT operations.

> **LLM proposes, code decides.** Every permission, guardrail and autonomy decision in RemitOps
> is deterministic code. The model only proposes.

RemitOps is a **public reference implementation**. It runs against a clearly labelled ops
simulator, not real production systems, and it is not presented as a production deployment.

**Status:** Sprint 0 (foundation). See the [roadmap](docs/superpowers/plans/2026-12-20-roadmap.md).

## Documents

- [Product requirements](docs/PRD.md)
- [Technical design](docs/superpowers/specs/2026-12-20-remitops-design.md)
- [Architecture diagrams](docs/architecture/README.md)
- [Architecture decision records](docs/adr/)

## Quick start

Requirements: Docker Desktop, [uv](https://docs.astral.sh/uv/), Git.

    cp .env.example .env            # then set the local-only passwords
    uv sync
    docker compose -f infra/compose.yaml --env-file .env up -d --build
    uv run alembic upgrade head
    curl http://127.0.0.1:8001/readyz

Grafana: http://127.0.0.1:3000 (user `admin`, password from `.env`).

## Development

    uv run pytest                   # unit tests
    uv run pytest -m integration    # needs the compose services
    uv run ruff check . && uv run mypy src && uv run lint-imports

## Licence

MIT. Third-party content is attributed in `SOURCES.md` (added in Sprint 2).
```

- [ ] **Step 5: Commit**

```bash
git add .pre-commit-config.yaml docs/adr README.md
git commit -m "docs: add pre-commit hooks, ADR template, ADR-0001 and README"
```

---

### Task 12: Integration tests against real services

**Files:**
- Create: `tests/integration/__init__.py`, `tests/integration/test_platform.py`

- [ ] **Step 1: Write the tests** `tests/integration/test_platform.py`

```python
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from remitops.api.app import create_app
from remitops.core.settings import get_settings

pytestmark = pytest.mark.integration


def test_migrations_enable_required_extensions() -> None:
    command.upgrade(Config("alembic.ini"), "head")
    engine = create_engine(get_settings().db.migrator_url.get_secret_value())
    try:
        with engine.connect() as connection:
            names = set(
                connection.execute(
                    text("SELECT extname FROM pg_extension WHERE extname IN ('vector','pgcrypto')")
                ).scalars()
            )
    finally:
        engine.dispose()
    assert names == {"vector", "pgcrypto"}


def test_readyz_against_real_services() -> None:
    with TestClient(create_app(get_settings())) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["checks"] == {
        "neo4j": "ok",
        "postgres": "ok",
        "redis_cache": "ok",
        "redis_core": "ok",
    }
```

Create empty `tests/integration/__init__.py`.

- [ ] **Step 2: Run against the local platform**

```bash
docker compose -f infra/compose.yaml --env-file .env up -d postgres redis-core redis-cache neo4j
uv run pytest -m integration -v
```
Expected: 2 passed (with `.env` copied from `.env.example`).

- [ ] **Step 3: Commit**

```bash
git add tests/integration
git commit -m "test: add integration tests for migrations and readiness"
```

---

### Task 13: Sprint exit verification

- [ ] **Step 1: Start the whole platform**

```bash
docker compose -f infra/compose.yaml --env-file .env up -d --build
docker compose -f infra/compose.yaml --env-file .env ps
```
Expected: every service `running`; services with health checks show `healthy`.

- [ ] **Step 2: Hit the readiness probe**

```bash
curl -s http://127.0.0.1:8001/readyz
```
Expected: `{"status":"ok","checks":{"neo4j":"ok","postgres":"ok","redis_cache":"ok","redis_core":"ok"}}`

- [ ] **Step 3: Check the edge does not expose probes**

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/readyz
```
Expected: `404`.

- [ ] **Step 4: Find the trace in Grafana.** Open http://127.0.0.1:3000 → Explore → Tempo → Search, service name `remitops-api`. Expected: a `GET /readyz` trace from the last minute.

- [ ] **Step 5: Push the branch and confirm CI is green**

```bash
git push -u origin sprint-0-foundation
```
Expected: the `ci` workflow passes on GitHub.

- [ ] **Step 6: Review gate.** Walk through the code with the owner: settings, logging, telemetry, health, import contracts, compose and CI. Merge to `main` only after approval.
