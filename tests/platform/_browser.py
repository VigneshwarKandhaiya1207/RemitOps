"""A minimal browser for platform tests: keeps cookies, verifies TLS, never follows redirects.

Where a server sends the browser is what these tests check, so redirects are returned, not
followed. Certificates are verified against the local CA, exactly as a browser would.
"""

import html
import os
import re
from collections.abc import Mapping

import httpx2
import pytest

from tests.platform._tls import tls_context


def env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"set {name} to run this platform test")
    return value


class Browser:
    def __init__(self) -> None:
        self._http = httpx2.Client(verify=tls_context(), follow_redirects=False, timeout=10)
        self.received: list[httpx2.Response] = []  # everything any server sent this browser

    def get(self, url: str, **headers: str) -> httpx2.Response:
        return self._keep(self._http.get(url, headers=headers))

    def post(self, url: str, form: Mapping[str, str], **headers: str) -> httpx2.Response:
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        return self._keep(self._http.post(url, data=dict(form), headers=sent))

    def post_json(self, url: str, body: object, **headers: str) -> httpx2.Response:
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        return self._keep(self._http.post(url, json=body, headers=sent))

    def cookie(self, name: str) -> str | None:
        return self._http.cookies.get(name)

    def _keep(self, response: httpx2.Response) -> httpx2.Response:
        self.received.append(response)
        return response

    def sign_in(self, authorization_url: str, username: str) -> str:
        """Sign in on Keycloak's page as a demo user; return where Keycloak redirects next."""
        page = self.get(authorization_url)
        assert page.status_code == 200, "the login page did not load"
        form = re.search(r'<form\b[^>]*\bid="kc-form-login"[^>]*>', page.text)
        assert form, "no login form on the page"
        action = re.search(r'\baction="([^"]+)"', form.group(0))
        assert action, "the login form has no action"

        credentials = {"username": username, "password": env("REMITOPS_KEYCLOAK_DEMO_PASSWORD")}
        answer = self.post(html.unescape(action.group(1)), credentials)
        assert answer.status_code == 302, f"login as {username} was not accepted"
        return answer.headers["location"]
