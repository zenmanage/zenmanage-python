"""A load that is interrupted before each bytecode instruction that it runs (ZEN-1762).

``test_interruptions.py`` runs this file in a process of its own, because tracing instructions while
coverage is measured crashes Python 3.12.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any, Callable

import pytest
from rule_loading import (
    AsyncCalls,
    Clock,
    FakeApi,
    SyncCalls,
    assert_colors,
    is_waiting,
)

from zenmanage import FetchRulesError

pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture
def sync_calls() -> Iterator[SyncCalls]:
    made = SyncCalls()
    yield made
    made.close()


class InterruptedHereError(BaseException):
    """Raised by ``interrupt_everywhere()``."""


def interrupt_everywhere(
    prepare: Callable[[], None], call: Callable[[], Any], check: Callable[[], None]
) -> int:
    """Interrupt a call before every bytecode instruction that it runs in ``rule_store.py``.

    Python runs signal handlers between two instructions, so this has every place where one can
    raise. The three functions are run once for each place, until the call gets to its end without
    an interruption. Returns how many places there are.
    """
    place = 0
    while True:
        place += 1
        left = place

        def trace(frame: Any, event: str, _: object) -> Any:
            nonlocal left
            if not frame.f_code.co_filename.endswith("rule_store.py"):
                return None
            frame.f_trace_opcodes = True
            if event == "opcode":
                left -= 1
                if left == 0:
                    raise InterruptedHereError
            return trace

        prepare()
        before = sys.gettrace()
        # Python 3.12 only makes these events if a frame wants them when tracing starts.
        sys._getframe().f_trace_opcodes = True
        sys.settrace(trace)
        try:
            call()
        except InterruptedHereError:
            pass
        finally:
            sys.settrace(before)
        check()
        if left > 0:
            return place - left


@pytest.mark.parametrize("status", [200, 403])
@pytest.mark.parametrize("call", ["first load", "reload", "refresh"])
def test_a_load_on_a_thread(sync_calls: SyncCalls, clock: Clock, call: str, status: int) -> None:
    """Even between taking a lock and entering its ``with`` block. Python never releases it then."""
    api = FakeApi()
    manager: Any = None

    def prepare() -> None:
        nonlocal api, manager
        api = FakeApi()
        manager = sync_calls.manager(api, ttl=60)
        if call != "first load":
            manager._rules.state = loaded.state
        api.status = status

    def interrupted_call() -> None:
        if call == "refresh":
            with contextlib.suppress(FetchRulesError):
                manager.refresh_rules()
        else:
            manager.single("color", "default")

    def check() -> None:
        assert not manager._rules._last_turn().is_running()
        api.status = 200
        clock.advance(31)
        # On another thread, which would have to wait for a lock that is still held.
        pending = sync_calls.begin("refresh", manager)
        pending.result()
        assert manager.single("color", "default").as_string() == str(api.asked)
        assert not api.overlapped

    loaded = sync_calls.manager(FakeApi(), ttl=60)._rules
    loaded.refresh()
    clock.advance(61)
    assert interrupt_everywhere(prepare, interrupted_call, check) > 200


@pytest.mark.parametrize("name", ["color", "refresh"])
def test_a_wait_for_another_thread(sync_calls: SyncCalls, name: str) -> None:
    """A thread that waits for the load of another one must not keep the rest waiting."""
    api = FakeApi()
    manager: Any = None
    load: Any = None

    def prepare() -> None:
        nonlocal api, manager, load
        api = FakeApi()
        manager = sync_calls.manager(api)
        api.hold()
        load = sync_calls.begin("color", manager)

    def interrupted_call() -> None:
        me = threading.current_thread()

        def release_when_waiting() -> None:
            while not (is_waiting(me) or released.is_set()):
                time.sleep(0.0001)
            api.release()

        released = threading.Event()
        releasing = threading.Thread(target=release_when_waiting, daemon=True)
        releasing.start()
        try:
            getattr(sync_calls, name)(manager)
        finally:
            released.set()
            releasing.join()

    def check() -> None:
        assert int(load.result()) >= 1
        pending = [sync_calls.begin("refresh", manager), sync_calls.begin("color", manager)]
        for one in pending:
            one.result()
        assert manager.single("color", "default").as_string() == str(api.asked)
        assert not manager._rules._last_turn().is_running()
        assert not api.overlapped

    assert interrupt_everywhere(prepare, interrupted_call, check) > 100


@pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
@pytest.mark.parametrize("name", ["color", "refresh"])
def test_a_load_on_an_event_loop(monkeypatch: pytest.MonkeyPatch, clock: Clock, name: str) -> None:
    """Before Python 3.11, Ctrl+C raises wherever the event loop happens to be."""
    # How long the next load waits for a lock that was left held.
    monkeypatch.setattr("zenmanage.rule_store.LOOK_AGAIN_SECONDS", 0.001)
    api = FakeApi()
    calls = AsyncCalls()
    manager: Any = None

    def prepare() -> None:
        nonlocal api, manager
        api = FakeApi()
        manager = calls.manager(api)

    def interrupted_call() -> None:
        call = manager.refresh_rules() if name == "refresh" else manager.single("color", "default")
        asyncio.run(call)

    def check() -> None:
        clock.advance(31)
        # The rules had arrived, but it could have been interrupted before they were in use.
        asked = api.asked
        assert calls.color(manager) in (str(asked), str(asked + 1))
        calls.refresh(manager)
        assert_colors(calls, [manager], str(api.asked))

    assert interrupt_everywhere(prepare, interrupted_call, check) > 100
    calls.close()
