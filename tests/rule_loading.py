"""What the tests of loading the rules share: a clock and an API that the test controls, and one way
to call the sync and the async manager.

Nothing here waits for time to pass. A call that has to wait for something is started with
``begin()``, which returns once the call is waiting or has ended.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional, Union

import pytest

from zenmanage import Context, DefaultsCollection, FetchRulesError, Flag, InMemoryCache
from zenmanage.api_client import ApiClient
from zenmanage.async_api_client import AsyncApiClient
from zenmanage.async_flag_manager import AsyncFlagManager
from zenmanage.flag_manager import FlagManager
from zenmanage.rule_engine import RuleEngine
from zenmanage.rules_cache_key import rules_cache_key

HOUR = 3600
DAY = 24 * HOUR
# Only a test that fails gets here.
GIVE_UP_SECONDS = 10

# The key of the managers that the tests make.
TOKEN = "srv_test"
CACHE_KEY = rules_cache_key("https://api.zenmanage.com", TOKEN)

ALICE = Context.single("user", "alice")
BOB = Context.single("user", "bob")


class Clock:
    """Stands in for the ``time`` module in the SDK. Time passes when a test says so."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._passed = 0.0
        self._set_back = 0.0

    def time(self) -> float:
        return 1_800_000_000.0 + self._passed - self._set_back

    def monotonic(self) -> float:
        return 1_000.0 + self._passed

    def sleep(self, seconds: float) -> None:
        """What the API client does between two attempts. It takes no time here."""

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._passed += seconds

    def set_back(self, seconds: float) -> None:
        """What someone does to the clock on the wall. The monotonic one doesn't change."""
        self._set_back += seconds


def use_clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    for name, module in list(sys.modules.items()):
        if name.startswith("zenmanage.") and getattr(module, "time", None) is time:
            monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr("zenmanage.async_api_client.RETRY_DELAY_SECONDS", 0)
    return clock


class Answer:
    def __init__(self, status_code: int, body: object) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        return self._body


def color_file(color: str) -> dict:
    """A rules file with one flag, ``color``."""
    return {
        "version": "2026-01-01",
        "flags": [
            {
                "version": "fla_1",
                "type": "string",
                "key": "color",
                "name": "color",
                "target": {"value": {"value": {"string": color}}},
                "rules": [],
            }
        ],
    }


class FakeApi:
    """The API and the CDN, as the HTTP session of the sync client.

    Every rules file it gives out has the flag ``color``, whose value is how often the API had been
    asked for the rules by then: ``"1"`` for the first request, and so on.

    With status 403 a load that fails is one request, since the SDK doesn't try again. With 500 it
    is three.
    """

    def __init__(self, status: Union[int, Callable[[], int]] = 200) -> None:
        self.status = status
        # Requests for where the rules file is, which every attempt to load it starts with.
        self.asked = 0
        # Whether a request came while another load was not done.
        self.overlapped = False
        # Runs inside every request, where it can raise.
        self.during_request: Callable[[], None] = lambda: None
        self.client = _AsyncFakeApi(self)
        self._lock = threading.Lock()
        self._open = 0
        self._fetching = False
        self._gate = threading.Event()
        self._gate.set()

    def hold(self) -> None:
        """Keep requests waiting until ``release()``."""
        self._gate.clear()

    def release(self) -> None:
        self._gate.set()

    @property
    def is_open(self) -> bool:
        return self._gate.is_set()

    def get(self, url: str, **_: object) -> Answer:
        number = self.arrive(url)
        try:
            self._wait_at_the_gate()
            return self.answer(url, number)
        except BaseException:
            self._fetching = False
            raise
        finally:
            self.leave()

    def _wait_at_the_gate(self) -> None:
        assert self._gate.wait(GIVE_UP_SECONDS), "the test never released the API"

    def arrive(self, url: str) -> int:
        with self._lock:
            is_file = "/rules/" in url
            if self._open or (self._fetching and not is_file):
                self.overlapped = True
            self._open += 1
            if is_file:
                return int(url.rsplit("/", 1)[1])
            self.asked += 1
            return self.asked

    def leave(self) -> None:
        with self._lock:
            self._open -= 1

    def cut_off(self) -> None:
        self._fetching = False

    def answer(self, url: str, number: int) -> Answer:
        self.during_request()
        status = self.status if isinstance(self.status, int) else self.status()
        is_file = "/rules/" in url
        self._fetching = status == 200 and not is_file
        if status != 200:
            return Answer(status, {})
        if is_file:
            return Answer(200, color_file(str(number)))
        return Answer(200, {"data": {"cdn": "https://cdn.test", "path": f"/rules/{number}"}})


