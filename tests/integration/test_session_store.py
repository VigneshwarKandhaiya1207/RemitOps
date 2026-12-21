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
    HANDOVER_SECONDS,
    LOCK_SECONDS,
    Session,
    SessionStore,
    Tokens,
    handover_key,
    lock_key,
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


# --- Ending what Keycloak signed out ----------------------------------------------------------


async def create_from(
    store: SessionStore, keycloak_session: str | None, subject: str = "user-1"
) -> Session:
    return await store.create(
        subject=subject,
        roles=frozenset({"responder"}),
        teams=frozenset({"payments"}),
        tokens=TOKENS,
        keycloak_session=keycloak_session,
    )


async def test_only_sessions_from_that_keycloak_session_end(store: SessionStore) -> None:
    phone = await create_from(store, "kc-phone")
    laptop = await create_from(store, "kc-laptop")
    someone_else = await create_from(store, "kc-phone", subject="user-2")

    ended = await store.delete_by_keycloak_session("user-1", "kc-phone")

    assert ended == 1
    assert await store.load(phone.session_id) is None
    assert await store.load(laptop.session_id) == laptop
    assert await store.load(someone_else.session_id) == someone_else
    # The laptop's session stays listed, so it can still be ended later.
    assert await store.delete_all_for_subject("user-1") == 1


async def test_a_session_whose_keycloak_session_is_unknown_ends_too(store: SessionStore) -> None:
    # It may be the one that was signed out: better one sign-in too many than access left open.
    unknown = await create_from(store, None)

    assert await store.delete_by_keycloak_session("user-1", "kc-phone") == 1
    assert await store.load(unknown.session_id) is None


async def test_a_rotated_session_still_belongs_to_its_keycloak_session(
    store: SessionStore,
) -> None:
    new = await rotate(store, await create_from(store, "kc-phone"))
    assert new is not None

    assert await store.delete_by_keycloak_session("user-1", "kc-laptop") == 0
    assert await store.delete_by_keycloak_session("user-1", "kc-phone") == 1
    assert await store.load(new.session_id) is None


async def test_a_session_being_rotated_cannot_escape_keycloaks_logout(
    store: SessionStore, redis_client: Redis
) -> None:
    for _ in range(50):
        session = await create_from(store, "kc-phone")

        await asyncio.gather(
            rotate(store, session), store.delete_by_keycloak_session("user-1", "kc-phone")
        )

        assert await store.load(session.session_id) is None
        assert await redis_client.exists(subject_key("user-1")) == 0


# --- Moving to a new session ID (after a token refresh) --------------------------------------

NEW_TOKENS = Tokens(
    access_token="access-token-DDD",
    refresh_token="refresh-token-EEE",
    id_token="id-token-FFF",
    expires_at=START + 600,
)


async def rotate(store: SessionStore, session: Session) -> Session | None:
    return await store.rotate(
        session, roles=frozenset({"viewer"}), teams=frozenset({"storefront"}), tokens=NEW_TOKENS
    )


async def test_rotation_gives_a_new_id_with_the_new_tokens_and_roles(store: SessionStore) -> None:
    old = await create(store)

    new = await rotate(store, old)

    assert new is not None
    assert SESSION_ID.match(new.session_id)
    assert new.session_id != old.session_id
    assert new.roles == frozenset({"viewer"})
    assert new.teams == frozenset({"storefront"})
    assert new.tokens == NEW_TOKENS
    assert await store.load(new.session_id) == new


async def test_rotation_keeps_the_csrf_token_and_the_8_hour_limit(
    store: SessionStore, redis_client: Redis, clock: Clock
) -> None:
    old = await create(store)
    clock.now += ABSOLUTE - 100  # 100 seconds of the 8 hours left

    new = await rotate(store, old)

    assert new is not None
    assert new.csrf_token == old.csrf_token  # pages already open keep working
    assert new.created_at == old.created_at
    assert new.absolute_expiry == old.absolute_expiry
    assert await redis_client.ttl(session_key(new.session_id)) <= 100


