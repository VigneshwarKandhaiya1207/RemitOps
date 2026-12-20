"""Smoke tests against the running platform, over HTTP, as an operator would see it.

They test what the integration tests cannot: the built image, Compose's wiring, the one-shot
setup and the trace path from the API through the Collector to Jaeger.

Skipped unless REMITOPS_PLATFORM_URL is set to the API (for example http://127.0.0.1:8001). The
trace tests also need REMITOPS_JAEGER_URL (for example http://127.0.0.1:16686), so they run only
with the observability overlay.
"""

import json
import os
import secrets
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.platform

SERVICE_NAME = "remitops-api"
# The API exports spans in batches (every few seconds), and the Collector batches again.
TRACE_WAIT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 1.0


def _url_from_env(name: str) -> str:
    url = os.environ.get(name)
    if not url:
        pytest.skip(f"set {name} to run the platform smoke tests")
    if urlsplit(url).scheme not in {"http", "https"}:
        pytest.fail(f"{name} must be an http(s) URL")
    return url.rstrip("/")


@pytest.fixture(scope="module")
def api_url() -> str:
    return _url_from_env("REMITOPS_PLATFORM_URL")


@pytest.fixture(scope="module")
def jaeger_url() -> str:
    return _url_from_env("REMITOPS_JAEGER_URL")


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    """GET a URL and return the status and the JSON body (None when an error has no JSON)."""
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 - scheme checked
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, None


def _new_trace() -> tuple[str, dict[str, str]]:
    """A fresh trace ID, and the W3C traceparent header that makes the API use it."""
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    return trace_id, {"traceparent": f"00-{trace_id}-{span_id}-01"}


def _spans(trace: Any) -> list[tuple[str, str]]:
    """(service name, span name) for every span in a Jaeger v3 (OTLP JSON) trace."""
    found = []
    for resource_spans in trace["result"]["resourceSpans"]:
        attributes = resource_spans["resource"]["attributes"]
        service = next(a["value"]["stringValue"] for a in attributes if a["key"] == "service.name")
        for scope_spans in resource_spans["scopeSpans"]:
            found += [(service, span["name"]) for span in scope_spans["spans"]]
    return found


def _wait_for_trace(jaeger_url: str, trace_id: str) -> Any:
    deadline = time.monotonic() + TRACE_WAIT_SECONDS
    while time.monotonic() < deadline:
        status, body = _get(f"{jaeger_url}/api/v3/traces/{trace_id}")
        if status == 200 and body and body.get("result", {}).get("resourceSpans"):
            return body
        time.sleep(POLL_INTERVAL_SECONDS)
    pytest.fail(f"trace {trace_id} did not reach Jaeger within {TRACE_WAIT_SECONDS:.0f}s")


def test_healthz_is_ok(api_url: str) -> None:
    assert _get(f"{api_url}/healthz") == (200, {"status": "ok"})


def test_readyz_reports_every_dependency_ok(api_url: str) -> None:
    status, body = _get(f"{api_url}/readyz")

    assert status == 200
    assert body == {
        "status": "ok",
        "checks": {"neo4j": "ok", "postgres": "ok", "redis_cache": "ok", "redis_core": "ok"},
    }


def test_readyz_trace_reaches_jaeger(api_url: str, jaeger_url: str) -> None:
    trace_id, headers = _new_trace()
    assert _get(f"{api_url}/readyz", headers)[0] == 200

    spans = _spans(_wait_for_trace(jaeger_url, trace_id))

    assert (SERVICE_NAME, "GET /readyz") in spans
    assert {service for service, _ in spans} == {SERVICE_NAME}


def test_healthz_is_never_traced(api_url: str, jaeger_url: str) -> None:
    healthz_trace, healthz_headers = _new_trace()
    readyz_trace, readyz_headers = _new_trace()
    assert _get(f"{api_url}/healthz", healthz_headers)[0] == 200
    assert _get(f"{api_url}/readyz", readyz_headers)[0] == 200

    # Spans leave in order: once the later /readyz trace has arrived, a /healthz span would have.
    _wait_for_trace(jaeger_url, readyz_trace)

    status, body = _get(f"{jaeger_url}/api/v3/traces/{healthz_trace}")
    assert status == 404 or not (body or {}).get("result", {}).get("resourceSpans")
