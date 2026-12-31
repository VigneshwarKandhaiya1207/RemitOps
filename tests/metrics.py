"""Reading the process's metrics in tests, through the real OpenTelemetry SDK (S2-13b).

OpenTelemetry has one global meter provider per process, and it can be set once. The session
fixture `metric_reader` (tests/conftest.py) sets it, with an in-memory reader; the application
sets one only when telemetry is on, which it never is in tests. Counters are cumulative and never
reset, so a test reads how much each moved since it started.
"""

from typing import Any

from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    InMemoryMetricReader,
    NumberDataPoint,
)

Point = tuple[str, dict[str, Any], float]


def points(reader: InMemoryMetricReader) -> list[Point]:
    """Every data point: its name, its attributes and its value.

    A counter's value is its count. A histogram's is how many values it recorded: its points
    carry labels too (the HTTP server's route is only on its histograms), so they are read.
    """
    data = reader.get_metrics_data()
    found: list[Point] = []
    for resource in data.resource_metrics if data is not None else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    if isinstance(point, NumberDataPoint):
                        found.append((metric.name, dict(point.attributes or {}), point.value))
                    elif isinstance(point, HistogramDataPoint):
                        found.append((metric.name, dict(point.attributes or {}), point.count))
    return found


class Readings:
    """How much each counter moved since this was made."""

    def __init__(self, reader: InMemoryMetricReader) -> None:
        self.reader = reader
        self.before = points(reader)

    def moved(self, name: str, **attributes: Any) -> float:
        def total(found: list[Point]) -> float:
            return sum(v for n, a, v in found if n == name and a == attributes)

        return total(points(self.reader)) - total(self.before)

    def all(self) -> list[Point]:
        return points(self.reader)
