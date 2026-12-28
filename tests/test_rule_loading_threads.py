"""Loads of the sync manager that are interrupted, forks, and many threads at once (ZEN-1762)."""

from __future__ import annotations

import multiprocessing
import os
import random
import signal
import threading
import time
import traceback
from collections.abc import Iterator
from typing import Any, Callable

import pytest
from rule_loading import (
    GIVE_UP_SECONDS,
    HOUR,
    ApiServer,
    Clock,
    FakeApi,
    ProblemLog,
    SyncCalls,
    assert_colors,
    copies_of,
    is_waiting,
    managers_of,
)

from zenmanage import ConfigBuilder, FetchRulesError, InMemoryCache, Zenmanage
from zenmanage.api_client import ApiClient
from zenmanage.rule_store import ThreadTurn

pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture
def calls() -> Iterator[SyncCalls]:
    made = SyncCalls()
    yield made
    made.close()


# --- Loads that are interrupted ---


class GreenletTimeout(BaseException):
    """Like ``gevent.Timeout``."""


class WorkerTimeoutError(Exception):
    """Like Celery's ``SoftTimeLimitExceeded``, which a signal handler raises."""


INTERRUPTIONS = [KeyboardInterrupt, SystemExit, GreenletTimeout, WorkerTimeoutError]
interruptions = pytest.mark.parametrize("interruption", INTERRUPTIONS)


def _once(error: type[BaseException]) -> Callable[[], None]:
    """Raises the first time it is called."""
    left = [error]

    def raise_once() -> None:
        if left:
            raise left.pop()("time is up")

    return raise_once


@interruptions
def test_the_next_call_loads_after_a_first_load_was_interrupted(
    calls: SyncCalls, interruption: type[BaseException]
) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.during_request = _once(interruption)

    with pytest.raises(interruption, match="time is up"):
        manager.single("color", "default")

    assert_colors(calls, managers_of(manager), "2")
    assert log.entries == []


@interruptions
def test_all_and_the_next_call_after_an_interruption(
    calls: SyncCalls, interruption: type[BaseException]
) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.during_request = _once(interruption)
    with pytest.raises(interruption):
        manager.all()
    assert [flag.as_string() for flag in manager.all()] == ["2"]


@interruptions
def test_a_caller_that_waits_takes_over_an_interrupted_first_load(
    calls: SyncCalls, interruption: type[BaseException]
) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.during_request = _once(interruption)
    api.hold()
    first = calls.begin("color", manager)
    others = [calls.begin("color", one) for one in managers_of(manager)]
    api.release()

    with pytest.raises(interruption):
        first.result()
    assert [other.result() for other in others] == ["2"] * 4
    assert api.asked == 2
    assert not api.overlapped
    assert log.entries == []


@interruptions
def test_an_interrupted_reload_keeps_the_old_rules(
    calls: SyncCalls, clock: Clock, interruption: type[BaseException]
) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, ttl=60, logger=log)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.during_request = _once(interruption)
    api.hold()
    reload = calls.begin("color", manager)
    assert_colors(calls, managers_of(manager), "1")
    api.release()

    with pytest.raises(interruption):
        reload.result()
    assert_colors(calls, managers_of(manager), "3")
    assert log.entries == []


@interruptions
def test_an_interrupted_refresh_is_taken_over_by_those_that_wait(
    calls: SyncCalls, interruption: type[BaseException]
) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    assert_colors(calls, [manager], "1")
    api.hold()
    first = calls.begin("refresh", manager)
    others = [calls.begin("refresh", one) for one in managers_of(manager)]
    interrupt = _once(interruption)
    # The first refresh works. The next one, which the others share, is interrupted.
    api.during_request = lambda: interrupt() if api.asked == 3 else None
    api.release()

    first.result()
    outcomes = []
    for other in others:
        try:
            outcomes.append(other.result())
        except interruption:
            outcomes.append("interrupted")
    assert sorted(map(str, outcomes)) == ["None", "None", "None", "interrupted"]
    assert_colors(calls, managers_of(manager), "4")
    assert not api.overlapped
    assert log.entries == []


