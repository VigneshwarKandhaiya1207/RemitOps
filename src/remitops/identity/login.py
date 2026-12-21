"""Starting a login: PKCE, the single-use login state, and the return path.

    login:{state}    string (JSON): nonce, PKCE verifier, return path. Lives five minutes and
                     is read and deleted in one step (GETDEL), so a state works exactly once.

The verifier never leaves the server; the browser only carries the state and the challenge.
"""

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field

from redis.asyncio import Redis

SECRET_BYTES = 32  # 256 bits; 43 base64url characters
LOGIN_SECONDS = 300  # how long a login may take: the Redis entry and the login cookie
STATE = re.compile(r"[A-Za-z0-9_-]{43}")
HOME = "/"
MAX_RETURN_PATH = 2048
# Printable ASCII without the backslash: no spaces, control characters or header breaks.
_PATH_CHARS = re.compile(r"[\x21-\x5b\x5d-\x7e]*")


def new_secret() -> str:
    return secrets.token_urlsafe(SECRET_BYTES)


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge of RFC 7636: base64url(SHA-256(verifier)), without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def safe_return_path(path: str | None) -> str:
    """The path to land on after signing in, if it stays on this site; otherwise the home page."""
    if (
        not path
        or len(path) > MAX_RETURN_PATH
        or not path.startswith("/")
        or path.startswith("//")  # protocol-relative: another site
        or not _PATH_CHARS.fullmatch(path)  # also refuses "/\\host", which browsers read as "//"
    ):
        return HOME
    return path


def login_key(state: str) -> str:
    return f"login:{state}"


@dataclass(frozen=True)
class LoginState:
    state: str
    nonce: str
    verifier: str = field(repr=False)  # with the authorization code, it buys the tokens
    return_path: str

    @property
    def challenge(self) -> str:
        return pkce_challenge(self.verifier)


class LoginStateStore:
    def __init__(self, redis: Redis, *, ttl_seconds: int = LOGIN_SECONDS) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def begin(self, return_path: str | None) -> LoginState:
        login = LoginState(
            state=new_secret(),
            nonce=new_secret(),
            verifier=new_secret(),
            return_path=safe_return_path(return_path),
        )
        value = json.dumps(
            {"nonce": login.nonce, "verifier": login.verifier, "return_path": login.return_path}
        )
        await self._redis.set(login_key(login.state), value, ex=self._ttl)
        return login

    async def consume(self, state: str) -> LoginState | None:
        """The login this state belongs to, removed so it cannot be used again; else None."""
        if not STATE.fullmatch(state):
            return None  # never let a query parameter shape a Redis key
        # GETDEL is atomic: of two racing callbacks with one state, only one gets the value.
        value = await self._redis.getdel(login_key(state))
        if value is None:
            return None
        try:
            data = json.loads(value)
            return LoginState(
                state=state,
                nonce=data["nonce"],
                verifier=data["verifier"],
                return_path=safe_return_path(data["return_path"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
