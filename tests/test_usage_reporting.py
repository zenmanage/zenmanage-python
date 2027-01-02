"""Usage reports are sent in the background: they never delay or fail an evaluation."""

from __future__ import annotations

import asyncio
import atexit
import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, Optional

import pytest

from zenmanage import AsyncZenmanage, ConfigBuilder, Context, InMemoryCache, Zenmanage
from zenmanage import async_api_client as async_module
from zenmanage.api_client import ApiClient
from zenmanage.async_api_client import AsyncApiClient
from zenmanage.rules_cache_key import rules_cache_key
from zenmanage.usage_queue import UsageQueue

RULES = {
    "version": "2026-01-01",
    "flags": [
        {
            "version": "fla_1",
            "type": "boolean",
            "key": "new-ui",
            "name": "new-ui",
            "target": {"value": {"value": {"boolean": True}}},
            "rules": [],
        }
    ],
}


class UsageServer(ThreadingHTTPServer):
    """A local API that holds every usage report until the test releases it."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _UsageHandler)
        self.release = threading.Event()
        self.received: list[str] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _UsageHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        server: UsageServer = self.server  # type: ignore[assignment]
        server.received.append(self.path)
        server.release.wait(30)
        self.send_response(204)
        self.end_headers()


@pytest.fixture
def server() -> Iterator[UsageServer]:
    usage_server = UsageServer()
    thread = threading.Thread(target=usage_server.serve_forever, daemon=True)
    thread.start()
    yield usage_server
    usage_server.release.set()
    usage_server.shutdown()
    usage_server.server_close()


def _builder(endpoint: str) -> ConfigBuilder:
    cache = InMemoryCache()
    cache.set(rules_cache_key(endpoint, "srv_test"), json.dumps(RULES), 60)
    return (
        ConfigBuilder.create()
        .with_environment_token("srv_test")
        .with_api_endpoint(endpoint)
        .with_cache(cache)
    )


def _wait_until(condition: object, seconds: float = 5.0) -> bool:
    assert callable(condition)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_stalled_usage_endpoint_does_not_delay_single(server: UsageServer) -> None:
    sdk = Zenmanage(_builder(server.url).build())

    started = time.monotonic()
    value = sdk.flags().single("new-ui").as_bool()
    elapsed = time.monotonic() - started

    assert value is True
    assert elapsed < 1
    assert _wait_until(lambda: server.received == ["/v1/flags/new-ui/usage"])
    assert sdk.flags().flush_usage(0.05) is False

    server.release.set()
    assert sdk.flags().flush_usage() is True
    sdk.close()


@pytest.mark.asyncio
async def test_stalled_usage_endpoint_does_not_delay_async_single(server: UsageServer) -> None:
    sdk = AsyncZenmanage(_builder(server.url).build())

    started = time.monotonic()
    value = (await sdk.flags().single("new-ui")).as_bool()
    elapsed = time.monotonic() - started

    assert value is True
    assert elapsed < 1
    assert await sdk.flags().flush_usage(0.2) is False
    assert server.received == ["/v1/flags/new-ui/usage"]

    server.release.set()
    assert await sdk.flags().flush_usage() is True
    await sdk.aclose()


def test_exit_waits_for_unsent_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    registered: list[tuple[object, ...]] = []
    monkeypatch.setattr(atexit, "register", lambda *call: registered.append(call))

    # A fresh copy of the module, so the one the other tests use stays as it is.
    spec = importlib.util.find_spec("zenmanage.usage_queue")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert registered == [(module.usage_queue.flush, module.EXIT_FLUSH_SECONDS)]


def test_flush_waits_only_for_the_client_that_asks() -> None:
    queue = UsageQueue()
    release = threading.Event()
    queue.submit("stalled", lambda: release.wait(5))
    queue.submit("healthy", lambda: None)

    assert queue.flush(5, "healthy")
    assert not queue.flush(0.05, "stalled")
    assert not queue.flush(0.05)

    release.set()
    assert queue.flush(5)


def test_close_gives_up_on_time_and_the_report_still_goes_out(server: UsageServer) -> None:
    sdk = Zenmanage(_builder(server.url).build())
    for _ in range(12):
        sdk.flags().single("new-ui")

    started = time.monotonic()
    sdk.close(0.05)
    assert time.monotonic() - started < 1

    # Eight were on the wire and four still queued when the session closed.
    server.release.set()
    assert sdk.flags().flush_usage() is True
    assert len(server.received) == 12


class RecordingSession:
    def __init__(self, error: Optional[Exception] = None) -> None:
        self.error = error
        self.posts: list[dict[str, object]] = []
        self.closed = False

    def post(self, url: str, **kwargs: object) -> None:
        self.posts.append({"url": url, **kwargs})
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        self.closed = True


def test_usage_report_has_a_five_second_timeout_and_keeps_its_context() -> None:
    session = RecordingSession()
    client = ApiClient("srv_test", session=session)  # type: ignore[arg-type]
    context = Context.single("user", "user-1")

    client.report_usage("new-ui", context)
    context.identifier = "user-2"
    client.close()

    assert session.posts[0]["timeout"] == 5
    assert "user-1" in str(session.posts[0]["headers"])
    assert session.closed


def test_usage_report_survives_any_error() -> None:
    session = RecordingSession(error=RuntimeError("boom"))
    client = ApiClient("srv_test", session=session)  # type: ignore[arg-type]
    circular: list[object] = []
    circular.append(circular)

    client.report_usage("new-ui", None, circular)  # type: ignore[arg-type]
    client.report_usage("new-ui")

    assert client.flush_usage() is True
    assert len(session.posts) == 2


def test_usage_queue_is_bounded() -> None:
    queue = UsageQueue(max_workers=1, max_pending=2)
    release = threading.Event()
    started = threading.Event()
    sent: list[int] = []

    def blocked() -> None:
        started.set()
        release.wait(5)

    assert queue.submit("a", blocked)
    assert started.wait(5)
    assert queue.submit("a", lambda: sent.append(1))
    assert queue.submit("a", lambda: sent.append(2))
    assert not queue.submit("a", lambda: sent.append(3))

    release.set()
    assert queue.flush(5)
    assert sent == [1, 2]


def test_usage_queue_drops_the_report_when_no_thread_can_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    queue = UsageQueue()
    monkeypatch.setattr(threading.Thread, "start", refuse)

    assert not queue.submit("a", lambda: None)
    assert queue.flush(0)


def test_usage_queue_starts_over_in_a_forked_process(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = UsageQueue(max_workers=1)
    release = threading.Event()
    sent: list[str] = []
    queue.submit("a", lambda: release.wait(5))
    queue.submit("a", lambda: sent.append("parent"))

    # The child has the parent's queue and worker count, but none of its threads.
    monkeypatch.setattr("zenmanage.usage_queue.os.getpid", lambda: -1)
    assert queue.submit("a", lambda: sent.append("child"))
    assert queue.flush(5)
    assert sent == ["child"]

    release.set()


class StalledAsyncClient:
    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.posts: list[dict[str, object]] = []
        self.finished = 0
        self.closed = False

    async def post(self, url: str, **kwargs: object) -> None:
        self.posts.append({"url": url, **kwargs})
        await self.release.wait()
        self.finished += 1

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_async_usage_reports_are_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(async_module, "MAX_CONCURRENT_USAGE_REPORTS", 2)
    monkeypatch.setattr(async_module, "MAX_PENDING_USAGE_REPORTS", 3)
    client = StalledAsyncClient()
    api = AsyncApiClient("srv_test", client=client)  # type: ignore[arg-type]

    for _ in range(5):
        await api.report_usage("new-ui")
    await asyncio.sleep(0.05)

    assert len(client.posts) == 2
    assert client.posts[0]["timeout"] == 5

    client.release.set()
    assert await api.flush_usage() is True
    assert client.finished == 3


@pytest.mark.asyncio
async def test_aclose_stops_reports_started_while_it_waits() -> None:
    client = StalledAsyncClient()
    api = AsyncApiClient("srv_test", client=client)  # type: ignore[arg-type]
    await api.report_usage("new-ui")

    closing = asyncio.create_task(api.aclose(0.2))
    await asyncio.sleep(0.05)
    await api.report_usage("new-ui")
    await asyncio.wait_for(closing, 5)

    assert client.closed
    assert not api._usage_tasks


@pytest.mark.asyncio
async def test_aclose_gives_up_on_reports_that_do_not_finish() -> None:
    client = StalledAsyncClient()
    api = AsyncApiClient("srv_test", client=client)  # type: ignore[arg-type]
    await api.report_usage("new-ui")

    await asyncio.wait_for(api.aclose(0.05), 5)

    assert client.closed
    assert client.finished == 0
    assert await api.flush_usage() is True


def test_async_client_keeps_reporting_on_a_new_event_loop(server: UsageServer) -> None:
    server.release.set()
    api = AsyncApiClient("srv_test", api_endpoint=server.url)

    async def report() -> None:
        await api.report_usage("new-ui")
        assert await api.flush_usage()

    async def report_and_close() -> None:
        await report()
        await api.aclose()

    asyncio.run(report())
    api.client = async_module.httpx.AsyncClient()
    asyncio.run(report_and_close())

    assert len(server.received) == 2
