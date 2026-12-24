"""Structured JSON logging for every RemitOps process.

Every line is one JSON object. Lines written inside an OpenTelemetry span carry its trace and
span IDs, so a log line links to its trace. Logs from the standard library (uvicorn, SQLAlchemy,
Celery) go through the same pipeline. Redaction runs last, after tracebacks are formatted, so
secrets are never written, whoever logged them.
"""

import hashlib
import logging
import re
import sys
from collections.abc import Mapping
from typing import Any

import structlog
from opentelemetry import trace
from pydantic import SecretBytes, SecretStr
from structlog.typing import EventDict, Processor, WrappedLogger

REDACTED = "[REDACTED]"

# A key is sensitive when, lower-cased with "-" read as "_", it ends with one of these words.
# Matching the end keeps "access_token" and "client_secret" while sparing "token_count".
_SENSITIVE_KEY = re.compile(
    r"(password|passwd|passphrase|secret|api_?key|authorization|cookie|credentials?"
    r"|private_?key|token|dsn)$"
)

# scheme://user:password@host  ->  scheme://user:***@host
_URL_CREDENTIALS = re.compile(r"(?P<head>\b[a-z][a-z0-9+.-]*://[^:/@\s]*:)[^@\s/]+(?=@)")

# Libraries that install their own handlers and stop propagation. Their lines must still reach
# the root handler, or they bypass JSON formatting, redaction and trace IDs.
_SELF_CONFIGURED_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

# Libraries that log every call they make, and the least a line needs to be written. httpx2 logs
# one INFO line per request: 457 for one ingestion of the three sources, burying the lines that
# matter. Under DEBUG they are written all the same.
_NOISY_LOGGERS = {"httpx2": logging.WARNING}


def _drop_query_string(record: logging.LogRecord) -> bool:
    """Filter for uvicorn's access log: log the path only. Never rejects a line.

    Query strings carry authorization codes during a login, and whatever users search for.
    uvicorn's arguments are (client, method, path with query string, HTTP version, status).
    """
    if isinstance(record.args, tuple) and len(record.args) == 5:
        client, method, target, version, status = record.args
        record.args = (client, method, str(target).partition("?")[0], version, status)
    return True


def _is_sensitive(key: object) -> bool:
    return isinstance(key, str) and bool(_SENSITIVE_KEY.search(key.lower().replace("-", "_")))


def _redact(value: Any) -> Any:
    """Mask secrets in a value, searching nested mappings and sequences."""
    if isinstance(value, SecretStr | SecretBytes):
        return REDACTED
    if isinstance(value, str):
        return _URL_CREDENTIALS.sub(r"\g<head>***", value)
    if isinstance(value, Mapping):
        return {k: REDACTED if _is_sensitive(k) else _redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact(item) for item in value]
    return value


def redact_secrets(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """structlog processor: mask sensitive keys, secret values and credentials in URLs."""
    redacted: EventDict = _redact(event_dict)
    return redacted


def hash_subject(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """structlog processor: replace a user's ID with the first 16 hex digits of its SHA-256.

    The audit log holds the ID itself. Logs travel further, so they only allow following one
    user's lines, or finding them by hashing a known ID the same way.
    """
    subject = event_dict.pop("subject", None)
    if isinstance(subject, str):
        event_dict["subject_hash"] = hashlib.sha256(subject.encode()).hexdigest()[:16]
    return event_dict


def add_trace_ids(_logger: WrappedLogger, _method: str, event_dict: EventDict) -> EventDict:
    """structlog processor: add the current span's IDs, in the hex format Tempo uses."""
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    """Send all logs, ours and the standard library's, to stdout as redacted JSON lines."""
    numeric_level = logging.getLevelNamesMapping()[level]

    # Run for every line, whether it came from structlog or from the standard library.
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        add_trace_ids,
    ]

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        # Not cached, so configure_logging can be called again (tests, worker start-up).
        cache_logger_on_first_use=False,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            hash_subject,
            redact_secrets,  # after format_exc_info, so tracebacks are redacted too
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(numeric_level)

    for name in _SELF_CONFIGURED_LOGGERS:
        library_logger = logging.getLogger(name)
        library_logger.handlers.clear()
        library_logger.propagate = True
    # Adding the same filter again does nothing, so this function can be called repeatedly.
    logging.getLogger("uvicorn.access").addFilter(_drop_query_string)

    # Set on every call, so the last configuration decides; NOTSET follows the root's level.
    for name, least in _NOISY_LOGGERS.items():
        logging.getLogger(name).setLevel(least if numeric_level > logging.DEBUG else logging.NOTSET)
