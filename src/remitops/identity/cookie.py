"""The session cookie. It holds only the session ID; the session itself stays in Redis.

HttpOnly         scripts in the page cannot read it
Secure           sent over HTTPS only
SameSite=Strict  not sent on requests started by other sites
Path=/, no Domain, __Host- prefix
                 host-only: a subdomain can neither read nor overwrite it
no Max-Age       the server alone decides when a session ends
"""

from starlette.responses import Response

HOST_PREFIX = "__Host-"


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


def _check_name(name: str) -> None:
    if not name.startswith(HOST_PREFIX):
        raise ValueError(f"the session cookie name must start with {HOST_PREFIX}")
