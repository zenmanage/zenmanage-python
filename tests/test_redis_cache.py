"""The Redis caches, against a real Redis (ZEN-1062).

Set ``ZENMANAGE_TEST_REDIS_URL`` to run them, for example to ``redis://127.0.0.1:6379/0``. They only
touch entries of their own. In CI they fail without it.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import multiprocessing
import os
import socket
import sys
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import redis
import redis.asyncio
from rule_loading import (
    CACHE_KEY,
    DAY,
    HOUR,
    AsyncCalls,
    Calls,
    Clock,
    FakeApi,
    ProblemLog,
    SyncCalls,
    assert_colors,
    managers_of,
)

from zenmanage import (
    AsyncRedisCache,
    AsyncZenmanage,
    ConfigBuilder,
    ConfigurationError,
    RedisCache,
    Zenmanage,
)
from zenmanage.rules_cache_key import rules_cache_key


@pytest.fixture(params=["sync", "async"])
def calls(request: pytest.FixtureRequest) -> Iterator[Calls]:
    made: Calls = SyncCalls() if request.param == "sync" else AsyncCalls()
    yield made
    made.close()


@pytest.fixture
def redis_url() -> str:
    url = os.environ.get("ZENMANAGE_TEST_REDIS_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("ZENMANAGE_TEST_REDIS_URL is not set")
        pytest.skip("ZENMANAGE_TEST_REDIS_URL is not set")
    return url


class Store:
    """The Redis as the test sees it, apart from the SDK, and the caches that the test opens."""

    def __init__(self, calls: Calls, url: str) -> None:
        self.url = url
        self.prefix = f"test-{uuid.uuid4().hex}:"
        self.client = redis.Redis.from_url(url, decode_responses=True)
        self.client.ping()
        self._calls = calls
        self._opened: list[Any] = []

    def open(self, url: str = "", **options: Any) -> Any:
        """A cache, as each process makes one. With the test's own prefix unless it gives one."""
        cache = cache_for(self._calls, url or self.url, **{"prefix": self.prefix, **options})
        self._opened.append(cache)
        return cache

    def names(self) -> set[str]:
        return set(self.client.scan_iter(match=self.prefix + "*"))

    def close(self) -> None:
        for cache in self._opened:
            close(self._calls, cache)
        for name in self.names():
            self.client.delete(name)
        self.client.close()


@pytest.fixture
def store(calls: Calls, redis_url: str) -> Iterator[Store]:
    made = Store(calls, redis_url)
    yield made
    made.close()