class _AsyncFakeApi:
    """The same API, as the HTTP client of the async client. It works on any event loop."""

    def __init__(self, api: FakeApi) -> None:
        self._api = api

    async def get(self, url: str, **_: object) -> Answer:
        number = self._api.arrive(url)
        try:
            await asyncio.sleep(0)
            while not self._api.is_open:
                await asyncio.sleep(0)
            return self._api.answer(url, number)
        except BaseException:
            self._api.cut_off()
            raise
        finally:
            self._api.leave()

    async def aclose(self) -> None:
        pass


class ProblemLog:
    """A logger that keeps what is logged at warning level or above."""

    def __init__(self) -> None:
        self.entries: list[str] = []

    def debug(self, msg: object, *args: object, **_: object) -> None:
        pass

    def info(self, msg: object, *args: object, **_: object) -> None:
        pass

    def warning(self, msg: object, *args: object, **_: object) -> None:
        self.entries.append(str(msg) % args)

    error = warning

    @property
    def loads(self) -> list[str]:
        """The entries that are not about a single attempt."""
        return [entry for entry in self.entries if entry != "Failed to fetch rules"]


def assert_one_warning(log: ProblemLog, served: str, reason: str) -> None:
    """One entry that says that the load failed, why, and what is served instead."""
    assert len(log.loads) == 1, log.entries
    for part in ("Failed", "rules", served, reason):
        assert part in log.loads[0]
    assert all("rules" in entry for entry in log.entries), log.entries


Manager = Any


def copies_of(manager: Manager) -> list[Manager]:
    """A manager's copies: with a context, with defaults, and a copy of a copy."""
    return [
        manager.with_context(ALICE),
        manager.with_defaults(DefaultsCollection()),
        manager.with_context(BOB).with_defaults(DefaultsCollection()),
    ]


def managers_of(manager: Manager) -> list[Manager]:
    """New copies of a manager, and the manager."""
    return [*copies_of(manager), manager]


class Pending:
    """A call that runs beside the test."""

    def ended(self) -> bool:
        raise NotImplementedError

    def result(self) -> Any:
        raise NotImplementedError


class SyncCalls:
    """Calls a ``FlagManager``, on threads when several calls run at the same time."""

    kind = "sync"

    def __init__(self) -> None:
        self._threads: list[threading.Thread] = []

    def manager(
        self,
        api: FakeApi,
        ttl: int = HOUR,
        cache: Any = None,
        logger: Any = None,
        token: str = TOKEN,
    ) -> FlagManager:
        client = ApiClient(token, session=api, enable_usage_reporting=False, logger=logger)  # type: ignore[arg-type]
        cache = InMemoryCache() if cache is None else cache
        return FlagManager(client, cache, RuleEngine(), ttl, logger)

    def single(self, manager: FlagManager, key: str = "color", default: Any = None) -> Flag:
        return manager.single(key, default)

    def color(self, manager: FlagManager) -> str:
        return manager.single("color", "default").as_string()

    def all(self, manager: FlagManager) -> list[Flag]:
        return manager.all()

    def refresh(self, manager: FlagManager) -> None:
        manager.refresh_rules()

    def begin(self, name: str, manager: FlagManager) -> Pending:
        """Start a call. Returns once it waits for something, or has ended."""
        pending = _PendingThread(getattr(self, name), manager)
        self._threads.append(pending.thread)
        pending.settle()
        return pending

    def close(self) -> None:
        for thread in self._threads:
            thread.join(GIVE_UP_SECONDS)
            assert not thread.is_alive(), "a call never ended"


class _PendingThread(Pending):
    def __init__(self, call: Callable[[FlagManager], Any], manager: FlagManager) -> None:
        self._value: Any = None
        self._error: Optional[BaseException] = None

        def run() -> None:
            try:
                self._value = call(manager)
            except BaseException as error:
                self._error = error

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def ended(self) -> bool:
        return not self.thread.is_alive()

    def result(self) -> Any:
        self.thread.join(GIVE_UP_SECONDS)
        assert self.ended(), "the call never ended"
        if self._error is not None:
            raise self._error
        return self._value

    def settle(self) -> None:
        deadline = time.monotonic() + GIVE_UP_SECONDS
        while not (self.ended() or is_waiting(self.thread)):
            assert time.monotonic() < deadline, "the call neither waits nor ends"
            time.sleep(0.0005)


def is_waiting(thread: threading.Thread) -> bool:
    """Whether a thread waits for the API, or in the SDK for the load of another thread."""
    frame = sys._current_frames().get(thread.ident or 0)
    while frame is not None:
        code = frame.f_code
        if code.co_name == "_wait_at_the_gate":
            return True
        if code.co_name == "wait" and code.co_filename.endswith("rule_store.py"):
            return True
        frame = frame.f_back
    return False


