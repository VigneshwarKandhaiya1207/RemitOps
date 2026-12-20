"""FastAPI application factory, the composition root of the API process.

Run locally:   uvicorn --factory remitops.api.app:create_app
On Windows add --loop asyncio:SelectorEventLoop (async psycopg cannot use the Proactor loop).

No interactive docs and no OpenAPI schema are served: every API sits behind authentication, and
an unauthenticated schema would map the whole surface for an attacker.
"""

from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider

from remitops import __version__
from remitops.api.health import router as health_router
from remitops.api.health import warm_up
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
    """Build the API.

    Tests pass settings, a tracer provider and stub readiness checks. In production all three are
    omitted: settings come from the environment, the provider is built here, and the checks come
    from real clients opened at startup.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    owns_provider = tracer_provider is None
    provider = tracer_provider or build_tracer_provider(settings.telemetry, env=settings.env)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        resources: Resources | None = None
        if checks is None:
            resources = Resources.open(settings)
            app.state.checks = resources.checks()
        else:
            app.state.checks = dict(checks)
        try:
            # Open and pool a connection to every store before serving; never fails startup.
            await warm_up(app.state.checks)
            yield
        finally:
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
    app.include_router(health_router)
    # Liveness is polled every few seconds; tracing it would bury real traffic.
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider, excluded_urls="healthz")
    return app