@pytest.fixture
def silent_url() -> Iterator[str]:
    """A server that accepts connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"


@pytest.fixture
def closed_url() -> str:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    return f"redis://:hunter2@127.0.0.1:{port}/0"


def cache_for(calls: Calls, url: str, **options: Any) -> Any:
    return (RedisCache if calls.kind == "sync" else AsyncRedisCache)(url, **options)


def finish(calls: Calls, answer: Any) -> Any:
    """The answer of a cache, awaited if it is the async one."""
    if not inspect.isawaitable(answer):
        return answer
    assert isinstance(calls, AsyncCalls)

    async def wait() -> Any:
        return await answer

    return calls.run(wait())


def close(calls: Calls, cache: Any) -> None:
    finish(calls, cache.close() if calls.kind == "sync" else cache.aclose())


# --- The cases that every SDK has ---


def test_two_clients_share_one_entry(calls: Calls, store: Store) -> None:
    first, second = FakeApi(), FakeApi()
    assert_colors(calls, managers_of(calls.manager(first, cache=store.open())), "1")
    assert_colors(calls, managers_of(calls.manager(second, cache=store.open())), "1")
    assert (first.asked, second.asked) == (1, 0)
    assert store.names() == {store.prefix + CACHE_KEY}


def test_two_environments_do_not_read_each_others_rules(calls: Calls, store: Store) -> None:
    api = FakeApi()
    one = calls.manager(api, cache=store.open(), token="srv_one")
    two = calls.manager(api, cache=store.open(), token="srv_two")
    assert_colors(calls, [one], "1")
    assert_colors(calls, [two], "2")
    assert_colors(calls, [calls.manager(api, cache=store.open(), token="srv_one")], "1")
    assert store.names() == {
        store.prefix + rules_cache_key("https://api.zenmanage.com", token)
        for token in ("srv_one", "srv_two")
    }


def test_flags_evaluate_when_redis_is_down(calls: Calls, closed_url: str) -> None:
    log = ProblemLog()
    cache = cache_for(calls, closed_url)
    started = time.monotonic()
    assert_colors(calls, managers_of(calls.manager(FakeApi(), cache=cache, logger=log)), "1")
    assert time.monotonic() - started < 1
    assert [entry.split(":")[0] for entry in log.entries] == [
        "Failed to read the rules from the cache",
        "Failed to save the rules to the cache",
    ]
    assert "hunter2" not in "".join(log.entries)
    close(calls, cache)


@pytest.mark.parametrize("limit", [None, 0.2])
def test_flags_evaluate_when_redis_never_answers(
    calls: Calls, silent_url: str, limit: Any
) -> None:
    """A load waits for one time limit, not for one after another."""
    log = ProblemLog()
    options = {} if limit is None else {"timeout_seconds": limit}
    cache = cache_for(calls, silent_url, **options)
    started = time.monotonic()
    assert_colors(calls, managers_of(calls.manager(FakeApi(), cache=cache, logger=log)), "1")
    expected = limit or 2
    assert expected * 0.9 <= time.monotonic() - started < expected + 0.9
    assert len(log.entries) == 1
    assert "Failed to read the rules from the cache" in log.entries[0]
    close(calls, cache)


def test_a_refresh_waits_once_for_a_redis_that_never_answers(calls: Calls, silent_url: str) -> None:
    """It asks the API first, and then looks for newer rules before it saves its own."""
    cache = cache_for(calls, silent_url, timeout_seconds=0.3)
    manager = calls.manager(FakeApi(), cache=cache)
    started = time.monotonic()
    calls.refresh(manager)
    assert time.monotonic() - started < 0.55
    assert_colors(calls, managers_of(manager), "1")
    close(calls, cache)


def test_clear_leaves_other_entries_alone(calls: Calls, store: Store) -> None:
    other = store.prefix + "sessions"
    store.client.set(other, "1")
    cache = store.open()
    assert_colors(calls, [calls.manager(FakeApi(), cache=cache)], "1")
    assert store.names() == {store.prefix + CACHE_KEY, other}

    finish(calls, store.open().clear())  # This one has neither read nor written an entry.
    assert store.names() == {store.prefix + CACHE_KEY, other}
    finish(calls, cache.clear())
    assert store.names() == {other}


def test_saved_rules_serve_a_restart_in_an_outage(calls: Calls, clock: Clock, store: Store) -> None:
    assert_colors(calls, [calls.manager(FakeApi(), cache=store.open())], "1")
    clock.advance(HOUR + 1)
    api = FakeApi(status=500)
    assert_colors(calls, managers_of(calls.manager(api, cache=store.open())), "1")
    assert api.asked == 3  # the API is asked first


@pytest.mark.parametrize("ttl", [HOUR, 0])
def test_the_entry_is_kept_for_30_days_past_the_ttl(calls: Calls, store: Store, ttl: int) -> None:
    assert_colors(calls, [calls.manager(FakeApi(), ttl, store.open())], "1")
    left = store.client.ttl(store.prefix + CACHE_KEY)
    assert ttl + 30 * DAY - 10 <= left <= ttl + 30 * DAY


# --- The caches by themselves ---


def test_what_a_cache_does(calls: Calls, store: Store) -> None:
    cache = store.open()
    assert finish(calls, cache.get("a")) is None
    assert finish(calls, cache.has("a")) is False

    finish(calls, cache.set("a", "caf\u00e9", 60))
    assert finish(calls, cache.get("a")) == "caf\u00e9"
    assert finish(calls, cache.has("a")) is True
    assert store.client.get(store.prefix + "a") == "caf\u00e9"
    assert 50 < store.client.ttl(store.prefix + "a") <= 60

    finish(calls, cache.set("b", "1"))
    assert store.client.ttl(store.prefix + "b") == -1

    finish(calls, cache.delete("a"))
    assert store.names() == {store.prefix + "b"}


def test_there_is_no_prefix_by_default(calls: Calls, redis_url: str) -> None:
    key = f"test-{uuid.uuid4().hex}"
    cache = cache_for(calls, redis_url)
    finish(calls, cache.set(key, "1", 60))
    with redis.Redis.from_url(redis_url) as client:
        assert client.get(key) == b"1"
        finish(calls, cache.clear())
        assert client.get(key) is None
    close(calls, cache)


async def _async_client(url: str, **options: Any) -> redis.asyncio.Redis:
    """Made on the event loop, which Python 3.9 needs."""
    return redis.asyncio.Redis.from_url(url, **options)


@pytest.mark.parametrize("decodes", [False, True])
def test_a_client_of_the_app_is_used_and_stays_open(
    calls: Calls, store: Store, decodes: bool
) -> None:
    if calls.kind == "sync":
        client: Any = redis.Redis.from_url(store.url, decode_responses=decodes)
    else:
        client = finish(calls, _async_client(store.url, decode_responses=decodes))
    cache = (RedisCache if calls.kind == "sync" else AsyncRedisCache)(client, prefix=store.prefix)
    assert_colors(calls, [calls.manager(FakeApi(), cache=cache)], "1")
    close(calls, cache)
    assert store.prefix + CACHE_KEY in store.names()
    assert finish(calls, client.ping())
    finish(calls, client.close() if calls.kind == "sync" else client.aclose())


def test_errors_are_raised(calls: Calls, closed_url: str, silent_url: str) -> None:
    down = cache_for(calls, closed_url)
    silent = cache_for(calls, silent_url, timeout_seconds=0.05)
    for call in ("get", "has", "delete"):
        with pytest.raises(redis.ConnectionError):
            finish(calls, getattr(down, call)("a"))
        with pytest.raises(TimeoutError, match=r"\w"):
            finish(calls, getattr(silent, call)("a"))
    with pytest.raises(redis.ConnectionError):
        finish(calls, down.set("a", "1", 60))
    with pytest.raises(redis.ConnectionError):
        finish(calls, down.clear())
    close(calls, down)
    close(calls, silent)


@pytest.mark.parametrize("kind", [RedisCache, AsyncRedisCache])
@pytest.mark.parametrize("url", ["http://localhost", "redis://:hunter2/@localhost:6379/0"])
def test_a_url_that_cannot_be_used(kind: Any, url: str) -> None:
    with pytest.raises(ConfigurationError) as raised:
        kind(url)
    assert "hunter2" not in str(raised.value)
    assert raised.value.__suppress_context__


def test_the_wrong_kind_of_client() -> None:
    sync_client, async_client = redis.Redis(), asyncio.run(_async_client("redis://localhost"))
    with pytest.raises(ConfigurationError, match="redis.Redis client"):
        RedisCache(async_client)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="redis.asyncio.Redis client"):
        AsyncRedisCache(sync_client)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="socket_timeout"):
        RedisCache(sync_client, timeout_seconds=1)


def _copy_in_another_process(cache: Any) -> None:
    if isinstance(cache, RedisCache):
        cache.set("copy", cache.get("a") or "", 60)
        return

    async def copy() -> None:
        await cache.set("copy", await cache.get("a"), 60)

    asyncio.run(copy())


def test_a_cache_goes_to_another_process(calls: Calls, store: Store) -> None:
    """Its connections stay here, and the other process opens its own."""
    cache = store.open()
    finish(calls, cache.set("a", "1", 60))
    process = multiprocessing.get_context("spawn").Process(
        target=_copy_in_another_process, args=(cache,)
    )
    process.start()
    process.join(60)
    if process.is_alive():
        process.kill()
        process.join()
    assert process.exitcode == 0
    assert finish(calls, cache.get("copy")) == "1"


def test_a_time_limit_in_the_url_wins(silent_url: str) -> None:
    cache = RedisCache(silent_url + "?socket_timeout=0.1", timeout_seconds=5)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        cache.get("a")
    assert time.monotonic() - started < 1


# --- The clients ---


def _config(cache: Any) -> Any:
    builder = ConfigBuilder.create().with_environment_token("srv_test")
    return builder.with_usage_reporting(False).with_cache(cache).build()


def test_the_sync_client_refuses_an_async_cache() -> None:
    with pytest.raises(ConfigurationError, match="AsyncZenmanage"):
        Zenmanage(_config(AsyncRedisCache("redis://localhost")))


def test_a_slow_redis_does_not_block_the_event_loop(silent_url: str) -> None:
    calls = AsyncCalls()
    cache = AsyncRedisCache(silent_url, timeout_seconds=0.5)
    manager = calls.manager(FakeApi(), cache=cache)

    async def longest_pause() -> float:
        load = asyncio.ensure_future(manager.single("color"))
        longest, last = 0.0, time.monotonic()
        while not load.done():
            await asyncio.sleep(0.005)
            now = time.monotonic()
            longest, last = max(longest, now - last), now
        assert (await load).as_string() == "1"
        await cache.aclose()
        return longest

    assert calls.run(longest_pause()) < 0.3
    calls.close()


def test_one_async_client_on_one_event_loop_after_another(redis_url: str) -> None:
    prefix = f"test-{uuid.uuid4().hex}:"
    cache = AsyncRedisCache(redis_url, prefix=prefix)
    client = AsyncZenmanage(_config(cache))

    async def use(last: bool) -> None:
        await client.flags()._rules._cache.set("a", "1", 60)
        assert await cache.get("a") == "1"
        if last:
            await cache.clear()
            await cache.aclose()

    for last in (False, False, True):
        asyncio.run(use(last))
    assert cache._clients == {}


def test_the_sdk_works_without_the_redis_package(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name.split(".")[0] in ("redis", "zenmanage"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "redis", None)  # As if it isn't installed.

    sdk = importlib.import_module("zenmanage")
    assert sdk.RedisCache is not RedisCache
    sdk.Zenmanage(sdk.ConfigBuilder.create().with_environment_token("srv_test").build())
    for cache in (sdk.RedisCache, sdk.AsyncRedisCache):
        with pytest.raises(sdk.ConfigurationError) as raised:
            cache("redis://localhost")
        assert str(raised.value) == (
            f"{cache.__name__} needs the redis package. "
            'Install it with: pip install "zenmanage[redis]"'
        )
