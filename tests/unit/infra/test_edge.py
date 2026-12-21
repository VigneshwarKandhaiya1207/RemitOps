"""Traefik's configuration, checked as data: the edge every browser request passes through.

infra/traefik/traefik.yaml (static: entry points, providers) and dynamic.yaml (routers,
middlewares, TLS) decide what is public, over which protocol, and with which security headers.
These tests make loosening any of that a failing build.
"""

from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

TRAEFIK_DIR = Path(__file__).resolve().parents[3] / "infra" / "traefik"
APP_HOST = "remitops.localhost"
IDP_HOST = "auth.remitops.localhost"
ONE_YEAR = 365 * 24 * 60 * 60
CSP_DIRECTIVES = {
    "default-src": "'self'",
    "frame-ancestors": "'none'",
    "base-uri": "'self'",
    "form-action": "'self'",
    "object-src": "'none'",
}


@cache
def _load(name: str) -> dict[str, Any]:
    with (TRAEFIK_DIR / name).open(encoding="utf-8") as file:
        data: dict[str, Any] = yaml.safe_load(file)
    return data


def static() -> dict[str, Any]:
    return _load("traefik.yaml")


def dynamic() -> dict[str, Any]:
    return _load("dynamic.yaml")


def router(host: str) -> dict[str, Any]:
    matches = [r for r in dynamic()["http"]["routers"].values() if f"Host(`{host}`)" in r["rule"]]
    assert len(matches) == 1, f"expected exactly one router for {host}"
    return matches[0]


def middleware(name: str) -> dict[str, Any]:
    middleware: dict[str, Any] = dynamic()["http"]["middlewares"][name]
    return middleware


def headers_of(host: str) -> dict[str, Any]:
    """The headers middleware of the router for this host (exactly one)."""
    names = router(host)["middlewares"]
    found = [middleware(n)["headers"] for n in names if "headers" in middleware(n)]
    assert len(found) == 1, f"expected exactly one headers middleware for {host}"
    return found[0]


# --- Static configuration ----------------------------------------------------------------------


def test_http_redirects_permanently_to_https() -> None:
    web = static()["entryPoints"]["web"]
    assert web["address"] == ":80"
    redirect = web["http"]["redirections"]["entryPoint"]
    assert redirect["to"] == "websecure"
    assert redirect["scheme"] == "https"
    assert redirect["permanent"] is True


def test_https_entry_point_serves_tls() -> None:
    websecure = static()["entryPoints"]["websecure"]
    assert websecure["address"] == ":443"
    assert "tls" in websecure["http"]


def test_only_the_file_provider_is_used() -> None:
    # The Docker provider would need the Docker socket, which is root on the host.
    assert set(static()["providers"]) == {"file"}


def test_dashboard_and_api_are_not_exposed() -> None:
    api = static().get("api", {})
    assert api.get("dashboard", False) is False
    assert api.get("insecure", False) is False


def test_access_logs_drop_request_headers() -> None:
    # Headers carry cookies and tokens; the access log must never record them.
    headers = static()["accessLog"]["fields"]["headers"]
    assert headers["defaultMode"] == "drop"


@pytest.mark.parametrize("field", ["RequestPath", "RequestLine"])
def test_access_logs_drop_the_request_path(field: str) -> None:
    # Both include the query string, which carries authorization codes during a login.
    assert static()["accessLog"]["fields"]["names"][field] == "drop"


def test_anonymous_usage_reporting_is_off() -> None:
    assert static()["global"]["sendAnonymousUsage"] is False


# --- TLS ---------------------------------------------------------------------------------------


def test_tls_is_version_1_2_or_newer_with_strict_sni() -> None:
    options = dynamic()["tls"]["options"]["default"]
    assert options["minVersion"] in {"VersionTLS12", "VersionTLS13"}
    # No certificate is served for a host name it was not issued for.
    assert options["sniStrict"] is True


def test_both_hosts_are_served_over_https_only() -> None:
    for host in (APP_HOST, IDP_HOST):
        assert router(host)["entryPoints"] == ["websecure"]
        assert "tls" in router(host)


# --- The app -----------------------------------------------------------------------------------


def test_internal_paths_are_not_routed_through_the_edge() -> None:
    # The health probes are for the operator; back-channel logout is for Keycloak.
    rule = router(APP_HOST)["rule"]
    assert "!PathRegexp(`^/(healthz|readyz|auth/backchannel-logout)$`)" in rule


def test_app_request_bodies_are_limited_to_one_megabyte() -> None:
    limits = [
        middleware(n)["buffering"]
        for n in router(APP_HOST)["middlewares"]
        if "buffering" in middleware(n)
    ]
    assert len(limits) == 1
    assert limits[0]["maxRequestBodyBytes"] == 1024 * 1024


def test_app_sends_hsts_for_a_year() -> None:
    headers = headers_of(APP_HOST)
    assert headers["stsSeconds"] >= ONE_YEAR
    assert headers["stsIncludeSubdomains"] is True


def test_app_content_security_policy() -> None:
    policy = headers_of(APP_HOST)["contentSecurityPolicy"]
    directives = dict(part.strip().split(" ", 1) for part in policy.split(";") if part.strip())
    for name, value in CSP_DIRECTIVES.items():
        assert directives.get(name) == value, f"CSP {name} should be {value}"
    assert not any("unsafe-inline" in v or "unsafe-eval" in v for v in directives.values())


def test_app_sends_the_other_security_headers() -> None:
    headers = headers_of(APP_HOST)
    assert headers["contentTypeNosniff"] is True
    assert headers["frameDeny"] is True
    assert headers["referrerPolicy"] == "no-referrer"
    assert headers["permissionsPolicy"]
    assert headers["customResponseHeaders"]["Cross-Origin-Opener-Policy"] == "same-origin"


# --- Keycloak ----------------------------------------------------------------------------------


def test_identity_provider_sends_hsts_and_nosniff_but_keeps_its_own_csp() -> None:
    headers = headers_of(IDP_HOST)
    assert headers["stsSeconds"] >= ONE_YEAR
    assert headers["contentTypeNosniff"] is True
    assert headers["referrerPolicy"]
    # Keycloak sends a CSP made for its own pages; ours would break its login screens.
    assert "contentSecurityPolicy" not in headers


# --- Both --------------------------------------------------------------------------------------


@pytest.mark.parametrize("host", [APP_HOST, IDP_HOST])
def test_responses_do_not_reveal_the_server_software(host: str) -> None:
    # An empty custom header value removes that header from the response.
    removed = headers_of(host)["customResponseHeaders"]
    assert removed["Server"] == ""
    assert removed["X-Powered-By"] == ""


@pytest.mark.parametrize(
    ("service", "url"), [("api", "http://api:8000"), ("keycloak", "http://keycloak:8080")]
)
def test_services_point_at_the_internal_compose_addresses(service: str, url: str) -> None:
    servers = dynamic()["http"]["services"][service]["loadBalancer"]["servers"]
    assert servers == [{"url": url}]
