"""A temporary Keycloak user for tests that change someone's account.

Changing a demo user would break the tests that rely on them, and stay broken if a test stopped
halfway. The temporary user is deleted at the end; nothing else in the realm is touched.
"""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx2

from tests.platform._browser import env
from tests.platform._tls import tls_context


class TemporaryUser:
    def __init__(self, http: httpx2.Client, base: str, username: str) -> None:
        self._http = http
        self._base = base
        self._users = f"{base}/admin/realms/remitops/users"
        self.username = username
        created = self._call(
            "POST",
            self._users,
            {
                "username": username,
                "email": f"{username}@remitops.example",
                "firstName": "Temporary",
                "lastName": "User",
                "enabled": True,
                "emailVerified": True,
                "groups": ["/storefront"],
                "credentials": [
                    {
                        "type": "password",
                        "value": env("REMITOPS_KEYCLOAK_DEMO_PASSWORD"),
                        "temporary": False,
                    }
                ],
            },
        )
        self._url = f"{self._users}/{created.headers['location'].rsplit('/', 1)[-1]}"

    def grant(self, role: str) -> None:
        self._call("POST", f"{self._url}/role-mappings/realm", [self._role(role)])

    def revoke(self, role: str) -> None:
        self._call("DELETE", f"{self._url}/role-mappings/realm", [self._role(role)])

    def disable(self) -> None:
        user = self._call("GET", self._url).json()
        self._call("PUT", self._url, user | {"enabled": False})

    def sign_out(self) -> None:
        """End all of the user's Keycloak sessions, like "Sign out" in the admin console."""
        self._call("POST", f"{self._url}/logout")

    def end_session(self, keycloak_session: str) -> None:
        """End one Keycloak session, like "Sign out" next to a single session."""
        self._call("DELETE", f"{self._base}/admin/realms/remitops/sessions/{keycloak_session}")

    def delete(self) -> None:
        self._call("DELETE", self._url)

    def _role(self, name: str) -> dict[str, Any]:
        role: dict[str, Any] = self._call(
            "GET", f"{self._base}/admin/realms/remitops/roles/{name}"
        ).json()
        return role

    def _call(self, method: str, url: str, body: Any = None) -> httpx2.Response:
        # Admin tokens last a minute, so every call gets its own.
        login = self._http.post(
            f"{self._base}/realms/master/protocol/openid-connect/token",
            data={
                "grant_type": "password",
                "client_id": "admin-cli",
                "username": "admin",
                "password": env("KEYCLOAK_ADMIN_PASSWORD"),
            },
        )
        assert login.status_code == 200, "the Keycloak admin login was not accepted"
        response = self._http.request(
            method,
            url,
            json=body,
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )
        assert response.is_success, f"{method} {url}: {response.status_code} {response.text}"
        return response


@contextmanager
def temporary_user(role: str) -> Iterator[TemporaryUser]:
    """A user in the storefront team with one role, deleted afterwards."""
    base = env("REMITOPS_KEYCLOAK_URL").rstrip("/")
    env("KEYCLOAK_ADMIN_PASSWORD")  # skip before anything is created
    with httpx2.Client(verify=tls_context(), timeout=10) as http:
        user = TemporaryUser(http, base, f"temporary-{secrets.token_hex(4)}")
        try:
            user.grant(role)
            yield user
        finally:
            user.delete()
