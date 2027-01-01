"""Prometheus and Grafana in the observability overlay (S2-13c), checked as data.

The Collector sends the metrics it receives to Prometheus's OTLP receiver; Prometheus scrapes
nothing and publishes no port; Grafana, reached only through the edge after the API's check,
reads it, with an anonymous Viewer that can change nothing and no account to sign in to. Its data
source and its dashboard are files, and the dashboard asks only for the cache counters the code
defines (knowledge/cache_metrics.py).
"""

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

from remitops.knowledge import cache_metrics
from tests.unit.infra.test_compose import observability, services

INFRA_DIR = Path(__file__).resolve().parents[3] / "infra"
PINNED = re.compile(r"^[a-z0-9./-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")

# The counters as Prometheus names them: dots become underscores, and a counter ends in _total.
CACHE_METRICS = {
    name.replace(".", "_") + "_total"
    for name in (
        cache_metrics.LOOKUPS,
        cache_metrics.DROPPED,
        cache_metrics.TEXTS,
        cache_metrics.UNAVAILABLE,
    )
}
# The labels a panel may group or filter by: the counters' own, and those Prometheus adds for the
# process that sent them (service.name becomes job, service.instance.id becomes instance).
LABELS = {"result", "purpose", "cache", "operation", "job", "instance"}


@cache
def _yaml(*parts: str) -> dict[str, Any]:
    with INFRA_DIR.joinpath(*parts).open(encoding="utf-8") as file:
        data: dict[str, Any] = yaml.safe_load(file)
    return data


def prometheus() -> dict[str, Any]:
    found: dict[str, Any] = observability()["prometheus"]
    return found


def grafana() -> dict[str, Any]:
    found: dict[str, Any] = observability()["grafana"]
    return found


# --- Both ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("service", ["prometheus", "grafana"])
def test_runs_only_with_the_observability_overlay(service: str) -> None:
    assert service not in services()
    assert service in observability()


@pytest.mark.parametrize("service", ["prometheus", "grafana"])
def test_publishes_no_port(service: str) -> None:
    # Prometheus has no sign-in at all; Grafana is reached through the edge, after the API.
    assert "ports" not in observability()[service]


@pytest.mark.parametrize(
    ("service", "repository"),
    [("prometheus", "prom/prometheus:v3."), ("grafana", "grafana/grafana:13.")],
)
def test_runs_a_pinned_image(service: str, repository: str) -> None:
    image = observability()[service]["image"]

    assert image.startswith(repository)
    assert PINNED.match(image), image


# --- Prometheus ----------------------------------------------------------------------------------


def test_prometheus_receives_over_otlp_and_keeps_fifteen_days() -> None:
    command = prometheus()["command"]

    assert "--web.enable-otlp-receiver" in command
    assert "--storage.tsdb.retention.time=15d" in command
    assert "--config.file=/etc/prometheus/prometheus.yaml" in command
    assert (
        "./prometheus/prometheus.yaml:/etc/prometheus/prometheus.yaml:ro" in prometheus()["volumes"]
    )
    assert any(volume.startswith("prometheus:") for volume in prometheus()["volumes"])


def test_prometheus_scrapes_nothing() -> None:
    # Everything is pushed to it by the Collector; it does not even scrape itself.
    assert not _yaml("prometheus", "prometheus.yaml").get("scrape_configs")


def test_the_collector_sends_metrics_to_prometheus_and_nowhere_else() -> None:
    collector = _yaml("otel", "collector.yaml")
    [exporter] = collector["service"]["pipelines"]["metrics"]["exporters"]

    assert exporter.startswith("otlp_http/")
    assert collector["exporters"][exporter]["endpoint"] == "http://prometheus:9090/api/v1/otlp"
    assert "debug" not in collector["exporters"]  # it wrote every point to the log until now


# --- Grafana -------------------------------------------------------------------------------------


def grafana_env() -> dict[str, str]:
    values: dict[str, str] = grafana()["environment"]
    return values


