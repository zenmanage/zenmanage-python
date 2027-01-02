"""Loads of the async manager: callers that are canceled, and event loops that come and go
(ZEN-1762)."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import random
import sys
import threading
from collections.abc import Iterator
from typing import Any, Callable

import pytest
from rule_loading import (
    CACHE_KEY,
    GIVE_UP_SECONDS,
    HOUR,
    ApiServer,
    AsyncCalls,
    AwaitedCache,
    Clock,
    FakeApi,
    ProblemLog,
    assert_colors,
    assert_one_warning,
    managers_of,
)

from zenmanage import (
    AsyncApiClient,
    AsyncZenmanage,
    ConfigBuilder,
    DefaultsCollection,
    FetchRulesError,
    InMemoryCache,
)
from zenmanage.rule_store import AsyncRuleStore, RuleState

pytestmark = pytest.mark.usefixtures("clock", "no_messages")


@pytest.fixture
def calls() -> Iterator[AsyncCalls]:
    made = AsyncCalls()
    yield made
    made.close()


@pytest.fixture
def no_messages(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Nothing about a task that was destroyed, or an exception that nobody retrieved."""
    unraisable: list[object] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda problem: unraisable.append(problem))
    with caplog.at_level(logging.WARNING, logger="asyncio"):
        yield
        gc.collect()
    assert [record.getMessage() for record in caplog.records if record.name == "asyncio"] == []
    assert unraisable == []


def _cancel(calls: AsyncCalls, *pending: Any) -> None:
    """Cancel callers. They stop at once: one round of the event loop is enough."""
    for call in pending:
        call.task.cancel()

    async def two_ticks() -> None:
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    calls.run(two_ticks())
    for call in pending:
        assert call.task.cancelled()


# --- Callers that are canceled ---


def test_a_caller_that_leaves_does_not_take_the_load_with_it(calls: AsyncCalls) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    starter = calls.begin("color", manager)
    others = [calls.begin("color", one) for one in managers_of(manager)]

    _cancel(calls, starter)
    calls.settle()
    assert not any(other.ended() for other in others)
    api.release()

    assert [other.result() for other in others] == ["1"] * 4
    assert api.asked == 1
    assert log.entries == []


def test_a_caller_that_shares_a_load_can_leave(calls: AsyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    starter, sharer = calls.begin("color", manager), calls.begin("color", manager)
    _cancel(calls, sharer)
    api.release()
    assert starter.result() == "1"
    assert api.asked == 1


@pytest.mark.parametrize("name", ["color", "all", "refresh"])
def test_a_load_that_nobody_waits_for_goes_on(calls: AsyncCalls, name: str) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    _cancel(calls, calls.begin(name, manager), calls.begin("color", manager))
    api.release()
    calls.settle()

    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 1
    assert log.entries == []


@pytest.mark.parametrize("name", ["color", "refresh"])
def test_a_reload_whose_caller_leaves_goes_on(calls: AsyncCalls, clock: Clock, name: str) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, ttl=60, logger=log)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.hold()
    _cancel(calls, calls.begin(name, manager))
    assert_colors(calls, managers_of(manager), "1")
    api.release()
    calls.settle()

    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2
    assert log.entries == []


def test_a_load_that_fails_after_its_caller_left_counts(calls: AsyncCalls, clock: Clock) -> None:
    api, log = FakeApi(status=403), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    _cancel(calls, calls.begin("refresh", manager))
    api.release()
    calls.settle()

    assert_colors(calls, managers_of(manager), "default")
    assert api.asked == 1
    assert_one_warning(log, "defaults", "403")


