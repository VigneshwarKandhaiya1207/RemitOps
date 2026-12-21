"""The two cookies the browser holds. Neither contains a token.

Session cookie: the session ID; the session itself stays in Redis.
Login cookie: the state of a login in progress. It ties the callback to the browser that started
the login; without it, a victim could be signed in with an attacker's callback link (login CSRF).

HttpOnly         scripts in the page cannot read it
Secure           sent over HTTPS only
Path=/, no Domain, __Host- prefix
                 host-only: a subdomain can neither read nor overwrite it
SameSite         session: Strict, not sent on requests started by other sites
                 login: Lax, so it survives the return from an identity provider's site
lifetime         session: none, the server alone decides when a session ends
                 login: as long as the login state in Redis
"""

import hmac

from starlette.responses import Response

from remitops.identity.login import LOGIN_SECONDS

HOST_PREFIX = "__Host-"
LOGIN_COOKIE = "__Host-remitops_login"


def set_session_cookie(response: Response, name: str, session_id: str) -> None:
    _check_name(name)
    response.set_cookie(
        name,
        session_id,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )


def clear_session_cookie(response: Response, name: str) -> None:
    # Browsers accept a __Host- cookie, even one that deletes it, only with Secure and Path=/.
    _check_name(name)
    response.delete_cookie(
        name,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )


def set_login_cookie(response: Response, state: str) -> None:
    response.set_cookie(
        LOGIN_COOKIE,
        state,
        max_age=LOGIN_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_login_cookie(response: Response) -> None:
    response.delete_cookie(
        LOGIN_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def login_cookie_matches(cookie: str | None, state: str) -> bool:
    """Whether this browser started the login the callback belongs to."""
    if not cookie or not state:
        return False  # two missing values are not a match
    return hmac.compare_digest(cookie.encode(), state.encode())


def _check_name(name: str) -> None:
    if not name.startswith(HOST_PREFIX):
        raise ValueError(f"the session cookie name must start with {HOST_PREFIX}")
