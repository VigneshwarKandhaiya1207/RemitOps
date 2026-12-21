"""Cross-site request forgery: a change must prove that it comes from our own page.

The browser attaches the session cookie to a request whoever caused it, so the cookie proves who
the user is, not that they meant to do this. SameSite=Strict keeps the cookie away from other
sites, but a neighbouring subdomain counts as the same site. Two independent checks close that:

    Sec-Fetch-Site   the browser's own word on where the request comes from; scripts cannot set
                     it. Older browsers and command-line tools do not send it.
    the CSRF token   random, one per session, kept in Redis with it (a synchronizer token). Our
                     page reads it from /api/v1/me and sends it in a header; another origin
                     cannot read that answer.

Requests that only read are exempt, so a GET route must never change anything.
"""

import hmac

CSRF_HEADER = "X-CSRF-Token"
FETCH_SITE_HEADER = "Sec-Fetch-Site"
# An allowlist: any other method, including one we have never heard of, counts as a change.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class CsrfError(Exception):
    """The request may be forged. The message is fixed; ``reason`` is for the logs only."""

    def __init__(self, reason: str) -> None:
        super().__init__("request refused")
        self.reason = reason


def check_csrf(method: str, *, sent: str | None, expected: str, fetch_site: str | None) -> None:
    """Raise CsrfError unless the request only reads or proves that it comes from our page.

    ``sent`` is the token from the request's header, ``expected`` the one in the session.
    """
    if method in SAFE_METHODS:
        return
    if fetch_site is not None and fetch_site != "same-origin":
        raise CsrfError(f"request comes from elsewhere: {fetch_site[:20]!r}")
    if not sent or not expected:
        raise CsrfError("no CSRF token")
    if not hmac.compare_digest(sent.encode(), expected.encode()):
        raise CsrfError("wrong CSRF token")