async def test_rotation_leaves_only_the_new_record(
    store: SessionStore, redis_client: Redis
) -> None:
    old = await create(store)

    new = await rotate(store, old)

    assert new is not None
    assert await redis_client.exists(session_key(old.session_id)) == 0
    assert await redis_client.smembers(subject_key("user-1")) == {new.session_id.encode()}
    fields = await redis_client.hgetall(session_key(new.session_id))
    assert NEW_TOKENS.refresh_token.encode() not in b"".join(fields.values())


async def test_the_old_id_leads_to_the_new_session_for_a_short_time(
    store: SessionStore, redis_client: Redis
) -> None:
    # Requests sent before the browser received the new cookie still carry the old ID.
    old = await create(store)
    new = await rotate(store, old)

    assert await store.load(old.session_id) == new
    ttl = await redis_client.ttl(handover_key(old.session_id))
    assert HANDOVER_SECONDS - 2 <= ttl <= HANDOVER_SECONDS == 30


async def test_the_old_id_is_worthless_after_the_handover(
    store: SessionStore, redis_client: Redis
) -> None:
    old = await create(store)
    new = await rotate(store, old)
    await redis_client.pexpire(handover_key(old.session_id), 1)  # instead of waiting 30 seconds
    await asyncio.sleep(0.05)

    assert new is not None
    assert await store.load(old.session_id) is None
    assert await store.load(new.session_id) == new


async def test_a_session_that_has_ended_cannot_be_rotated(
    store: SessionStore, redis_client: Redis
) -> None:
    # The user signed out while the refresh was waiting for Keycloak.
    old = await create(store)
    await store.delete(old.session_id)

    assert await rotate(store, old) is None
    assert await redis_client.dbsize() == 0


async def test_a_request_during_a_rotation_is_never_signed_out(store: SessionStore) -> None:
    for _ in range(50):
        old = await create(store)

        loaded = await asyncio.gather(
            store.load(old.session_id),
            rotate(store, old),
            store.load(old.session_id),
            store.load(old.session_id),
        )

        assert None not in loaded


async def test_signing_out_with_the_old_id_ends_the_new_session(store: SessionStore) -> None:
    old = await create(store)
    new = await rotate(store, old)
    assert new is not None

    await store.delete(old.session_id)

    assert await store.load(new.session_id) is None
    assert await store.load(old.session_id) is None


async def test_no_session_survives_being_rotated_while_all_are_ended(
    store: SessionStore, redis_client: Redis
) -> None:
    for _ in range(50):
        sessions = [await create(store) for _ in range(3)]

        await asyncio.gather(
            rotate(store, sessions[0]),
            store.delete_all_for_subject("user-1"),
            rotate(store, sessions[1]),
            rotate(store, sessions[2]),
        )

        assert await redis_client.exists(subject_key("user-1")) == 0
        for session in sessions:
            assert await store.load(session.session_id) is None


# --- The refresh lock ------------------------------------------------------------------------


async def test_only_one_request_gets_the_refresh_lock(store: SessionStore) -> None:
    session = await create(store)

    owners = await asyncio.gather(*(store.lock(session.session_id) for _ in range(10)))

    assert len([owner for owner in owners if owner is not None]) == 1


async def test_a_released_lock_can_be_taken_again(store: SessionStore) -> None:
    session = await create(store)
    owner = await store.lock(session.session_id)
    assert owner is not None

    await store.unlock(session.session_id, owner)

    assert await store.lock(session.session_id) is not None


async def test_a_lock_expires_if_its_owner_never_releases_it(
    store: SessionStore, redis_client: Redis
) -> None:
    # The process holding it crashed: the session must not be stuck.
    session = await create(store)
    await store.lock(session.session_id)

    ttl = await redis_client.ttl(lock_key(session.session_id))

    assert LOCK_SECONDS - 2 <= ttl <= LOCK_SECONDS == 10


async def test_only_its_owner_can_release_a_lock(store: SessionStore, redis_client: Redis) -> None:
    # A slow request whose lock expired must not release the lock of the request after it.
    session = await create(store)
    slow = await store.lock(session.session_id)
    assert slow is not None
    await redis_client.delete(lock_key(session.session_id))  # it expired
    assert await store.lock(session.session_id) is not None

    await store.unlock(session.session_id, slow)

    assert await store.lock(session.session_id) is None  # still held
