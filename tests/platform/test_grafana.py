"""Grafana through the edge (S2-13c): only an admin sees it, as a Viewer that can change nothing.

Needs the observability overlay, which starts Prometheus and Grafana, and the same settings as
test_login.py.
"""

from urllib.parse import quote

import pytest

from tests.platform._browser import Browser
from tests.platform.test_flower import signed_in_as
from tests.platform.test_login import app_url  # noqa: F401  # a fixture

pytestmark = pytest.mark.platform

GRAFANA = "/ops/grafana/"


def test_an_admin_sees_grafana(app_url: str) -> None:  # noqa: F811
    response = signed_in_as(app_url, "adam.admin").get(f"{app_url}{GRAFANA}")

    assert response.status_code == 200
    assert "Grafana" in response.text


@pytest.mark.parametrize("username", ["rhea.responder", "aria.auditor"])
def test_nobody_else_does(app_url: str, username: str) -> None:  # noqa: F811
    response = signed_in_as(app_url, username).get(f"{app_url}{GRAFANA}")

    assert response.status_code == 403


def test_someone_not_signed_in_is_sent_to_sign_in_and_back(app_url: str) -> None:  # noqa: F811
    response = Browser().get(f"{app_url}{GRAFANA}")

    assert response.status_code == 303
    assert response.headers["location"] == f"/auth/login?next={quote(GRAFANA, safe='')}"


def test_the_cache_dashboard_is_there(app_url: str) -> None:  # noqa: F811
    browser = signed_in_as(app_url, "adam.admin")

    response = browser.get(f"{app_url}{GRAFANA}api/dashboards/uid/caches")

    assert response.status_code == 200
    assert response.json()["dashboard"]["title"] == "Caches"


def test_grafana_reads_prometheus(app_url: str) -> None:  # noqa: F811
    # Through the data source: Prometheus has no port of its own to ask.
    browser = signed_in_as(app_url, "adam.admin")

    response = browser.get(
        f"{app_url}{GRAFANA}api/datasources/proxy/uid/prometheus/api/v1/status/buildinfo"
    )

    assert response.status_code == 200
    assert response.json()["data"]["version"].startswith("3.")


def test_not_even_an_admin_signs_in_to_grafana_itself(app_url: str) -> None:  # noqa: F811
    # No account exists, not even Grafana's default admin. With the login form off, Grafana has
    # no password sign-in at all: the attempt is refused as not configured, before any password
    # is looked at, rather than as a wrong password (401).
    browser = signed_in_as(app_url, "adam.admin")

    response = browser.post_json(f"{app_url}{GRAFANA}login", {"user": "admin", "password": "admin"})

    assert response.status_code == 400
    assert response.json()["messageId"] == "auth.client.notConfigured"


def test_not_even_an_admin_can_change_a_dashboard(app_url: str) -> None:  # noqa: F811
    browser = signed_in_as(app_url, "adam.admin")
    dashboard = {"dashboard": {"title": "Changed", "panels": []}, "overwrite": True}

    response = browser.post_json(f"{app_url}{GRAFANA}api/dashboards/db", dashboard)

    assert response.status_code == 403


def test_not_even_an_admin_reaches_grafanas_server_settings(app_url: str) -> None:  # noqa: F811
    response = signed_in_as(app_url, "adam.admin").get(f"{app_url}{GRAFANA}api/admin/settings")

    assert response.status_code == 403
