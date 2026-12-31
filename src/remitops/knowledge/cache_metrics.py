"""The caches' counters (S2-13b), exported through OpenTelemetry (core/telemetry.py).

| Counter | Labels |
|---|---|
| remitops.retrieval_cache.lookups | result: hit, miss, unavailable |
| remitops.retrieval_cache.dropped_chunks | none: chunks a hit named that its reload left out |
| remitops.embedding_cache.texts | purpose: document, query; result: cached, sent |
| remitops.cache.unavailable | cache: retrieval, embedding; operation: get, set |

Every label value is one of a fixed set, checked here: a value outside its set raises ValueError
and nothing is counted. So no label can ever hold a person, a question, a path or a chunk ID, and
the number of series stays fixed whatever is searched.

The counters are made at import from the global meter. Until a process registers a provider
(start_metrics), and in any process with telemetry off, they count nothing.
"""

from collections.abc import Collection
from typing import Literal

from opentelemetry import metrics

LOOKUPS = "remitops.retrieval_cache.lookups"
DROPPED = "remitops.retrieval_cache.dropped_chunks"
TEXTS = "remitops.embedding_cache.texts"
UNAVAILABLE = "remitops.cache.unavailable"

type Lookup = Literal["hit", "miss", "unavailable"]
type TextPurpose = Literal["document", "query"]
type CacheName = Literal["retrieval", "embedding"]
type Operation = Literal["get", "set"]

_LOOKUPS: frozenset[str] = frozenset({"hit", "miss", "unavailable"})
_PURPOSES: frozenset[str] = frozenset({"document", "query"})
_CACHES: frozenset[str] = frozenset({"retrieval", "embedding"})
_OPERATIONS: frozenset[str] = frozenset({"get", "set"})

_meter = metrics.get_meter("remitops.knowledge")
_lookups = _meter.create_counter(
    LOOKUPS, unit="{lookup}", description="Retrieval-cache lookups, by result"
)
_dropped = _meter.create_counter(
    DROPPED,
    unit="{chunk}",
    description="Chunks a retrieval-cache hit named that the reload did not return",
)
_texts = _meter.create_counter(
    TEXTS, unit="{text}", description="Texts asked of the embedding cache, cached or sent"
)
_unavailable = _meter.create_counter(
    UNAVAILABLE, unit="{failure}", description="Cache reads and writes that failed"
)


def count_lookup(result: Lookup) -> None:
    _lookups.add(1, {"result": _checked("result", result, _LOOKUPS)})


def count_dropped(chunks: int) -> None:
    if chunks < 0:
        raise ValueError("a number of dropped chunks cannot be negative")
    if chunks:
        _dropped.add(chunks)


def count_texts(purpose: TextPurpose, *, cached: int, sent: int) -> None:
    checked = _checked("purpose", purpose, _PURPOSES)
    if cached < 0 or sent < 0:
        raise ValueError("a number of texts cannot be negative")
    if cached:
        _texts.add(cached, {"purpose": checked, "result": "cached"})
    if sent:
        _texts.add(sent, {"purpose": checked, "result": "sent"})


def count_unavailable(cache: CacheName, operation: Operation) -> None:
    _unavailable.add(
        1,
        {
            "cache": _checked("cache", cache, _CACHES),
            "operation": _checked("operation", operation, _OPERATIONS),
        },
    )


def _checked(label: str, value: str, allowed: Collection[str]) -> str:
    if value not in allowed:
        # The value itself is left out: it is not one of ours, so it may be anything.
        raise ValueError(f"not a label value for {label}")
    return value
