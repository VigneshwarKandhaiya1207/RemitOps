"""Liveness and readiness probes.

/healthz answers "is the process alive?" and touches no dependency, so a store outage never makes
an orchestrator restart healthy processes. /readyz answers "can it serve traffic?" by running
every readiness check in parallel, each bounded in time. Responses name a failed check but never
say why: error messages can contain host names and ports. The reason is logged instead.
"""

import asyncio
from collections.abc import Mapping

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from remitops.core.resources import Check

CHECK_TIMEOUT_SECONDS = 2.0

router = APIRouter()
log = structlog.get_logger(__name__)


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
        except Exception as error:
            # The type is enough to diagnose; the message may hold connection details.
            log.warning("readiness_check_failed", check=name, error=type(error).__name__)
            results[name] = "fail"
        else:
            results[name] = "ok"

    await asyncio.gather(*(run(name, check) for name, check in checks.items()))

    healthy = all(result == "ok" for result in results.values())
    body = {"status": "ok" if healthy else "degraded", "checks": dict(sorted(results.items()))}
    return JSONResponse(body, status_code=200 if healthy else 503)