@pytest.mark.parametrize("method", ["get", "set"])
def test_a_load_that_is_interrupted_in_the_cache(calls: SyncCalls, method: str) -> None:
    class SlowCache(InMemoryCache):
        interrupt: Callable[[], None] = staticmethod(_once(KeyboardInterrupt))

        def get(self, key: str) -> Any:
            if method == "get":
                self.interrupt()
            return super().get(key)

        def set(self, key: str, value: str, ttl_seconds: int) -> None:
            if method == "set":
                self.interrupt()
            super().set(key, value, ttl_seconds)

    manager = calls.manager(FakeApi(), cache=SlowCache())
    with pytest.raises(KeyboardInterrupt):
        manager.single("color", "default")
    # When it was saving them, the rules had arrived, so they are used.
    assert_colors(calls, managers_of(manager), "1")
    manager.refresh_rules()
    assert_colors(calls, managers_of(manager), "2")


def test_a_load_that_is_interrupted_while_it_logs(calls: SyncCalls) -> None:
    class Interrupted(ProblemLog):
        def warning(self, msg: object, *args: object, **kwargs: object) -> None:
            super().warning(msg, *args, **kwargs)
            if len(self.loads) == 1:
                raise KeyboardInterrupt

    api = FakeApi(status=403)
    manager = calls.manager(api, logger=Interrupted())
    with pytest.raises(KeyboardInterrupt):
        manager.single("color", "default")
    # The load had failed by then.
    assert_colors(calls, managers_of(manager), "default")
    assert api.asked == 1
    api.status = 200
    manager.refresh_rules()
    assert_colors(calls, managers_of(manager), "2")


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="needs POSIX signals")
@pytest.mark.parametrize("name", ["single", "refresh_rules"])
def test_a_caller_that_waits_can_be_interrupted(calls: SyncCalls, name: str) -> None:
    """The load belongs to another thread, so it goes on."""

    def on_signal(*_: object) -> None:
        raise WorkerTimeoutError("time is up")

    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    load = calls.begin("color", manager)

    main = threading.main_thread()
    assert threading.current_thread() is main

    def interrupt_the_test() -> None:
        while not is_waiting(main):
            time.sleep(0.0005)
        signal.pthread_kill(main.ident or 0, signal.SIGUSR1)

    before = signal.signal(signal.SIGUSR1, on_signal)
    try:
        threading.Thread(target=interrupt_the_test, daemon=True).start()
        with pytest.raises(WorkerTimeoutError):
            getattr(manager, name)(*(("color", "default") if name == "single" else ()))
    finally:
        signal.signal(signal.SIGUSR1, before)
    api.release()

    assert load.result() == "1"
    assert_colors(calls, managers_of(manager), "1")
    manager.refresh_rules()
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2
    assert log.entries == []


# --- Refreshes in a row ---


