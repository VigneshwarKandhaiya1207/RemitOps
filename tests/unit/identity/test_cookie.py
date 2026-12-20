"""The session cookie: the only thing about a session the browser ever holds.

Each attribute is a protection, so each is checked on the exact Set-Cookie header sent.
"""

from http.cookies import SimpleCookie

import pytest
from starlette.responses import Response

from remitops.identity.cookie import clear_session_cookie, set_session_cookie

NAME = "__Host-remitops_session"
SESSION_ID = "Vh3_x0fL2mQ9sT7wYb1cN5dR8gJ4kE6aZpU0iO3lH2s"


def set_cookie_header(response: Response) -> str:
    headers = response.headers.getlist("set-cookie")
    assert len(headers) == 1
    return headers[0]


def attributes(header: str) -> dict[str, str]:
    """The cookie's attributes, lower-cased; flags such as HttpOnly map to ""."""
    parts = [part.strip() for part in header.split(";")[1:]]
    return {
        name.lower(): value for name, _, value in (part.partition("=") for part in parts if part)
    }


@pytest.fixture
def issued() -> str:
    response = Response()
    set_session_cookie(response, NAME, SESSION_ID)
    return set_cookie_header(response)


def test_the_cookie_carries_the_session_id(issued: str) -> None:
    cookie: SimpleCookie = SimpleCookie()
    cookie.load(issued)

    assert cookie[NAME].value == SESSION_ID


def test_scripts_cannot_read_it(issued: str) -> None:
    assert "httponly" in attributes(issued)


def test_it_is_only_sent_over_https(issued: str) -> None:
    assert "secure" in attributes(issued)


def test_it_is_not_sent_on_requests_from_other_sites(issued: str) -> None:
    assert attributes(issued)["samesite"] == "strict"


def test_it_is_host_only_and_covers_the_whole_site(issued: str) -> None:
    # The __Host- prefix requires exactly this: no Domain attribute, and Path=/.
    assert "domain" not in attributes(issued)
    assert attributes(issued)["path"] == "/"


def test_it_has_no_lifetime_of_its_own(issued: str) -> None:
    # The server alone decides when a session ends; the browser drops the cookie when it closes.
    assert "max-age" not in attributes(issued)
    assert "expires" not in attributes(issued)


def test_clearing_expires_the_cookie_with_the_same_protections() -> None:
    # A browser accepts a __Host- cookie, even an expired one, only with Secure and Path=/.
    response = Response()

    clear_session_cookie(response, NAME)

    header = set_cookie_header(response)
    assert header.startswith(f'{NAME}=""') or header.startswith(f"{NAME}=;")
    assert attributes(header)["max-age"] == "0"
    assert {"secure", "httponly"} <= attributes(header).keys()
    assert attributes(header)["samesite"] == "strict"
    assert attributes(header)["path"] == "/"
    assert "domain" not in attributes(header)


def test_a_name_without_the_host_prefix_is_refused() -> None:
    with pytest.raises(ValueError, match="__Host-"):
        set_session_cookie(Response(), "remitops_session", SESSION_ID)
