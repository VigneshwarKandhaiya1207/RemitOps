"""FastAPI application factory, the composition root of the API process.

Run locally:   uvicorn --factory remitops.api.app:create_app
On Windows add --loop asyncio:SelectorEventLoop (async psycopg cannot use the Proactor loop).

No interactive docs and no OpenAPI schema are served: every API sits behind authentication, and
an unauthenticated schema would map the whole surface for an attacker.
"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager

import httpx2
import structlog
from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider

from remitops import __version__
from remitops.api.auth import Auth
from remitops.api.auth import router as auth_router
from remitops.api.health import router as health_router
from remitops.api.health import warm_up
from remitops.api.logout import router as logout_router
from remitops.api.permissions import check_declared
from remitops.api.session import SessionCookieMiddleware
from remitops.api.v1 import RunbookSearch
from remitops.api.v1 import router as v1_router
from remitops.api.verify import router as verify_router
from remitops.audit.log import AuditTrail, DatabaseAuditTrail
from remitops.core.logging import configure_logging
from remitops.core.resources import Check, Resources
from remitops.core.settings import Settings, get_settings
from remitops.core.telemetry import build_tracer_provider, drop_query_string
from remitops.harness.policy_file import load_policy
from remitops.harness.redaction import load_redactor
from remitops.knowledge.searcher import QueryProviders, Searcher

log = structlog.get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    tracer_provider: TracerProvider | None = None,
    checks: Mapping[str, Check] | None = None,
    auth: Auth | None = None,
    audit: AuditTrail | None = None,
    searcher: RunbookSearch | None = None,
) -> FastAPI:
    """Build the API.

    Tests pass settings, a tracer provider, stub readiness checks, their own sign-in parts, audit
    trail and search. In production all six are omitted: settings come from the environment, the
    provider is built here, and the rest comes from real clients opened at startup.
    """
    settings = settings or get_settings()
    if checks is None:
        # Fail now, naming the variable, rather than at the first login.
        settings.require_session()
        settings.require_oidc()
    # An invalid policy stops the start: not running is safer than running with other rules.
    policy = load_policy(settings.policy_path)
    configure_logging(settings.log_level)
    owns_provider = tracer_provider is None
    provider = tracer_provider or build_tracer_provider(settings.telemetry, env=settings.env)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        resources: Resources | None = None
        http: httpx2.AsyncClient | None = None
        if settings.embeddings.provider == "openai" and settings.embeddings.openai_api_key is None:
            # The API still starts, as the bulk worker does; every search fails until it is set.
            log.warning(
                "embedding key not set",
                variable="REMITOPS_EMBEDDINGS__OPENAI_API_KEY",
                effect="runbook search answers 503",
            )
        if checks is None:
            resources = Resources.open(settings)
            app.state.checks = resources.checks()
            http = httpx2.AsyncClient()  # calls to Keycloak; each sets its own timeout
            app.state.audit = audit or DatabaseAuditTrail(resources.engine)
            app.state.auth = auth or Auth.open(
                settings, resources.redis_core, http, app.state.audit
            )
            app.state.searcher = searcher or Searcher(
                engine=resources.engine,  # remitops_app: every row under row-level security
                provider_for=QueryProviders(settings.embeddings, http),
                provider_kind=settings.embeddings.provider,
                redactor=load_redactor(settings.redaction_path),
                settings=settings.retrieval,
            )
        else:
            app.state.checks = dict(checks)
        try:
            # Open and pool a connection to every store before serving; never fails startup.
            await warm_up(app.state.checks)
            yield
        finally:
            if http is not None:
                await http.aclose()
            if resources is not None:
                await resources.close()
            if owns_provider:
                provider.shutdown()  # flushes the last batch of spans

    app = FastAPI(
        title="RemitOps API",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.auth = auth
    app.state.audit = audit  # None until start-up opens the database, unless a test passes one
    app.state.searcher = searcher  # likewise
    app.state.policy = policy
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(logout_router)
    app.include_router(verify_router)
    app.include_router(v1_router)
    check_declared(app.routes)
    app.add_middleware(SessionCookieMiddleware)
    # Liveness is polled every few seconds; tracing it would bury real traffic.
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls="healthz",
        server_request_hook=drop_query_string,
    )
    return app
