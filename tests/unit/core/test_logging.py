"""Structured logging: one JSON object per line, trace correlation, and secrets never written."""

import hashlib
import json
import logging
import sys
from typing import Any

import pytest
import structlog
from opentelemetry.sdk.trace import TracerProvider
from pydantic import SecretStr

from remitops.core.logging import configure_logging


def last_line(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """Parse the last line written to stdout. Fails if it is not a JSON object."""
    lines = capsys.readouterr().out.strip().splitlines()
    parsed: dict[str, Any] = json.loads(lines[-1])
    return parsed


def test_log_line_is_json_with_trace_ids(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("unit") as span:
        structlog.get_logger().info("hello", run_id="r-1")
        context = span.get_span_context()

    line = last_line(capsys)
    assert line["event"] == "hello"
    assert line["level"] == "info"
    assert line["run_id"] == "r-1"
    assert line["trace_id"] == format(context.trace_id, "032x")
    assert line["span_id"] == format(context.span_id, "016x")
    assert "timestamp" in line


def test_log_line_outside_span_has_no_trace_id(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    structlog.get_logger().info("no-span")
    assert "trace_id" not in last_line(capsys)


def test_level_filtering(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING")
    structlog.get_logger().info("dropped")
    logging.getLogger("third.party").info("dropped too")
    assert capsys.readouterr().out == ""


def test_standard_library_logs_are_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    logging.getLogger("uvicorn.error").warning("server %s", "starting")

    line = last_line(capsys)
    assert line["event"] == "server starting"
    assert line["level"] == "warning"
    assert line["logger"] == "uvicorn.error"


@pytest.mark.parametrize("name", ["uvicorn", "uvicorn.error", "uvicorn.access"])
def test_uvicorn_loggers_are_routed_through_the_pipeline(
    capsys: pytest.CaptureFixture[str], name: str
) -> None:
    # What uvicorn's default log config does at startup, before our app factory runs.
    uvicorn_logger = logging.getLogger(name)
    uvicorn_logger.handlers = [logging.StreamHandler(sys.stderr)]
    uvicorn_logger.propagate = False

    configure_logging("INFO")
    uvicorn_logger.info("Started server process")

    line = last_line(capsys)
    assert line["event"] == "Started server process"
    assert line["logger"] == name


def test_sensitive_keys_are_redacted_at_any_depth(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    structlog.get_logger().info(
        "request",
        password="p4ss",
        headers={"Authorization": "Bearer t0ken", "Accept": "application/json"},
        clients=[{"api_key": "k3y"}],
    )

    line = last_line(capsys)
    assert line["password"] == "[REDACTED]"
    assert line["headers"]["Authorization"] == "[REDACTED]"
    assert line["headers"]["Accept"] == "application/json"
    assert line["clients"][0]["api_key"] == "[REDACTED]"


def test_credentials_in_urls_are_masked(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    structlog.get_logger().info("connecting", target="postgresql+psycopg://app:s3cret@db:6543/x")

    line = last_line(capsys)
    assert "s3cret" not in json.dumps(line)
    assert line["target"] == "postgresql+psycopg://app:***@db:6543/x"


def test_secret_values_are_never_rendered(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    # The key is deliberately not sensitive-looking: this proves SecretStr itself stays masked.
    structlog.get_logger().info("settings", graph=SecretStr("n30j"))
    assert "n30j" not in capsys.readouterr().out


def test_exception_tracebacks_are_redacted(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    try:
        raise ConnectionError("cannot reach redis://default:r3dis@cache:6379/0")
    except ConnectionError:
        structlog.get_logger().exception("startup failed")

    line = last_line(capsys)
    assert "ConnectionError" in line["exception"]
    assert "r3dis" not in json.dumps(line)


def test_access_log_lines_have_no_query_string(capsys: pytest.CaptureFixture[str]) -> None:
    # The login callback carries an authorization code and the state in its query string.
    configure_logging("INFO")
    # Exactly how uvicorn logs a request.
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "172.18.0.5:51000",
        "GET",
        "/auth/callback?code=c0de-value&state=st4te-value",
        "1.1",
        303,
    )

    line = last_line(capsys)
    assert line["event"] == '172.18.0.5:51000 - "GET /auth/callback HTTP/1.1" 303'
    assert "c0de-value" not in json.dumps(line)


def test_access_log_lines_without_a_query_string_are_unchanged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "172.18.0.5:51000", "GET", "/readyz", "1.1", 200
    )

    assert last_line(capsys)["event"] == '172.18.0.5:51000 - "GET /readyz HTTP/1.1" 200'


def test_a_user_id_is_logged_only_as_a_hash(capsys: pytest.CaptureFixture[str]) -> None:
    # The audit log holds the ID itself. To find someone's lines, hash their ID the same way.
    configure_logging("INFO")
    structlog.get_logger().warning("change refused", subject="0b6f4c1e-user-1")

    line = last_line(capsys)
    assert "subject" not in line
    assert line["subject_hash"] == hashlib.sha256(b"0b6f4c1e-user-1").hexdigest()[:16]
    assert "0b6f4c1e-user-1" not in json.dumps(line)


def test_a_line_without_a_user_gets_no_hash(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    structlog.get_logger().info("started", subject=None)

    line = last_line(capsys)
    assert line.get("subject") is None
    assert "subject_hash" not in line


# --- Libraries that log every request ----------------------------------------------------------

REQUEST_LINE = 'HTTP Request: GET https://raw.githubusercontent.com/o/r/c/a.md "HTTP/1.1 200 OK"'


def test_each_outgoing_request_is_not_logged(capsys: pytest.CaptureFixture[str]) -> None:
    # httpx2 writes one line per request: 457 for one ingestion of the three sources.
    configure_logging("INFO")
    logging.getLogger("httpx2").info(REQUEST_LINE)

    assert capsys.readouterr().out == ""


def test_a_warning_from_the_http_client_is_still_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    logging.getLogger("httpx2").warning("connection pool is full")

    line = last_line(capsys)
    assert (line["event"], line["level"], line["logger"]) == (
        "connection pool is full",
        "warning",
        "httpx2",
    )


def test_every_request_is_logged_when_debugging(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG")
    logging.getLogger("httpx2").info(REQUEST_LINE)

    assert last_line(capsys)["event"] == REQUEST_LINE


def test_configuring_again_quietens_the_requests_again(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A worker or a test may configure logging more than once; the last call decides.
    configure_logging("DEBUG")
    configure_logging("INFO")
    logging.getLogger("httpx2").info(REQUEST_LINE)

    assert capsys.readouterr().out == ""