def test_a_refresh_that_never_got_its_turn_makes_no_request(calls: AsyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    load = calls.begin("color", manager)
    _cancel(calls, calls.begin("refresh", manager), calls.begin("refresh", manager))
    api.release()
    assert load.result() == "1"
    calls.settle()
    assert api.asked == 1

    calls.refresh(manager)
    assert_colors(calls, managers_of(manager), "2")


def test_a_refresh_that_others_wait_for_keeps_its_turn(calls: AsyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    load = calls.begin("color", manager)
    leaves, stays = calls.begin("refresh", manager), calls.begin("refresh", manager)
    _cancel(calls, leaves)
    api.release()
    load.result()
    stays.result()
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2


def test_a_deadline_ends_only_the_wait(calls: AsyncCalls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()

    async def in_a_hurry() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(manager.single("color", "default"), 0.01)

    calls.run(in_a_hurry())
    api.release()
    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 1


# --- Loads that are canceled, or end in a way of their own ---


def _cancel_loads(calls: AsyncCalls, callers: list[Any]) -> None:
    """Cancel every task but the callers', as some apps do when they shut down."""

    async def cancel() -> None:
        keep = {asyncio.current_task(), *(caller.task for caller in callers)}
        for task in asyncio.all_tasks() - keep:
            # ``run()`` waits on a task of its own.
            if "_run" in repr(task.get_coro()):
                task.cancel()

    calls.loop.run_until_complete(cancel())


def test_a_caller_takes_over_a_load_that_was_canceled(calls: AsyncCalls) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    callers = [calls.begin("color", manager), calls.begin("refresh", manager)]
    callers += [calls.begin("color", one) for one in managers_of(manager)]
    _cancel_loads(calls, callers)
    api.release()

    assert {caller.result() for caller in callers} <= {"2", "3", None}
    # One load for the evaluations and one for the refresh, or one for all.
    assert api.asked in (2, 3)
    assert not api.overlapped
    assert log.entries == []


def test_loads_that_are_always_canceled_do_not_go_on_forever(calls: AsyncCalls) -> None:
    def cancel() -> None:
        raise asyncio.CancelledError

    api, log = FakeApi(), ProblemLog()
    api.during_request = cancel
    manager = calls.manager(api, logger=log)

    assert calls.color(manager) == "default"
    asked = api.asked
    assert asked < 10
    with pytest.raises(FetchRulesError, match="rules"):
        calls.refresh(manager)
    assert api.asked < 20
    assert log.entries == []

    api.during_request = lambda: None
    assert_colors(calls, managers_of(manager), str(api.asked + 1))


def test_an_unexpected_error_is_a_failed_load(calls: AsyncCalls, clock: Clock) -> None:
    """Such as what httpx raises when the client has been closed. It is never meant for a caller,
    since the load is a task of its own."""

    def closed() -> None:
        raise RuntimeError("the client has been closed")

    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, ttl=60, logger=log)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.during_request = closed

    assert_colors(calls, managers_of(manager), "1")
    assert_one_warning(log, "old rules", "the client has been closed")
    with pytest.raises(RuntimeError, match="the client has been closed"):
        calls.refresh(manager)
    api.during_request = lambda: None
    clock.advance(31)
    assert_colors(calls, managers_of(manager), "4")


@pytest.mark.parametrize("exit_error", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("run", ["asyncio.run", "a loop that is closed without running again"])
def test_an_exit_during_a_load_reaches_the_program(
    clock: Clock, exit_error: type[BaseException], run: str
) -> None:
    def leave() -> None:
        raise exit_error("stop")

    api, log = FakeApi(), ProblemLog()
    calls = AsyncCalls()
    manager = calls.manager(api, logger=log)
    api.during_request = leave
    with pytest.raises(exit_error, match="stop"):
        if run == "asyncio.run":
            asyncio.run(manager.single("color", "default"))
        else:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(manager.single("color", "default"))
            finally:
                loop.close()
    api.during_request = lambda: None

    assert_colors(calls, managers_of(manager), "2")
    assert log.entries == []
    calls.close()


# --- Event loops ---


def _saved_color(cache: InMemoryCache) -> str:
    entry = json.loads(cache.get(CACHE_KEY) or "")
    return entry["flags"][0]["target"]["value"]["value"]["string"]


def _color_of(manager: Any) -> Any:
    async def color() -> str:
        return (await manager.single("color", "default")).as_string()

    return color()


def test_one_asyncio_run_after_another(calls: AsyncCalls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)  # outside of any event loop
    for expected in ("1", "2", "3"):
        for one in managers_of(manager):
            assert asyncio.run(_color_of(one)) == expected
        clock.advance(61)
    asyncio.run(manager.refresh_rules())
    assert asyncio.run(_color_of(manager)) == "4"


def _leave_a_load_behind(manager: Any, name: str, cancels: bool) -> None:
    """Run an event loop that ends during a load, with a refresh waiting for its turn."""

    async def main() -> None:
        call = manager.refresh_rules() if name == "refresh" else manager.single("color", "default")
        running = [asyncio.ensure_future(call), asyncio.ensure_future(manager.refresh_rules())]
        for _ in range(20):
            await asyncio.sleep(0)
        assert not any(task.done() for task in running)
        if not cancels:
            for task in running:
                task.cancel()
            await asyncio.wait(running)

    if cancels:
        asyncio.run(main())
        return
    loop = asyncio.new_event_loop()
    loop.run_until_complete(main())
    loop.close()


@pytest.mark.parametrize("name", ["single", "refresh"])
@pytest.mark.parametrize("cancels", [True, False], ids=["asyncio.run", "a loop that is closed"])
@pytest.mark.parametrize("loaded", [False, True], ids=["first load", "reload"])
def test_a_loop_that_ends_during_a_load(
    calls: AsyncCalls, clock: Clock, name: str, cancels: bool, loaded: bool
) -> None:
    api, log = FakeApi(), ProblemLog()
    manager = calls.manager(api, ttl=60, logger=log)
    if loaded:
        assert asyncio.run(_color_of(manager)) == "1"
        clock.advance(61)
    api.hold()
    _leave_a_load_behind(manager, name, cancels)
    api.release()

    asked = api.asked
    assert asyncio.run(_color_of(manager)) == str(asked + 1)
    asyncio.run(manager.refresh_rules())
    assert asyncio.run(_color_of(manager)) == str(asked + 2)
    assert log.entries == []


def test_a_loop_that_goes_on_later_does_not_bring_back_older_rules(clock: Clock) -> None:
    """A loop can stop in the middle of a load, and run again after another loop has loaded."""
    api, cache = FakeApi(), InMemoryCache()
    paused, other = AsyncCalls(), AsyncCalls()
    manager = paused.manager(api, cache=cache)
    api.hold()
    pending = paused.begin("color", manager)
    api.release()

    assert other.color(manager) == "2"
    clock.advance(1)
    assert pending.result() == "2"
    assert_colors(paused, managers_of(manager), "2")
    assert_colors(other, managers_of(manager), "2")
    assert _saved_color(cache) == "2"
    paused.close()
    other.close()


def test_a_loop_that_goes_on_later_has_rules_when_a_later_load_failed(clock: Clock) -> None:
    api, cache = FakeApi(status=403), InMemoryCache()
    paused, other = AsyncCalls(), AsyncCalls()
    manager = paused.manager(api, ttl=60, cache=cache)
    api.hold()
    pending = paused.begin("color", manager)
    api.release()

    assert other.color(manager) == "default"
    api.status = 200
    assert pending.result() == "1"
    assert_colors(other, managers_of(manager), "1")
    assert _saved_color(cache) == "1"

    # The load that failed was the last one, so the wait after it stays.
    clock.advance(29)
    assert_colors(other, managers_of(manager), "1")
    clock.advance(1)
    assert_colors(other, managers_of(manager), "3")
    paused.close()
    other.close()


@pytest.mark.parametrize("place", ["memory", "cache"])
def test_loads_of_two_loops_that_end_at_the_same_time(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, place: str
) -> None:
    """The second one ends while the first is about to replace the rules, in one of two places."""
    first_is_there, second_ended = threading.Event(), threading.Event()

    def pause_the_first(color: str) -> None:
        if color == "1":
            first_is_there.set()
            second_ended.wait(0.2)  # it doesn't come before the first one is done

    class SlowCache(InMemoryCache):
        def set(self, key: str, value: str, ttl_seconds: int) -> None:
            if place == "cache":
                pause_the_first(json.loads(value)["flags"][0]["target"]["value"]["value"]["string"])
            super().set(key, value, ttl_seconds)

    def set_state(store: Any, state: RuleState) -> None:
        if place == "memory" and state.rules is not None:
            pause_the_first(state.rules.flags[0].as_string())
        store.__dict__["state"] = state

    in_memory = property(lambda store: store.__dict__["state"], set_state)
    monkeypatch.setattr(AsyncRuleStore, "state", in_memory, raising=False)

    api, cache = FakeApi(), SlowCache()
    loops = [AsyncCalls(), AsyncCalls()]
    manager = loops[0].manager(api, cache=cache)
    api.hold()
    first, second = (calls.begin("color", manager) for calls in loops)
    api.release()

    def end_the_second() -> None:
        second.result()
        second_ended.set()

    threads = [threading.Thread(target=end, daemon=True) for end in (first.result, end_the_second)]
    threads[0].start()
    assert first_is_there.wait(GIVE_UP_SECONDS)
    threads[1].start()
    for thread in threads:
        thread.join(GIVE_UP_SECONDS)
        assert not thread.is_alive()

    assert second_ended.is_set()
    assert_colors(loops[0], managers_of(manager), "2")
    assert _saved_color(cache) == "2"
    for calls in loops:
        calls.close()


def test_a_lock_that_was_left_held_does_not_stop_loads(
    monkeypatch: pytest.MonkeyPatch, calls: AsyncCalls
) -> None:
    """A signal handler that raises can leave one held (see ``rule_store.Turn``)."""
    monkeypatch.setattr("zenmanage.rule_store.LOOK_AGAIN_SECONDS", 0.001)
    api = FakeApi()
    manager = calls.manager(api)
    manager._rules._ending.acquire()
    assert_colors(calls, managers_of(manager), "1")
    assert not manager._rules._ending.locked()
    calls.refresh(manager)
    assert_colors(calls, managers_of(manager), "2")


@pytest.mark.parametrize("status", [200, 403])
def test_loops_in_several_threads(calls: AsyncCalls, clock: Clock, status: int) -> None:
    """Not what an async client is for, but nobody may wait forever or go without rules."""
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    results: list[str] = []

    def run() -> None:
        results.append(asyncio.run(asyncio.wait_for(_color_of(manager), GIVE_UP_SECONDS)))

    def run_all(started: Callable[[], bool]) -> None:
        api.hold()
        threads = [threading.Thread(target=run, daemon=True) for _ in range(6)]
        for thread in threads:
            thread.start()
        while not started():
            pass
        api.release()
        for thread in threads:
            thread.join(GIVE_UP_SECONDS)
            assert not thread.is_alive()

    run_all(lambda: api.asked >= 1)
    assert all(int(result) >= 1 for result in results)

    # A reload in one of them is enough: the others use the old rules in the meantime.
    in_memory = calls.color(manager)
    results.clear()
    clock.advance(61)
    api.status = status
    asked = api.asked
    run_all(lambda: len(results) == 5)
    assert api.asked == asked + 1
    assert results[:5] == [in_memory] * 5
    assert results[5] == (str(asked + 1) if status == 200 else in_memory)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore:.*multi-threaded.*:DeprecationWarning")
def test_a_child_forked_in_a_running_loop_during_a_reload(calls: AsyncCalls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.hold()
    reload = calls.begin("color", manager)

    async def fork() -> int:
        child = os.fork()
        if child == 0:
            status = 1
            try:
                # The loop of the parent looks as if it still ran.
                api.release()
                in_child = AsyncCalls()
                in_child.color(manager)
                status = 0 if in_child.color(manager) == "3" else 2
            finally:
                os._exit(status)
        return os.waitpid(child, 0)[1]

    assert calls.run(fork()) == 0
    api.release()
    assert reload.result() == "2"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs eager tasks")
def test_a_loop_with_eager_tasks(calls: AsyncCalls, clock: Clock) -> None:
    calls.loop.set_task_factory(asyncio.eager_task_factory)
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    api.hold()
    pending = [calls.begin("color", one) for one in managers_of(manager)]
    refresh = calls.begin("refresh", manager)
    api.release()
    assert {call.result() for call in pending} <= {"1", "2"}
    refresh.result()
    assert_colors(calls, managers_of(manager), "2")
    clock.advance(61)
    assert_colors(calls, managers_of(manager), "3")
    assert not api.overlapped

    # Rules from the cache: the load is over before its task has ever waited.
    restarted = calls.manager(api, ttl=60, cache=manager._rules._cache)
    assert_colors(calls, managers_of(restarted), "3")


# --- Closing the client ---


def test_aclose_ends_a_load_that_nobody_waits_for(calls: AsyncCalls) -> None:
    log = ProblemLog()
    client = AsyncZenmanage(
        ConfigBuilder.create().with_environment_token("srv_test").with_logger(log).build()
    )
    api = FakeApi()
    client._api_client.client = api.client  # type: ignore[assignment]
    api.hold()
    _cancel(calls, calls.begin("color", client.flags()))

    calls.run(client.aclose())
    api.release()
    calls.settle()

    assert api.asked == 1
    assert log.entries == []
    calls.run(client.aclose())


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_connections_of_an_earlier_loop_are_not_used(api_server: ApiServer) -> None:
    """An open connection only works on the event loop it was made on. httpx raises RuntimeError
    when another loop uses it."""
    api = AsyncApiClient("srv_test", api_endpoint=api_server.url)

    async def load_and_report() -> None:
        with pytest.raises(FetchRulesError) as raised:
            await api.get_rules()
        assert raised.value.status_code == 403
        await api.report_usage("color")
        assert await api.flush_usage()

    async def report() -> None:
        await api.report_usage("color")
        assert await api.flush_usage()

    for run in (load_and_report, load_and_report, report, report, load_and_report):
        asyncio.run(run())
    assert api_server.reports == 5


def test_every_event_loop_has_a_client_of_its_own() -> None:
    api = AsyncApiClient("srv_test")

    async def client() -> Any:
        return api._client_for_this_loop()

    loops = [asyncio.new_event_loop() for _ in range(3)]
    clients = [loop.run_until_complete(client()) for loop in loops]
    assert len(set(map(id, clients))) == 3
    assert clients[0] is api.client
    for _ in range(2):
        assert [loop.run_until_complete(client()) for loop in loops] == clients

    # One that ended is let go of.
    for loop in loops:
        loop.close()
    for _ in range(5):
        asyncio.run(client())
    assert len(api._clients) == 1


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_a_client_can_be_closed_on_another_loop(api_server: ApiServer) -> None:
    api = AsyncApiClient("srv_test", api_endpoint=api_server.url)

    async def report() -> None:
        await api.report_usage("color")
        assert await api.flush_usage()

    asyncio.run(report())
    asyncio.run(api.aclose())
    asyncio.run(report())
    assert api_server.reports == 1
    assert api.client.is_closed


def test_a_client_that_was_closed_stays_closed(api_server: ApiServer) -> None:
    api = AsyncApiClient("srv_test", api_endpoint=api_server.url)

    async def load_and_close() -> None:
        with pytest.raises(FetchRulesError):
            await api.get_rules()
        await api.aclose()

    asyncio.run(load_and_close())
    closed = api.client
    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(api.get_rules())
    assert api.client is closed


# --- Everything at once ---


@pytest.mark.parametrize("seed", range(5))
def test_many_tasks_at_random(calls: AsyncCalls, clock: Clock, seed: int) -> None:
    """Evaluations, refreshes and callers that are canceled, while the API fails now and then and
    time passes. What must hold for each call is checked against what was known when it was
    made."""
    chance = random.Random(seed)
    statuses = [200, 200, 200, 200, 200, 200, 403, 500, 429]
    api = FakeApi(status=lambda: chance.choice(statuses))
    log = ProblemLog()
    manager = calls.manager(api, ttl=50, logger=log)
    problems: list[str] = []
    newest = [0]
    counts = {"refreshed": 0, "failed": 0, "canceled": 0, "served": 0}

    async def evaluate(one: Any, at_least: int) -> None:
        at_least = max(at_least, newest[0])
        color = (await one.single("color", "default")).as_string()
        if color == "default":
            if at_least:
                problems.append(f"got the default, though rules {at_least} were in memory")
            return
        counts["served"] += 1
        if int(color) < at_least:
            problems.append(f"got rules {color}, though {at_least} were in memory")
        newest[0] = max(newest[0], int(color))

    async def call_once() -> None:
        one = chance.choice(managers_of(manager))
        if chance.randrange(6):
            await evaluate(one, 0)
            return
        asked = api.asked
        try:
            await one.refresh_rules()
        except FetchRulesError:
            counts["failed"] += 1
            return
        counts["refreshed"] += 1
        await evaluate(one, asked + 1)

    async def work() -> None:
        for _ in range(60):
            for _ in range(chance.randrange(5)):
                await asyncio.sleep(0)
            clock.advance(chance.randrange(6))
            call = asyncio.ensure_future(call_once())
            if chance.randrange(3) == 0:
                for _ in range(chance.randrange(6)):
                    await asyncio.sleep(0)
                call.cancel()
            try:
                await call
            except asyncio.CancelledError:
                counts["canceled"] += 1
            except Exception as error:
                problems.append(f"unexpected {error!r}")

    async def everything() -> None:
        await asyncio.gather(*(work() for _ in range(40)))

    calls.loop.run_until_complete(asyncio.wait_for(everything(), 60))
    calls.settle()

    assert problems == []
    assert not api.overlapped, "two loads ran at the same time"
    assert all(counts.values()), counts
    assert all("rules" in entry for entry in log.entries)


def test_defaults_are_served_while_a_load_is_canceled(calls: AsyncCalls) -> None:
    """The defaults collection of ``all()`` after loads that were cut off."""

    def cancel() -> None:
        raise asyncio.CancelledError

    api = FakeApi()
    api.during_request = cancel
    manager = calls.manager(api, ttl=HOUR).with_defaults(DefaultsCollection.from_dict({"a": "b"}))
    assert [flag.as_string() for flag in calls.all(manager)] == ["b"]


class OvertakenCache(AwaitedCache):
    """One in which a load on another event loop begins and ends while the first one reads it."""

    overtake: Any = None

    async def get(self, key: str) -> Any:
        answer = await super().get(key)
        overtake, self.overtake = self.overtake, None
        if overtake is not None:
            await asyncio.get_running_loop().run_in_executor(None, overtake)
        return answer


def test_a_load_does_not_save_over_the_newer_rules_of_another_event_loop(
    calls: AsyncCalls, clock: Clock
) -> None:
    saved = InMemoryCache()
    cache = OvertakenCache(saved)
    api = FakeApi()
    manager = AsyncCalls.manager(calls, api, cache=cache)

    def overtake() -> None:
        clock.advance(5)
        asyncio.run(manager.refresh_rules())

    def arm() -> None:
        # The next time the cache is read is after the answer, before the rules are saved.
        api.during_request = lambda: None
        cache.overtake = overtake

    api.during_request = arm
    calls.refresh(manager)
    assert_colors(calls, managers_of(manager), "2")
    entry = json.loads(saved.get(CACHE_KEY) or "")
    assert entry["flags"][0]["target"]["value"]["value"]["string"] == "2"
