"""Request metrics: what an HTTP server metric's labels may say about the URL it served (S2-13b).

The FastAPI instrumentation counts requests through the process's meter provider. Its target
label is the matched route's template, or absent: never the raw path, never the query string,
which carries the authorization code and the state during a login.
"""

from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from remitops.api.app import create_app
from remitops.core.settings import Settings
from tests.metrics import Readings

MARKERS = ("c0de-value", "st4te-value", "s3cret-path")


async def ok() -> None:
    return None


def test_http_metric_labels_hold_the_route_but_no_query_string_or_raw_path(
    settings: Settings, metric_reader: InMemoryMetricReader
) -> None:
    app = create_app(settings, checks={"postgres": ok})
    with TestClient(app) as client:
        assert client.get("/readyz?code=c0de-value&state=st4te-value").status_code == 200
        assert client.get("/no-such/s3cret-path?code=c0de-value").status_code == 404

    points = [
        (name, attributes)
        for name, attributes, _ in Readings(metric_reader).all()
        if name.startswith("http.server.")
    ]
    assert any(attributes.get("http.target") == "/readyz" for _, attributes in points)
    # The unmatched path is counted, with no target at all.
    assert any(
        attributes.get("http.status_code") == 404 and "http.target" not in attributes
        for _, attributes in points
    )
    for name, attributes in points:
        for value in attributes.values():
            assert not any(marker in str(value) for marker in MARKERS), (name, value)
