"""Flower through the edge: only an admin sees it, and nobody can act through it.

Needs the observability overlay, which starts Flower, and the same settings as test_login.py.
"""

from urllib.parse import quote

import pytest

from tests.platform._browser import Browser
from tests.platform.test_login import app_url, sign_in  # noqa: F401  # app_url is a fixture

pytestmark = pytest.mark.platform

FLOWER = "/ops/flower/"


def signed_in_as(app: str, username: str) -> Browser:
    browser = Browser()
    browser.get(sign_in(browser, app, username))
    return browser


def test_an_admin_sees_flower(app_url: str) -> None:  # noqa: F811
    response = signed_in_as(app_url, "adam.admin").get(f"{app_url}{FLOWER}")

    assert response.status_code == 200
    assert "Flower" in response.text


@pytest.mark.parametrize("username", ["rhea.responder", "aria.auditor"])
def test_nobody_else_does(app_url: str, username: str) -> None:  # noqa: F811
    response = signed_in_as(app_url, username).get(f"{app_url}{FLOWER}")

    assert response.status_code == 403


def test_someone_not_signed_in_is_sent_to_sign_in_and_back(app_url: str) -> None:  # noqa: F811
    response = Browser().get(f"{app_url}{FLOWER}")

    assert response.status_code == 303
    assert response.headers["location"] == f"/auth/login?next={quote(FLOWER, safe='')}"


def test_not_even_an_admin_can_act_through_flower(app_url: str) -> None:  # noqa: F811
    # Revoking a task is a POST: the edge sends it to the API, which has no such route.
    browser = signed_in_as(app_url, "adam.admin")

    response = browser.post(f"{app_url}{FLOWER}api/task/revoke/some-task", form={})

    assert response.status_code == 404


def test_the_check_itself_is_not_reachable_through_the_edge(app_url: str) -> None:  # noqa: F811
    response = Browser().get(f"{app_url}/auth/verify?capability=admin.workers")

    assert response.status_code == 404
