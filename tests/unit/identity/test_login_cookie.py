"""The login cookie: what ties a callback to the browser that started the login.

The state alone does not: an attacker can start a login, sign in as themselves, and send a victim
the callback link. Without this cookie the victim would be signed in as the attacker (login CSRF).
"""

import pytest
from starlette.responses import Response

from remitops.identity.cookie import (
    LOGIN_COOKIE,
    clear_login_cookie,
    login_cookie_matches,
    set_login_cookie,
)
from remitops.identity.login import LOGIN_SECONDS
from tests.unit.identity.test_cookie import attributes, set_cookie_header

STATE = "s" * 43


@pytest.fixture
def issued() -> str:
    response = Response()
    set_login_cookie(response, STATE)
    return set_cookie_header(response)


def test_the_cookie_holds_the_state_under_a_host_prefixed_name(issued: str) -> None:
    # __Host- stops a subdomain from planting an attacker's state in the victim's browser.
    assert LOGIN_COOKIE == "__Host-remitops_login"
    assert issued.startswith(f"{LOGIN_COOKIE}={STATE};")


def test_it_is_https_only_host_only_and_hidden_from_scripts(issued: str) -> None:
    assert {"secure", "httponly"} <= attributes(issued).keys()
    assert attributes(issued)["path"] == "/"
    assert "domain" not in attributes(issued)


def test_it_survives_the_return_from_the_identity_provider(issued: str) -> None:
    # Strict would be withheld when an identity provider on another site redirects back.
    assert attributes(issued)["samesite"] == "lax"


def test_it_lives_as_long_as_the_login_state(issued: str) -> None:
    assert LOGIN_SECONDS == 300
    assert attributes(issued)["max-age"] == str(LOGIN_SECONDS)


def test_clearing_expires_it_with_the_same_protections() -> None:
    response = Response()

    clear_login_cookie(response)

    header = set_cookie_header(response)
    assert header.startswith(f"{LOGIN_COOKIE}=")
    assert STATE not in header
    assert attributes(header)["max-age"] == "0"
    assert {"secure", "httponly"} <= attributes(header).keys()
    assert attributes(header)["samesite"] == "lax"
    assert attributes(header)["path"] == "/"
    assert "domain" not in attributes(header)


def test_the_browser_that_started_the_login_matches() -> None:
    assert login_cookie_matches(STATE, STATE)


@pytest.mark.parametrize(
    ("cookie", "state"),
    [
        (None, STATE),
        ("", STATE),
        ("x" * 43, STATE),
        (STATE[:-1], STATE),
        ("", ""),
        (None, ""),
        ("\xe9" * 43, STATE),
    ],
    ids=[
        "no-cookie",
        "empty-cookie",
        "another-login",
        "truncated",
        "both-empty",
        "both-missing",
        "non-ascii",
    ],
)
def test_any_other_browser_does_not_match(cookie: str | None, state: str) -> None:
    assert not login_cookie_matches(cookie, state)