class AsyncCalls:
    """Calls an ``AsyncFlagManager`` on an event loop that runs while a call does."""

    kind = "async"

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()

    def manager(
        self,
        api: FakeApi,
        ttl: int = HOUR,
        cache: Any = None,
        logger: Any = None,
        token: str = TOKEN,
    ) -> AsyncFlagManager:
        client = AsyncApiClient(
            token,
            client=api.client,  # type: ignore[arg-type]
            enable_usage_reporting=False,
            logger=logger,
        )
        cache = InMemoryCache() if cache is None else cache
        return AsyncFlagManager(client, cache, RuleEngine(), ttl, logger)

    def run(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        return self.loop.run_until_complete(asyncio.wait_for(coroutine, GIVE_UP_SECONDS))

    def single(self, manager: AsyncFlagManager, key: str = "color", default: Any = None) -> Flag:
        return self.run(manager.single(key, default))

    def color(self, manager: AsyncFlagManager) -> str:
        return self.run(_color(manager))

    def all(self, manager: AsyncFlagManager) -> list[Flag]:
        return self.run(manager.all())

    def refresh(self, manager: AsyncFlagManager) -> None:
        self.run(manager.refresh_rules())

    def begin(self, name: str, manager: AsyncFlagManager) -> Pending:
        """Start a call. Returns once it waits for something, or has ended."""
        call = {"color": _color, "all": lambda m: m.all(), "refresh": lambda m: m.refresh_rules()}
        pending = _PendingTask(self, call[name](manager))
        self.settle()
        return pending

    def settle(self) -> None:
        """Let every task run until it waits for the API, or for another task."""

        async def ticks() -> None:
            for _ in range(20):
                await asyncio.sleep(0)

        self.run(ticks())

    def close(self) -> None:
        tasks = asyncio.all_tasks(self.loop)
        for task in tasks:
            task.cancel()
        if tasks:
            self.loop.run_until_complete(asyncio.wait(tasks))
        self.loop.close()


class AwaitedCache:
    """An async cache, which has another cache behind it and lets other tasks run first."""

    def __init__(self, cache: Any) -> None:
        self.cache = cache

    async def get(self, key: str) -> Optional[str]:
        await asyncio.sleep(0)
        return self.cache.get(key)

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        await asyncio.sleep(0)
        self.cache.set(key, value, ttl_seconds)

    async def has(self, key: str) -> bool:
        await asyncio.sleep(0)
        return self.cache.has(key)

    async def delete(self, key: str) -> None:
        await asyncio.sleep(0)
        self.cache.delete(key)

    async def clear(self) -> None:
        await asyncio.sleep(0)
        self.cache.clear()


class AsyncCacheCalls(AsyncCalls):
    """Calls an ``AsyncFlagManager`` that has to await its cache."""

    def manager(
        self,
        api: FakeApi,
        ttl: int = HOUR,
        cache: Any = None,
        logger: Any = None,
        token: str = TOKEN,
    ) -> AsyncFlagManager:
        awaited = AwaitedCache(InMemoryCache() if cache is None else cache)
        return super().manager(api, ttl, awaited, logger, token)


async def _color(manager: AsyncFlagManager) -> str:
    return (await manager.single("color", "default")).as_string()


class _PendingTask(Pending):
    def __init__(self, calls: AsyncCalls, coroutine: Coroutine[Any, Any, Any]) -> None:
        self._calls = calls
        self.task = calls.loop.create_task(coroutine)

    def ended(self) -> bool:
        return self.task.done()

    def result(self) -> Any:
        async def wait() -> Any:
            return await self.task

        return self._calls.run(wait())


Calls = Union[SyncCalls, AsyncCalls]


def assert_colors(calls: Calls, managers: list[Manager], expected: str) -> None:
    assert [calls.color(manager) for manager in managers] == [expected] * len(managers)


def assert_refresh_fails(calls: Calls, manager: Manager, status: int) -> None:
    with pytest.raises(FetchRulesError) as raised:
        calls.refresh(manager)
    assert raised.value.status_code == status


class ForeverCache(InMemoryCache):
    """A custom cache that doesn't look at the lifetime it is given."""

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        super().set(key, value, 1000 * DAY)


class ApiServer(ThreadingHTTPServer):
    """A real server on this machine, which keeps connections open, as the API does.

    It refuses to say where the rules are, because they can only be on an HTTPS address.
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ApiHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.reports = 0
        # The connection of each request for the rules.
        self.connections: list[object] = []

    def handle_error(self, *_: object) -> None:
        """A client can close a connection whenever it likes."""


class _ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ApiServer

    def do_GET(self) -> None:  # noqa: N802
        self.server.connections.append(self.client_address)
        self._answer(403)

    def do_POST(self) -> None:  # noqa: N802
        self.server.reports += 1
        self._answer(200)

    def _answer(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_: object) -> None:
        pass
