"""Server-side sessions in Redis. The browser holds only the session ID, never a token.

    sess:{session_id}     hash: subject, roles, teams, encrypted tokens, CSRF token, timestamps,
                          and the Keycloak session it came from.
                          Its TTL is the idle timeout, never beyond the absolute expiry.
    sess:sub:{subject}    set: the subject's session IDs, so all of them can be ended at once.
    sess:{id}:next        after a refresh: the session's new ID, kept for a short handover.
    sess:{id}:refresh     the refresh lock: only its holder refreshes this session's tokens.

A refresh moves the session to a new ID. Steps that must not be interrupted by another request
are Lua scripts, which Redis runs one at a time.

Tokens are encrypted with the session ID as context (see crypto.py), so stored tokens cannot be
moved between sessions. Anything that fails to load cleanly is deleted rather than half-used.
"""

import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace

from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT

from remitops.identity.crypto import DecryptionError, TokenCipher

ID_BYTES = 32  # 256 bits; secrets.token_urlsafe(32) gives 43 base64url characters
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{43}")
# How long an old ID still leads to its session after a refresh: requests already on their way
# carry it, and a browser may have missed the answer with the new cookie.
HANDOVER_SECONDS = 30
# A crashed lock holder blocks refreshes for at most this long. A refresh must finish within it.
LOCK_SECONDS = 10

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

# Replaces the old record with the new one, only if the old one still exists: a refresh that
# finishes after a sign-out must not bring the session back.
_ROTATE = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 0
end
redis.call('HSET', KEYS[2], unpack(ARGV, 5))
redis.call('EXPIRE', KEYS[2], ARGV[3])
redis.call('DEL', KEYS[1])
redis.call('SREM', KEYS[3], ARGV[1])
redis.call('SADD', KEYS[3], ARGV[2])
redis.call('SET', KEYS[4], ARGV[2], 'EX', ARGV[4])
return 1
"""

# Ends the subject's sessions that came from one Keycloak session, or all of them if none is named.
# A session whose origin is unknown ends too: it may be the one that was signed out. Reads the
# index and deletes in one step, so a session being rotated cannot slip through.
_END_FOR_SUBJECT = """
local ended = 0
for _, session_id in ipairs(redis.call('SMEMBERS', KEYS[1])) do
    local key = 'sess:' .. session_id
    local origin = redis.call('HGET', key, 'keycloak_session')
    if ARGV[1] == '' or not origin or origin == '' or origin == ARGV[1] then
        ended = ended + redis.call('DEL', key)
        redis.call('SREM', KEYS[1], session_id)
    end
