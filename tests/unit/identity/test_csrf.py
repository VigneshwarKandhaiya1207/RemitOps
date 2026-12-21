"""The CSRF rule: which requests must prove that they come from our own page, and how.

The browser attaches the session cookie to a request whoever caused it. The proof is the
session's CSRF token in a header: our page can read it, another site cannot.
"""

import pytest

from remitops.identity.csrf import CsrfError, check_csrf

TOKEN = "t" * 43


# --- Requests that only read -----------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("fetch_site", [None, "same-origin", "cross-site"])
def test_reading_needs_no_token(method: str, fetch_site: str | None) -> None:
    # A link from another site is a cross-site GET, and has to work.
    check_csrf(method, sent=None, expected=TOKEN, fetch_site=fetch_site)


# --- Requests that change something ----------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_changing_something_works_with_the_sessions_token(method: str) -> None:
    check_csrf(method, sent=TOKEN, expected=TOKEN, fetch_site="same-origin")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "PURGE", "get"])
def test_every_method_that_is_not_known_to_be_safe_needs_the_token(method: str) -> None:
    # An allowlist of safe methods: anything new or unusual is treated as a change.
    with pytest.raises(CsrfError):
        check_csrf(method, sent=None, expected=TOKEN, fetch_site="same-origin")


@pytest.mark.parametrize(
    "sent",
    [None, "", "x" * 43, TOKEN[:-1], TOKEN + "t", TOKEN.upper(), "é" * 43],
    ids=["missing", "empty", "wrong", "too-short", "too-long", "wrong-case", "not-ascii"],
)
def test_only_the_exact_token_is_accepted(sent: str | None) -> None:
    with pytest.raises(CsrfError):
        check_csrf("POST", sent=sent, expected=TOKEN, fetch_site="same-origin")


@pytest.mark.parametrize("sent", [None, ""])
def test_a_session_without_a_token_accepts_nothing(sent: str | None) -> None:
    # Two empty values are equal; that must not count as proof.
    with pytest.raises(CsrfError):
        check_csrf("POST", sent=sent, expected="", fetch_site="same-origin")


# --- What the browser says about the request's origin ----------------------------------------


@pytest.mark.parametrize("fetch_site", ["cross-site", "same-site", "none", "something-new"])
def test_a_change_from_elsewhere_is_refused_even_with_the_token(fetch_site: str) -> None:
    # same-site is a neighbouring subdomain, which SameSite=Strict lets through.
    with pytest.raises(CsrfError):
        check_csrf("POST", sent=TOKEN, expected=TOKEN, fetch_site=fetch_site)


def test_without_the_browsers_word_the_token_decides() -> None:
    # Older browsers and command-line tools do not send Sec-Fetch-Site.
    check_csrf("POST", sent=TOKEN, expected=TOKEN, fetch_site=None)
    with pytest.raises(CsrfError):
        check_csrf("POST", sent="x" * 43, expected=TOKEN, fetch_site=None)


# --- Errors ----------------------------------------------------------------------------------


def test_errors_keep_the_reason_for_the_logs_and_never_a_token() -> None:
    with pytest.raises(CsrfError) as raised:
        check_csrf("POST", sent="x" * 43, expected=TOKEN, fetch_site="same-origin")

    assert str(raised.value) == "request refused"
    assert raised.value.reason
    assert TOKEN not in raised.value.reason
    assert "x" * 43 not in raised.value.reason