def test_a_new_refresh_takes_those_that_wait_along(
    calls: SyncCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Or one that is slow to wake up could wait for one load after another."""
    awake = threading.Event()
    wait = ThreadTurn.wait

    def wake_up_slowly(turn: ThreadTurn) -> None:
        wait(turn)
        assert awake.wait(GIVE_UP_SECONDS)

    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    load = calls.begin("color", manager)
    monkeypatch.setattr(ThreadTurn, "wait", wake_up_slowly)
    slow = calls.begin("refresh", manager)
    api.release()
    load.result()

    manager.refresh_rules()
    awake.set()
    slow.result()

    assert api.asked == 2
    assert_colors(calls, managers_of(manager), "2")


# --- A load that needs a flag itself ---


def test_a_logger_that_evaluates_a_flag_during_a_load(calls: SyncCalls) -> None:
    """It gets the default. Waiting for the load would never end."""
    served: list[str] = []

    class Curious(ProblemLog):
        def warning(self, msg: object, *args: object, **kwargs: object) -> None:
            super().warning(msg, *args, **kwargs)
            served.append(manager.single("color", "default").as_string())

    api = FakeApi(status=500)
    manager = calls.manager(api, logger=Curious())
    assert calls.begin("color", manager).result() == "default"
    assert served == ["default"] * 4  # three attempts and the load
    assert api.asked == 3


def test_a_cache_that_evaluates_or_refreshes_during_a_load(calls: SyncCalls) -> None:
    served: list[str] = []

    class Curious(InMemoryCache):
        def set(self, key: str, value: str, ttl_seconds: int) -> None:
            served.append(manager.single("color", "default").as_string())
            with pytest.raises(FetchRulesError, match="refresh_rules"):
                manager.refresh_rules()
            super().set(key, value, ttl_seconds)

    api = FakeApi()
    manager = calls.manager(api, cache=Curious())
    assert calls.begin("color", manager).result() == "1"
    assert served == ["1"]
    assert api.asked == 1


# --- Forks ---


def _in_a_child(run: Callable[[], None]) -> None:
    """Run something in a forked process, and fail if it raises or doesn't end."""
    read, write = os.pipe()
    child = os.fork()
    if child == 0:
        status = 1
        try:
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.alarm(GIVE_UP_SECONDS)
            run()
            status = 0
        except BaseException:
            os.write(write, traceback.format_exc().encode())
        finally:
            os._exit(status)
    os.close(write)
    with os.fdopen(read) as output:
        problem = output.read()
    _, status = os.waitpid(child, 0)
    assert status == 0, problem or f"the child was stopped: {status}"


forks = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
ignore_threads = pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning")


@forks
@ignore_threads
def test_a_child_forked_during_the_first_load_loads_the_rules(calls: SyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    early = copies_of(manager)
    api.hold()
    load = calls.begin("color", manager)
    waiting = calls.begin("refresh", manager)

    def in_the_child() -> None:
        api.release()
        assert_colors(calls, [*early, *managers_of(manager)], "2")
        assert api.asked == 2
        manager.refresh_rules()
        assert_colors(calls, managers_of(manager), "3")

    _in_a_child(in_the_child)

    # The parent goes on as if nothing had happened.
    api.release()
    assert load.result() in ("1", "2")
    waiting.result()
    assert_colors(calls, managers_of(manager), "2")


@forks
@ignore_threads
def test_a_child_forked_during_a_reload_has_the_old_rules_and_loads(
    calls: SyncCalls, clock: Clock
) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.hold()
    reload = calls.begin("color", manager)

    def in_the_child() -> None:
        api.status = 403
        api.release()
        assert_colors(calls, managers_of(manager), "1")
        assert api.asked == 3
        api.status = 200
        clock.advance(31)
        assert_colors(calls, managers_of(manager), "4")

    _in_a_child(in_the_child)

    api.release()
    assert reload.result() == "2"


@forks
@ignore_threads
def test_threads_of_a_child_share_one_load(calls: SyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    load = calls.begin("color", manager)

    def in_the_child() -> None:
        in_child = SyncCalls()
        pending = [in_child.begin("color", one) for one in managers_of(manager) * 3]
        api.release()
        assert [call.result() for call in pending] == ["2"] * 12
        assert api.asked == 2

    _in_a_child(in_the_child)
    api.release()
    assert load.result() == "1"


@forks
@ignore_threads
def test_a_child_does_not_use_the_connections_of_its_parent(
    api_server: ApiServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes that talk over one connection get each other's answers, or none."""
    # Looking up the proxies of macOS crashes a forked process.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    api = ApiClient("srv_test", api_endpoint=api_server.url)
    api.session.headers["X-Proxy-Key"] = "kept"

    def load() -> None:
        with pytest.raises(FetchRulesError, match="403"):
            api.get_rules()

    def in_the_child() -> None:
        load()
        load()
        assert api.session.headers["X-Proxy-Key"] == "kept"

    load()
    _in_a_child(in_the_child)
    load()

    parent, child, child_again, parent_again = api_server.connections
    assert parent == parent_again != child == child_again


@forks
@ignore_threads
def test_a_child_uses_the_session_it_was_given() -> None:
    session = FakeApi(status=403)
    api = ApiClient("srv_test", session=session)  # type: ignore[arg-type]

    def in_the_child() -> None:
        with pytest.raises(FetchRulesError):
            api.get_rules()
        assert api.session is session
        assert session.asked == 1

    _in_a_child(in_the_child)


def test_a_client_can_still_be_sent_to_another_process(calls: SyncCalls) -> None:
    """It is, when it is an argument of a process that isn't forked."""
    config = ConfigBuilder.create().with_environment_token("srv_test").build()
    client = Zenmanage(config)
    api = FakeApi(status=403)
    client._api_client.session = api  # type: ignore[assignment]
    assert client.flags().with_context(client.flags()._context).all() == []
    client._api_client.session = None  # type: ignore[assignment]

    receiver, sender = multiprocessing.Pipe(duplex=False)
    with receiver, sender:
        sender.send(client)
        copy = receiver.recv()

    assert copy.flags().all() == []  # still in the wait, so it doesn't ask
    copy._api_client.session = FakeApi()
    copy.flags().refresh_rules()
    assert_colors(calls, [copy.flags()], "1")


# --- Everything at once ---


@pytest.mark.parametrize("seed", range(5))
def test_many_threads_at_random(calls: SyncCalls, clock: Clock, seed: int) -> None:
    """Evaluations and refreshes, while the API fails now and then, loads are interrupted and time
    passes. What must hold for each call is checked against what was known when it was made."""
    chance = random.Random(seed)
    lock = threading.Lock()

    def pick(limit: int) -> int:
        with lock:
            return chance.randrange(limit)

    def during_request() -> None:
        time.sleep(pick(3) / 10_000)
        if pick(10) == 0:
            raise [KeyboardInterrupt, WorkerTimeoutError, GreenletTimeout][pick(3)]("time is up")

    statuses = [200, 200, 200, 200, 200, 200, 403, 500, 429]
    api = FakeApi(status=lambda: statuses[pick(len(statuses))])
    api.during_request = during_request
    manager = calls.manager(api, ttl=50)
    problems: list[str] = []
    newest = [0]
    counts = {"refreshed": 0, "failed": 0, "interrupted": 0, "served": 0}

    def count(what: str) -> None:
        with lock:
            counts[what] += 1

    def evaluate(one: Any, at_least: int) -> None:
        at_least = max(at_least, newest[0])
        color = one.single("color", "default").as_string()
        if color == "default":
            if at_least:
                problems.append(f"got the default, though rules {at_least} were in memory")
            return
        count("served")
        if int(color) < at_least:
            problems.append(f"got rules {color}, though {at_least} were in memory")
        with lock:
            newest[0] = max(newest[0], int(color))

    def work() -> None:
        for _ in range(60):
            one = managers_of(manager)[pick(4)]
            clock.advance(pick(6))
            try:
                if pick(6):
                    evaluate(one, 0)
                    continue
                asked = api.asked
                one.refresh_rules()
                count("refreshed")
                evaluate(one, asked + 1)
            except FetchRulesError:
                count("failed")
            except (KeyboardInterrupt, WorkerTimeoutError, GreenletTimeout):
                count("interrupted")
            except BaseException as error:
                problems.append(f"unexpected {error!r}")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive(), "a thread waits forever"

    assert problems == []
    assert not api.overlapped, "two loads ran at the same time"
    assert all(counts.values()), counts


def test_the_ttl_is_an_hour_by_default() -> None:
    assert ConfigBuilder.create().with_environment_token("srv_test").build().cache_ttl == HOUR