end
return ended
"""

_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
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


def handover_key(session_id: str) -> str:
    return f"sess:{session_id}:next"


def lock_key(session_id: str) -> str:
    return f"sess:{session_id}:refresh"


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
    keycloak_session: str | None  # the Keycloak session it came from; None if unknown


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
        self._rotate = redis.register_script(_ROTATE)
        self._end_for_subject = redis.register_script(_END_FOR_SUBJECT)
        self._unlock = redis.register_script(_UNLOCK)

    async def create(
        self,
        *,
        subject: str,
        roles: frozenset[str],
        teams: frozenset[str],
        tokens: Tokens,
        keycloak_session: str | None = None,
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
            keycloak_session=keycloak_session,
        )
        sid = session.session_id
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(session_key(sid), mapping=self._record(session, now))
            pipe.expire(session_key(sid), self._ttl(now, session.absolute_expiry))
            pipe.sadd(subject_key(subject), sid)
            await pipe.execute()
        return session

    async def load(self, session_id: str) -> Session | None:
        """The live session with this ID, with its idle timeout restarted; else None.

        An ID replaced moments ago leads to the session under its new ID, so compare
        ``session_id`` on the result with the ID that was asked for.
        """
        if not SESSION_ID.fullmatch(session_id):
            return None  # never let a cookie's content shape a Redis key
        current: str | None = session_id
        while current:
            session = await self._load_record(current)
            if session is not None:
                return session
            current = await self._replacement(current)
        return None

    async def rotate(
        self, session: Session, *, roles: frozenset[str], teams: frozenset[str], tokens: Tokens
    ) -> Session | None:
        """Move a session to a new ID with refreshed contents; None if it has ended meanwhile.

        The absolute expiry stays: refreshing never makes a session last longer than 8 hours. The
        CSRF token stays too, so pages that are already open keep working.
        """
        now = int(self._clock())
        old_id, new_id = session.session_id, secrets.token_urlsafe(ID_BYTES)
        rotated = replace(session, session_id=new_id, roles=roles, teams=teams, tokens=tokens)
        args: list[EncodableT] = [
            old_id,
            new_id,
            self._ttl(now, session.absolute_expiry),
            HANDOVER_SECONDS,
        ]
        for name, value in self._record(rotated, now).items():
            args += [name, value]
        moved = await self._rotate(
            keys=[
                session_key(old_id),
                session_key(new_id),
                subject_key(session.subject),
                handover_key(old_id),
            ],
            args=args,
        )
        return rotated if moved == 1 else None

    async def lock(self, session_id: str) -> str | None:
        """Take this session's refresh lock. Returns the owner to unlock with, or None if held."""
        owner = secrets.token_urlsafe(16)
        taken = await self._redis.set(lock_key(session_id), owner, nx=True, ex=LOCK_SECONDS)
        return owner if taken else None

    async def unlock(self, session_id: str, owner: str) -> None:
        """Release the lock, unless it expired and now belongs to someone else."""
        await self._unlock(keys=[lock_key(session_id)], args=[owner])

    async def _load_record(self, session_id: str) -> Session | None:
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
                keycloak_session=_text(data.get("keycloak_session", "")) or None,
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
        """End a session, also when it has just moved on to a new ID."""
        if not SESSION_ID.fullmatch(session_id):
            return
        current: str | None = session_id
        while current:
            subject = await self._redis.hget(session_key(current), "subject")
            await self._remove(current, _text(subject) if subject else "")
            # Looked up only now: a refresh either finished before the removal, and its new ID is
            # found here, or finds the record gone and gives up.
            current = await self._replacement(current)

    async def delete_all_for_subject(self, subject: str) -> int:
        """End every session of a subject. Returns how many were live."""
        return int(await self._end_for_subject(keys=[subject_key(subject)], args=[""]))

    async def delete_by_keycloak_session(self, subject: str, keycloak_session: str) -> int:
        """End the subject's sessions that came from this Keycloak session, or may have."""
        return int(
            await self._end_for_subject(keys=[subject_key(subject)], args=[keycloak_session])
        )

    async def _replacement(self, session_id: str) -> str | None:
        """The ID this one was replaced by, during the handover."""
        new_id = await self._redis.get(handover_key(session_id))
        return _text(new_id) if new_id else None

    def _record(self, session: Session, now: int) -> dict[FieldT, EncodableT]:
        """What is stored for a session. Its tokens are encrypted for its ID, and only for it."""
        context = session.session_id.encode()
        return {
            "subject": session.subject,
            "roles": json.dumps(sorted(session.roles)),
            "teams": json.dumps(sorted(session.teams)),
            "tokens": self._cipher.encrypt(session.tokens.to_json(), context=context),
            "csrf_token": session.csrf_token,
            "created_at": session.created_at,
            "last_seen_at": now,
            "absolute_expiry": session.absolute_expiry,
            "keycloak_session": session.keycloak_session or "",
        }

    async def _remove(self, session_id: str, subject: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.delete(session_key(session_id))
            if subject:
                pipe.srem(subject_key(subject), session_id)
            await pipe.execute()

    def _ttl(self, now: int, absolute_expiry: int) -> int:
        """The idle timeout, cut short so the key never outlives the absolute expiry."""
        return max(1, min(self._idle, absolute_expiry - now))
