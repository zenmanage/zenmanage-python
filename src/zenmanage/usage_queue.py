"""Sends the sync client's usage reports on background threads, so no evaluation waits for one."""

from __future__ import annotations

import atexit
import contextlib
import os
import threading
from collections import deque
from typing import Callable, Optional

MAX_WORKERS = 8
MAX_PENDING = 10_000
# How long a program that is exiting waits for the reports it has not sent yet.
EXIT_FLUSH_SECONDS = 5.0


class _State:
    """What belongs to one process: a forked child gets none of its parent's threads."""

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.condition = threading.Condition()
        self.pending: deque[tuple[object, Callable[[], None]]] = deque()
        # Reports queued or being sent, for each client that has any.
        self.unsent: dict[object, int] = {}
        self.workers = 0


class UsageQueue:
    """A bounded queue of reports, drained by daemon threads that exit when it is empty."""

    def __init__(self, max_workers: int = MAX_WORKERS, max_pending: int = MAX_PENDING) -> None:
        self._max_workers = max_workers
        self._max_pending = max_pending
        self._state = _State()

    def submit(self, owner: object, send: Callable[[], None]) -> bool:
        """Queue ``send``. False means it was dropped: the queue is full, or no thread can start."""
        state = self._current_state()
        with state.condition:
            if len(state.pending) >= self._max_pending:
                return False
            state.pending.append((owner, send))

            if state.workers < self._max_workers:
                worker = threading.Thread(
                    target=self._work, args=(state,), name="zenmanage-usage", daemon=True
                )
                try:
                    worker.start()
                except RuntimeError:
                    # A running worker still gets to it. With none, nothing ever would.
                    if state.workers == 0:
                        state.pending.pop()
                        return False
                else:
                    state.workers += 1
            state.unsent[owner] = state.unsent.get(owner, 0) + 1
        return True

    def flush(self, timeout: Optional[float], owner: object = None) -> bool:
        """Wait until the reports of ``owner``, or of every client, are sent.

        False means ``timeout`` seconds passed first.
        """
        state = self._current_state()

        def sent() -> bool:
            return not state.unsent if owner is None else owner not in state.unsent

        with state.condition:
            return state.condition.wait_for(sent, timeout)

    def _current_state(self) -> _State:
        state = self._state
        if state.pid != os.getpid():
            state = self._state = _State()
        return state

    def _work(self, state: _State) -> None:
        while True:
            with state.condition:
                if not state.pending:
                    state.workers -= 1
                    return
                owner, send = state.pending.popleft()
            # A report that fails must not take its worker with it.
            with contextlib.suppress(Exception):
                send()
            with state.condition:
                state.unsent[owner] -= 1
                if not state.unsent[owner]:
                    del state.unsent[owner]
                    state.condition.notify_all()


# Shared by every client, so making clients can't pile up threads.
usage_queue = UsageQueue()

# Daemon threads stop with the interpreter, so a short script would otherwise lose its reports.
atexit.register(usage_queue.flush, EXIT_FLUSH_SECONDS)
