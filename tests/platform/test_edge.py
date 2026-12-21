"""Smoke tests against the running edge (Traefik): what a browser actually receives.

tests/unit/infra/test_edge.py checks Traefik's configuration; these check its behaviour.

Skipped unless REMITOPS_APP_URL is set (https://remitops.localhost) and REMITOPS_TLS_CA names the
local CA certificate. Keycloak's host name is derived from it: auth.<app host>.
"""

import http.client
import os
import socket
import ssl
import urllib.error
import urllib.request
from email.message import Message
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.platform._tls import tls_context

pytestmark = pytest.mark.platform

ONE_YEAR = 365 * 24 * 60 * 60
CSP = (
    "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; "
    "form-action 'self'; object-src 'none'"
)


@pytest.fixture(scope="module")
def app_host() -> str:
    url = os.environ.get("REMITOPS_APP_URL")
    if not url:
        pytest.skip("set REMITOPS_APP_URL to run the edge smoke tests")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        pytest.fail("REMITOPS_APP_URL must be an https URL")
    return parts.hostname


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _send(url: str, data: bytes | None = None) -> tuple[int, Message]:
    """Status and headers, for errors and redirects too; HTTPS verified against the local CA."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=tls_context()), _NoRedirect()
    )
    request = urllib.request.Request(url, data=data)  # noqa: S310 - scheme checked by the fixture
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.headers


def _handshake(host: str, server_name: str, context: ssl.SSLContext) -> str:
    """Open a TLS connection to the edge, presenting server_name; return the negotiated version."""
    with socket.create_connection((host, 443), timeout=10) as raw:
        with context.wrap_socket(raw, server_hostname=server_name) as tls:
            return str(tls.version())


# --- Transport -------------------------------------------------------------------------------


def test_http_is_redirected_permanently_to_https(app_host: str) -> None:
    status, headers = _send(f"http://{app_host}/some/path?x=1")

    # Traefik answers a GET with 301 and any other method with 308: both permanent.
    assert status in {301, 308}
    assert headers["Location"] == f"https://{app_host}/some/path?x=1"


def test_http_post_is_redirected_with_its_method_preserved(app_host: str) -> None:
    # 308, not 301: a browser must repeat the POST over HTTPS, never turn it into a GET.
    status, headers = _send(f"http://{app_host}/form", data=b"field=value")

    assert status == 308
    assert headers["Location"] == f"https://{app_host}/form"


def test_tls_is_version_1_2_or_newer(app_host: str) -> None:
    assert _handshake(app_host, app_host, tls_context()) in {"TLSv1.2", "TLSv1.3"}


def test_no_certificate_is_presented_for_an_unknown_host_name(app_host: str) -> None:
    # Chain verification stays on; only the host name check is off, so that a certificate
    # presented for the wrong name would be accepted here. Strict SNI must refuse the handshake.
    tls_context()  # skips the test when REMITOPS_TLS_CA is not set
    context = ssl.create_default_context(cafile=os.environ["REMITOPS_TLS_CA"])
    context.check_hostname = False

    with pytest.raises(ssl.SSLError):
        _handshake(app_host, "unknown.localhost", context)


# --- The app ---------------------------------------------------------------------------------


def test_app_responses_carry_the_security_headers(app_host: str) -> None:
    _, headers = _send(f"https://{app_host}/")

    hsts = headers["Strict-Transport-Security"]
    assert int(hsts.split(";")[0].removeprefix("max-age=")) >= ONE_YEAR
    assert "includeSubDomains" in hsts
    assert headers["Content-Security-Policy"] == CSP
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["Permissions-Policy"]
    assert headers["Cross-Origin-Opener-Policy"] == "same-origin"


@pytest.mark.parametrize("path", ["/", "/healthz"])
def test_app_responses_do_not_reveal_the_server_software(app_host: str, path: str) -> None:
    _, headers = _send(f"https://{app_host}{path}")

    assert "Server" not in headers
    assert "X-Powered-By" not in headers


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/auth/backchannel-logout"])
def test_internal_paths_are_not_reachable_through_the_edge(app_host: str, path: str) -> None:
    status, _ = _send(f"https://{app_host}{path}")

    assert status == 404  # the logout route itself would answer a GET with 405


def test_request_bodies_over_one_megabyte_are_refused(app_host: str) -> None:
    # Only the headers are sent, declaring the size: the edge refuses on the declared length,
    # before any of the body is transferred (sending it would race the edge closing the socket).
    connection = http.client.HTTPSConnection(app_host, context=tls_context(), timeout=10)
    try:
        connection.putrequest("POST", "/")
        connection.putheader("Content-Length", str(1024 * 1024 + 1))
        connection.endheaders()
        status = connection.getresponse().status
    finally:
        connection.close()

    assert status == 413


# --- Keycloak --------------------------------------------------------------------------------


def test_identity_provider_has_hsts_and_no_server_header(app_host: str) -> None:
    status, headers = _send(f"https://auth.{app_host}/realms/remitops")

    assert status == 200
    assert "max-age=" in headers["Strict-Transport-Security"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "Server" not in headers
    assert headers.get("Content-Security-Policy") != CSP
