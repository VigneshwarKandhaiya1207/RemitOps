"""Liveness and readiness probes, their tracing, and what the API never exposes."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from remitops.api import health
from remitops.api.app import create_app
from remitops.core.settings import Settings
from remitops.core.telemetry import build_tracer_provider


async def ok() -> None:
    return None


async def down() -> None:
    raise ConnectionError("cannot reach secret-host.internal:5432")


async def hang() -> None:
    await asyncio.sleep(10)


def test_healthz_is_ok_even_when_a_dependency_is_down(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={"postgres": down})) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_is_ok_when_every_check_passes(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={"postgres": ok, "redis_core": ok})) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"postgres": "ok", "redis_core": "ok"}}


def test_readyz_is_503_naming_the_failed_check_without_details(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={"postgres": ok, "redis_core": down})) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "checks": {"postgres": "ok", "redis_core": "fail"},
    }
    # Exception messages can name hosts and ports; the response must not.
    assert "secret-host" not in response.text


def test_readyz_times_out_a_hanging_check(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(health, "WARM_UP_TIMEOUT_SECONDS", 0.05)  # startup runs the check too
    with TestClient(create_app(settings, checks={"postgres": hang})) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"] == {"postgres": "fail"}


def test_readyz_is_traced_and_healthz_is_not(settings: Settings) -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(
        settings.telemetry.model_copy(update={"enabled": True}), env="ci", exporter=exporter
    )
    with TestClient(create_app(settings, tracer_provider=provider, checks={"postgres": ok})) as c:
        c.get("/healthz")
        c.get("/readyz")
    provider.force_flush()

    names = {span.name for span in exporter.get_finished_spans()}
    assert "GET /readyz" in names
    assert not any("healthz" in name for name in names)


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/api/v1/openapi.json"])
def test_no_unauthenticated_docs_or_schema(settings: Settings, path: str) -> None:
    with TestClient(create_app(settings, checks={})) as client:
        assert client.get(path).status_code == 404
