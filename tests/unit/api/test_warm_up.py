"""Warm-up: every store is connected once at startup, in parallel, bounded, and never fatally."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from remitops.api import health
from remitops.api.app import create_app
from remitops.core.settings import Settings


async def down() -> None:
    raise ConnectionError("cannot reach secret-host.internal:5432")


async def hang() -> None:
    await asyncio.sleep(10)


def test_every_check_runs_once_at_startup(settings: Settings) -> None:
    calls: list[str] = []

    async def postgres() -> None:
        calls.append("postgres")

    async def redis_core() -> None:
        calls.append("redis_core")

    app = create_app(settings, checks={"postgres": postgres, "redis_core": redis_core})
    with TestClient(app):  # startup only: no request is made
        assert sorted(calls) == ["postgres", "redis_core"]


def test_a_failing_store_does_not_stop_startup(settings: Settings) -> None:
    with TestClient(create_app(settings, checks={"postgres": down})) as client:
        assert client.get("/healthz").status_code == 200


def test_a_hanging_store_is_cut_off_at_the_limit(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "WARM_UP_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()
    with TestClient(create_app(settings, checks={"postgres": hang})) as client:
        assert time.monotonic() - started < 2
        assert client.get("/healthz").status_code == 200


def test_warm_up_failures_are_logged_by_type_only(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    with TestClient(create_app(settings, checks={"postgres": down})):
        pass

    output = capsys.readouterr().out
    assert '"event": "warm_up_failed"' in output
    assert '"error": "ConnectionError"' in output
    assert "secret-host" not in output
