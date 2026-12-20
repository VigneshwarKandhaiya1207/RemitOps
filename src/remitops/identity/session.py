"""Server-side sessions in Redis. The browser holds only the session ID, never a token.

    sess:{session_id}     hash: subject, roles, teams, encrypted tokens, CSRF token, timestamps.
                          Its TTL is the idle timeout, never beyond the absolute expiry.
    sess:sub:{subject}    set: the subject's session IDs, so all of them can be ended at once.

Tokens are encrypted with the session ID as context (see crypto.py), so stored tokens cannot be
moved between sessions. Anything that fails to load cleanly is deleted rather than half-used.
"""

import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from remitops.identity.crypto import DecryptionError, TokenCipher

ID_BYTES = 32  # 256 bits; secrets.token_urlsafe(32) gives 43 base64url characters
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{43}")

# Slides the idle timeout and records the visit, only if the session still exists: a session
# that expires between reading and touching must not come back as a fragment without a TTL.
_TOUCH = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    redis.call('HSET', KEYS[1], 'last_seen_at', ARGV[1])
    redis.call('EXPIRE', KEYS[1], ARGV[2])
    return 1
end
return 0
"""


def _text(value: bytes | str) -> str:
    """Redis replies are bytes, or str on a client made with decode_responses=True."""
    return value.decode() if isinstance(value, bytes) else value


def _raw(value: bytes | str) -> bytes:
    return value if isinstance(value, bytes) else value.encode()


def session_key(session_id: str) -> str:
    return f"sess:{session_id}"


def subject_key(subject: str) -> str:
    return f"sess:sub:{subject}"


@dataclass(frozen=True)
class Tokens:
    """The user's tokens from Keycloak. Stored only encrypted; never sent to the browser."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    id_token: str = field(repr=False)
    expires_at: int  # when the access token expires, in seconds since the epoch

    def to_json(self) -> bytes:
        return json.dumps(asdict(self)).encode()

    @classmethod
    def from_json(cls, data: bytes) -> "Tokens":
        return cls(**json.loads(data))


@dataclass(frozen=True)
class Session:
    # The ID and the CSRF token are credentials: kept out of repr, so out of logs and tracebacks.
    session_id: str = field(repr=False)
    subject: str
    roles: frozenset[str]
    teams: frozenset[str]
    tokens: Tokens = field(repr=False)
    csrf_token: str = field(repr=False)
    created_at: int
    absolute_expiry: int


class SessionStore:
    def __init__(
        self,
        redis: Redis,
        cipher: TokenCipher,
        *,
        idle_timeout_seconds: int,
        absolute_timeout_seconds: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._cipher = cipher
        self._idle = idle_timeout_seconds
        self._absolute = absolute_timeout_seconds
        self._clock = clock
        self._touch = redis.register_script(_TOUCH)

    async def create(
        self, *, subject: str, roles: frozenset[str], teams: frozenset[str], tokens: Tokens
    ) -> Session:
        now = int(self._clock())
        session = Session(
            session_id=secrets.token_urlsafe(ID_BYTES),
            subject=subject,
            roles=roles,
            teams=teams,
            tokens=tokens,
            csrf_token=secrets.token_urlsafe(ID_BYTES),
            created_at=now,
            absolute_expiry=now + self._absolute,
        )
        sid = session.session_id
        fields: dict[FieldT, EncodableT] = {
            "subject": subject,
            "roles": json.dumps(sorted(roles)),
            "teams": json.dumps(sorted(teams)),
            "tokens": self._cipher.encrypt(tokens.to_json(), context=sid.encode()),
            "csrf_token": session.csrf_token,
            "created_at": now,
            "last_seen_at": now,
            "absolute_expiry": session.absolute_expiry,
        }
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(session_key(sid), mapping=fields)
            pipe.expire(session_key(sid), self._ttl(now, session.absolute_expiry))
            pipe.sadd(subject_key(subject), sid)
            await pipe.execute()
        return session

    async def load(self, session_id: str) -> Session | None:
        """The live session with this ID, with its idle timeout restarted; else None."""
        if not SESSION_ID.fullmatch(session_id):
            return None  # never let a cookie's content shape a Redis key
        reply = await self._redis.hgetall(session_key(session_id))
        if not reply:
            return None
        data = {_text(name): value for name, value in reply.items()}
        now = int(self._clock())
        try:
            subject = _text(data["subject"])
            absolute_expiry = int(data["absolute_expiry"])
            if now >= absolute_expiry:
                await self._remove(session_id, subject)
                return None
            plaintext = self._cipher.decrypt(_raw(data["tokens"]), context=session_id.encode())
            session = Session(
                session_id=session_id,
                subject=subject,
                roles=frozenset(json.loads(data["roles"])),
                teams=frozenset(json.loads(data["teams"])),
                tokens=Tokens.from_json(plaintext),
                csrf_token=_text(data["csrf_token"]),
                created_at=int(data["created_at"]),
                absolute_expiry=absolute_expiry,
            )
        except (DecryptionError, KeyError, ValueError, TypeError):
            # Tampered, copied from another session, or incomplete: never half-use it.
            await self._remove(session_id, _text(data.get("subject", "")))
            return None
        touched = await self._touch(
            keys=[session_key(session_id)], args=[now, self._ttl(now, absolute_expiry)]
        )
        return session if touched == 1 else None

    async def delete(self, session_id: str) -> None:
        if not SESSION_ID.fullmatch(session_id):
            return
        subject = await self._redis.hget(session_key(session_id), "subject")
        await self._remove(session_id, _text(subject) if subject else "")

    async def delete_all_for_subject(self, subject: str) -> int:
        """End every session of a subject (back-channel logout). Returns how many were live."""
        members = await self._redis.smembers(subject_key(subject))
        keys = [session_key(_text(member)) for member in members]
        async with self._redis.pipeline(transaction=True) as pipe:
            if keys:
                pipe.delete(*keys)
            pipe.delete(subject_key(subject))
            results = await pipe.execute()
        return int(results[0]) if keys else 0

    async def _remove(self, session_id: str, subject: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.delete(session_key(session_id))
            if subject:
                pipe.srem(subject_key(subject), session_id)
            await pipe.execute()

    def _ttl(self, now: int, absolute_expiry: int) -> int:
        """The idle timeout, cut short so the key never outlives the absolute expiry."""
        return max(1, min(self._idle, absolute_expiry - now))
