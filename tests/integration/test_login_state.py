"""The login state in a real Redis: what ties a callback to the login that started it.

Each login stores its state, nonce, PKCE verifier and return path under login:{state} for five
minutes. The callback takes it out in one atomic step, so a replayed callback finds nothing.
"""

import asyncio

import pytest
from redis.asyncio import Redis

from remitops.identity.login import LoginStateStore, login_key, pkce_challenge

pytestmark = pytest.mark.integration


@pytest.fixture
def store(redis_client: Redis) -> LoginStateStore:
    return LoginStateStore(redis_client, ttl_seconds=300)


async def test_a_login_is_stored_for_five_minutes(
    store: LoginStateStore, redis_client: Redis
) -> None:
    login = await store.begin("/incidents")

    ttl = await redis_client.ttl(login_key(login.state))

    assert 298 <= ttl <= 300


async def test_a_login_has_distinct_secrets(store: LoginStateStore) -> None:
    login = await store.begin("/")

    assert len({login.state, login.nonce, login.verifier}) == 3
    assert login.challenge == pkce_challenge(login.verifier)


async def test_the_callback_gets_back_exactly_what_the_login_stored(store: LoginStateStore) -> None:
    login = await store.begin("/incidents/42")

    assert await store.consume(login.state) == login


async def test_a_state_can_be_used_only_once(store: LoginStateStore, redis_client: Redis) -> None:
    login = await store.begin("/")
    await store.consume(login.state)

    assert await store.consume(login.state) is None
    assert await redis_client.exists(login_key(login.state)) == 0


async def test_concurrent_callbacks_with_one_state_succeed_once(store: LoginStateStore) -> None:
    # Two racing requests carrying the same state: exactly one may continue the login.
    login = await store.begin("/")

    results = await asyncio.gather(*(store.consume(login.state) for _ in range(10)))

    assert sum(result is not None for result in results) == 1


async def test_an_unknown_state_finds_nothing(store: LoginStateStore) -> None:
    assert await store.consume("A" * 43) is None


@pytest.mark.parametrize(
    "state",
    ["", "*", "login:*", "a" * 42, "a" * 44, "a" * 42 + ":"],
    ids=["empty", "glob", "key-pattern", "too-short", "too-long", "colon"],
)
async def test_malformed_states_never_reach_redis(
    store: LoginStateStore, redis_client: Redis, state: str
) -> None:
    login = await store.begin("/")

    assert await store.consume(state) is None
    assert await redis_client.exists(login_key(login.state)) == 1  # the real login is untouched


async def test_an_expired_login_cannot_be_completed(redis_client: Redis) -> None:
    store = LoginStateStore(redis_client, ttl_seconds=1)
    login = await store.begin("/")

    await asyncio.sleep(1.5)

    assert await store.consume(login.state) is None


async def test_an_unsafe_return_path_is_stored_as_the_home_page(store: LoginStateStore) -> None:
    login = await store.begin("//evil.example")

    assert login.return_path == "/"
