"""The session store against a real Redis: what a session guarantees, and when it ends.

Sessions live in Redis; the browser holds only the session ID. These tests read Redis directly
to check what is stored, and use a controllable clock so the 8-hour limit is tested without
waiting 8 hours. The idle timeout is also tested with one short, real wait.
"""

import asyncio
import re
import secrets

import pytest
from redis.asyncio import Redis

from remitops.identity.crypto import TokenCipher
from remitops.identity.session import (
    Session,
    SessionStore,
    Tokens,
    session_key,
    subject_key,
)

pytestmark = pytest.mark.integration

IDLE = 30 * 60
ABSOLUTE = 8 * 60 * 60
START = 1_800_000_000
TOKENS = Tokens(
    access_token="access-token-AAA",
    refresh_token="refresh-token-BBB",
    id_token="id-token-CCC",
    expires_at=START + 300,
)
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{43}$")


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = float(START)

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(redis_client: Redis, clock: Clock) -> SessionStore:
    return SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=IDLE,
        absolute_timeout_seconds=ABSOLUTE,
        clock=clock,
    )


async def create(store: SessionStore, subject: str = "user-1") -> Session:
    return await store.create(
        subject=subject,
        roles=frozenset({"responder"}),
        teams=frozenset({"payments"}),
        tokens=TOKENS,
    )


# --- Creating and loading --------------------------------------------------------------------


async def test_a_new_session_has_an_unguessable_id_and_csrf_token(store: SessionStore) -> None:
    session = await create(store)

    assert SESSION_ID.match(session.session_id)  # 43 base64url characters: 256 random bits
    assert SESSION_ID.match(session.csrf_token)
    assert session.csrf_token != session.session_id
    assert session.absolute_expiry == START + ABSOLUTE


async def test_session_ids_are_unique(store: SessionStore) -> None:
    ids = {(await create(store)).session_id for _ in range(50)}

    assert len(ids) == 50


async def test_a_session_loads_as_it_was_created(store: SessionStore) -> None:
    created = await create(store)

    loaded = await store.load(created.session_id)

    assert loaded == created


async def test_unknown_session_ids_load_nothing(store: SessionStore) -> None:
    assert await store.load(secrets.token_urlsafe(32)) is None


@pytest.mark.parametrize(
    "session_id",
    ["", "*", "sess:*", "../" * 15, "a" * 42, "a" * 44, "a" * 42 + ":"],
    ids=["empty", "glob", "key-pattern", "path", "too-short", "too-long", "colon"],
)
async def test_malformed_session_ids_load_nothing(
    store: SessionStore, redis_client: Redis, session_id: str
) -> None:
    await create(store)

    assert await store.load(session_id) is None
    assert await redis_client.dbsize() == 2  # the real session and its subject index, untouched


# --- What is stored --------------------------------------------------------------------------


async def test_no_token_is_stored_in_plain_text(store: SessionStore, redis_client: Redis) -> None:
    session = await create(store)

    fields = await redis_client.hgetall(session_key(session.session_id))
    stored = b"".join(key + value for key, value in fields.items())

    for token in (TOKENS.access_token, TOKENS.refresh_token, TOKENS.id_token):
        assert token.encode() not in stored


async def test_sessions_are_indexed_by_subject(store: SessionStore, redis_client: Redis) -> None:
    first = await create(store)
    second = await create(store)

    members = await redis_client.smembers(subject_key("user-1"))

    assert members == {first.session_id.encode(), second.session_id.encode()}


# --- Idle timeout (30 minutes) ---------------------------------------------------------------


async def test_a_new_session_lives_for_the_idle_timeout(
    store: SessionStore, redis_client: Redis
) -> None:
    session = await create(store)

    ttl = await redis_client.ttl(session_key(session.session_id))

    assert IDLE - 2 <= ttl <= IDLE


async def test_using_a_session_restarts_its_idle_timeout(
    store: SessionStore, redis_client: Redis, clock: Clock
) -> None:
    session = await create(store)
    key = session_key(session.session_id)
    await redis_client.expire(key, 60)  # as if it had been idle for 29 minutes
    clock.now += 29 * 60

    assert await store.load(session.session_id) is not None
    assert IDLE - 2 <= await redis_client.ttl(key) <= IDLE


async def test_an_idle_session_expires(redis_client: Redis) -> None:
    # A real wait: Redis itself must drop the session when its idle time runs out.
    store = SessionStore(
        redis_client,
        TokenCipher(secrets.token_bytes(32)),
        idle_timeout_seconds=1,
        absolute_timeout_seconds=60,
    )
    session = await create(store)

    await asyncio.sleep(1.5)

    assert await store.load(session.session_id) is None


# --- Absolute timeout (8 hours) --------------------------------------------------------------


async def test_a_session_ends_at_its_absolute_expiry_however_active(
    store: SessionStore, redis_client: Redis, clock: Clock
) -> None:
    session = await create(store)
    clock.now += ABSOLUTE

    assert await store.load(session.session_id) is None
    assert await redis_client.exists(session_key(session.session_id)) == 0
    assert await redis_client.sismember(subject_key("user-1"), session.session_id) == 0


async def test_the_idle_timeout_never_extends_past_the_absolute_expiry(
    store: SessionStore, redis_client: Redis, clock: Clock
) -> None:
    session = await create(store)
    clock.now += ABSOLUTE - 100  # 100 seconds of the 8 hours left

    assert await store.load(session.session_id) is not None
    assert await redis_client.ttl(session_key(session.session_id)) <= 100


# --- Tampering -------------------------------------------------------------------------------


async def test_a_tampered_session_is_refused_and_deleted(
    store: SessionStore, redis_client: Redis
) -> None:
    session = await create(store)
    key = session_key(session.session_id)
    sealed = bytearray(await redis_client.hget(key, "tokens") or b"")
    sealed[-1] ^= 0x01
    await redis_client.hset(key, "tokens", bytes(sealed))

    assert await store.load(session.session_id) is None
    assert await redis_client.exists(key) == 0


async def test_tokens_copied_from_another_session_are_refused(
    store: SessionStore, redis_client: Redis
) -> None:
    victim = await create(store, subject="user-1")
    attacker = await create(store, subject="user-2")
    stolen = await redis_client.hget(session_key(victim.session_id), "tokens") or b""
    await redis_client.hset(session_key(attacker.session_id), "tokens", stolen)

    assert await store.load(attacker.session_id) is None


# --- Ending sessions -------------------------------------------------------------------------


async def test_deleting_a_session_removes_it_and_its_index_entry(
    store: SessionStore, redis_client: Redis
) -> None:
    session = await create(store)

    await store.delete(session.session_id)

    assert await store.load(session.session_id) is None
    assert await redis_client.sismember(subject_key("user-1"), session.session_id) == 0


async def test_all_sessions_of_a_subject_can_be_ended_at_once(
    store: SessionStore, redis_client: Redis
) -> None:
    mine = [await create(store, subject="user-1") for _ in range(3)]
    other = await create(store, subject="user-2")

    ended = await store.delete_all_for_subject("user-1")

    assert ended == 3
    for session in mine:
        assert await store.load(session.session_id) is None
    assert await redis_client.exists(subject_key("user-1")) == 0
    assert await store.load(other.session_id) is not None