@pytest.mark.parametrize(
    ("name", "value"),
    [
        # Served under the edge's prefix, on the app's host.
        ("GF_SERVER_ROOT_URL", "https://remitops.localhost/ops/grafana/"),
        ("GF_SERVER_SERVE_FROM_SUB_PATH", "true"),
        # Whoever the API lets through is an anonymous Viewer: there is no account to sign in to.
        ("GF_AUTH_ANONYMOUS_ENABLED", "true"),
        ("GF_AUTH_ANONYMOUS_ORG_ROLE", "Viewer"),
        ("GF_AUTH_ANONYMOUS_HIDE_VERSION", "true"),
        ("GF_AUTH_DISABLE_LOGIN_FORM", "true"),
        ("GF_AUTH_BASIC_ENABLED", "false"),
        ("GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION", "true"),
        ("GF_USERS_ALLOW_SIGN_UP", "false"),
        ("GF_USERS_VIEWERS_CAN_EDIT", "false"),
        ("GF_SNAPSHOTS_ENABLED", "false"),
        ("GF_SECURITY_COOKIE_SECURE", "true"),
        # Nothing is sent to grafana.com.
        ("GF_ANALYTICS_REPORTING_ENABLED", "false"),
        ("GF_ANALYTICS_CHECK_FOR_UPDATES", "false"),
        ("GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES", "false"),
        ("GF_NEWS_NEWS_FEED_ENABLED", "false"),
    ],
)
def test_grafana_setting(name: str, value: str) -> None:
    assert grafana_env()[name] == value


def test_grafana_holds_no_secret_and_none_of_the_applications_settings() -> None:
    assert all(name.startswith("GF_") for name in grafana_env())
    assert not [name for name in grafana_env() if re.search("PASSWORD|SECRET|TOKEN|KEY", name)]


def test_grafana_reads_its_data_source_and_dashboards_from_files_it_cannot_change() -> None:
    volumes = grafana()["volumes"]

    assert "./grafana/provisioning:/etc/grafana/provisioning:ro" in volumes
    assert "./grafana/dashboards:/etc/grafana/dashboards:ro" in volumes


def test_the_only_data_source_is_prometheus_and_cannot_be_edited() -> None:
    [source] = _yaml("grafana", "provisioning", "datasources", "prometheus.yaml")["datasources"]

    assert source["type"] == "prometheus"
    assert source["uid"] == "prometheus"
    assert source["url"] == "http://prometheus:9090"
    assert source["access"] == "proxy"  # Grafana asks Prometheus; the browser never does
    assert source["editable"] is False


def test_dashboards_are_provisioned_from_files_and_cannot_be_changed_in_grafana() -> None:
    [provider] = _yaml("grafana", "provisioning", "dashboards", "remitops.yaml")["providers"]

    assert provider["options"]["path"] == "/etc/grafana/dashboards"
    assert provider["allowUiUpdates"] is False
    assert provider["disableDeletion"] is True


# --- The cache dashboard -------------------------------------------------------------------------


@cache
def dashboard() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (INFRA_DIR / "grafana" / "dashboards" / "caches.json").read_text(encoding="utf-8")
    )
    return data


def targets() -> list[dict[str, Any]]:
    return [target for panel in dashboard()["panels"] for target in panel.get("targets", [])]


def test_the_dashboard_is_named_caches() -> None:
    assert dashboard()["uid"] == "caches"
    assert dashboard()["title"] == "Caches"


def test_every_panel_reads_the_provisioned_prometheus() -> None:
    for panel in dashboard()["panels"]:
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}, panel["title"]
        for target in panel["targets"]:
            assert target["datasource"] == {"type": "prometheus", "uid": "prometheus"}


def test_the_dashboard_asks_only_for_the_cache_counters_and_charts_each_of_them() -> None:
    named = {name for target in targets() for name in re.findall(r"remitops_\w+", target["expr"])}

    assert named == CACHE_METRICS


def test_the_dashboard_groups_and_filters_only_by_the_counters_labels() -> None:
    for target in targets():
        expr = target["expr"]
        grouped = re.findall(r"\bby\s*\(([^)]*)\)", expr)
        used = {label.strip() for found in grouped for label in found.split(",") if label.strip()}
        used |= set(re.findall(r"(\w+)\s*=~?\s*\"", expr))
        assert used <= LABELS, (expr, used - LABELS)
