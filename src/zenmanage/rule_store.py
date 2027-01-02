"""Holds the rules for a flag manager and all its copies, and loads them when they are due.

- One load runs at a time, for the manager and every copy made with ``with_context()`` or
  ``with_defaults()``.
- Without rules, evaluations wait for the load in progress. With rules, only the evaluation that
  starts a reload waits for it. The others use the old rules.
- After a failed load, evaluations use the old rules, or the defaults, and don't ask again until a
  wait is over.
- A refresh always asks the API after it was called, so it waits for the load in progress to end.
  Refreshes that wait at the same time share the next load.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import math
import os
import threading
import time
from collections.abc import Awaitable, Generator
from dataclasses import dataclass, replace
from types import TracebackType
from typing import TYPE_CHECKING, Any, Callable, Generic, NoReturn, Optional, TypeVar, Union

from .cache import AsyncCache, Cache
from .errors import FetchRulesError, ZenmanageError
from .flag import Flag
from .identifier_hash import IdentifierHash
from .types import Logger, RulesResponse

if TYPE_CHECKING:
    from .api_client import ApiClient
    from .async_api_client import AsyncApiClient

# The field of a cache entry with the time the API was asked for the rules, in Unix seconds.
ASKED_AT_FIELD = "zenmanage_asked_at"

# How long no evaluation asks for the rules after a load failed, or the TTL if that is shorter.
FAILED_LOAD_WAIT_SECONDS = 30

# How long past the TTL the cache keeps the rules, for an app that restarts while the API is down.
# It says nothing about when they are loaded again: that goes by the time in the entry.
KEEP_EXPIRED_SECONDS = 30 * 24 * 3600

# How far the clocks of two processes that share a cache can be apart. A time further ahead means
# that a clock was set back, and the rules could seem new for years.
CLOCK_TOLERANCE_SECONDS = 30

# How many loads that were cut off an async caller sits through before it goes on without one.
MAX_CUT_OFF_LOADS = 3

# How often a thread that waits for a load looks for itself if the load has ended.
LOOK_AGAIN_SECONDS = 1.0


@dataclass(frozen=True)
class Rules:
    """The flags of one rules file."""

    flags: list[Flag]
    by_key: dict[str, Flag]
    # When the API was asked for them, in Unix seconds, so that of two files the newer one can be
    # told. None for a cache entry that doesn't say, which the SDK didn't write.
    asked_at: Optional[float]
    # The time in the cache entry these came from, as it is there, or None for rules from the API.
    entry_time: Optional[float] = None

    def newer_than(self, others: Optional[Rules]) -> bool:
        if others is None:
            return True
        if self.asked_at is None:
            return False
        return others.asked_at is None or self.asked_at > others.asked_at


@dataclass(frozen=True)
class RuleState:
    """What evaluations go by. It is replaced as a whole, so they read it without a lock."""

    rules: Optional[Rules] = None
    # When evaluations load the rules again, on the monotonic clock.
    due: float = -math.inf
    # Why the last load failed, or None if it didn't.
    error: Optional[Exception] = None
    # Keeps the next load away from the cache. A failed refresh sets it, since the cache still has
    # the rules that the refresh was to replace, and a load from the API clears it.
    ask_api: bool = False
    # The number of the load that made this state.
    number: int = 0


@dataclass(eq=False)
class Load:
    """A load of the rules, which several callers can share."""

    # Asked for by ``refresh_rules()``, so not to be answered from the cache.
    refresh: bool = False
    # It worked or failed. A load that was cut off did neither, and can be run again.
    ended: bool = False
    error: Optional[Exception] = None
    traceback: Optional[TracebackType] = None
    # That of its turn.
    number: int = 0
    # The rules in the cache, however old, once they have been read.
    cache_was_read: bool = False
    # The cache raised, so the load goes on without it.
    cache_failed: bool = False
    # The cache didn't answer in time. The load leaves it alone from then on, so that it waits for
    # one time limit and not for one after another.
    cache_timed_out: bool = False
    saved: Optional[Rules] = None
    # The time in the last known cache entry when the API was asked. Its rules are replaced with
    # what the API answers.
    entry_time_before: Optional[float] = None

    def raise_error(self) -> None:
        if self.error is not None:
            # Callers can share the error, and each ``raise`` adds to its traceback.
            raise self.error.with_traceback(self.traceback)


T = TypeVar("T", bound="Turn")
R = TypeVar("R")

# What a load does, as a generator. It yields each call to the cache and gets the answer, or the
# error, back. So the code is the same for a cache that answers at once and for one to be awaited.
Steps = Generator[Callable[[], Any], Any, R]


def _advance(
    steps: Steps[R], answer: Any = None, error: Optional[Exception] = None
) -> tuple[Optional[Awaitable[Any]], Optional[R]]:
    """Go on with the steps, until a call to the cache has to be awaited or until they end.

    Returns what to await, and what the steps return when they have ended.
    """
    result: Optional[R] = None
    try:
        while True:
            call = steps.send(answer) if error is None else steps.throw(error)
            error = None
            try:
                answer = call()
            except Exception as raised:
                error = raised
            else:
                if inspect.isawaitable(answer):
                    return answer, None
    except StopIteration as end:
        result = end.value
    # Not returned in the ``except`` block: an interruption there can crash Python 3.9 and 3.10.
    return None, result


class Turn:
    """The time in which one load runs. The turns form a chain, and only the last can be running.

    There is no lock around the chain, because a lock is not safe here. A signal handler that
    raises, like the one behind Celery's soft time limit, can do so between taking a lock and
    entering the ``with`` block (Python 3.9 and 3.14), and then nothing ever releases it. Adding a
    turn to the chain is one call of ``dict.setdefault()``, which happens or doesn't.
    """

    def __init__(self, load: Load) -> None:
        self.load = load
        self.number = 0
        self.ended = False
        self._links: dict[str, Any] = {}

    def next(self: T) -> Optional[T]:
        following: Optional[T] = self._links.get("next")
        return following

    def precedes(self: T, turn: T) -> bool:
        """Add ``turn`` to the chain after this one. False if another turn got there first."""
        turn.number = self.number + 1
        if self._links.setdefault("next", turn) is not turn:
            return False
        turn.load.number = turn.number
        return True

    def share_refresh(self, refresh: Load) -> Load:
        """The load for every refresh that is called while this is the last turn.

        It gets the next turn, so each of them gets rules requested after its call.
        """
        shared: Load = self._links.setdefault("refresh", refresh)
        return shared


class BaseRuleStore(Generic[T]):
    """The state, the cache, and what a load does with its result. Subclasses run the loads."""

    def __init__(
        self,
        cache: Union[Cache, AsyncCache],
        cache_key: str,
        cache_ttl: int,
        logger: Optional[Logger],
    ) -> None:
        self.state = RuleState()
        self._cache = cache
        self._cache_key = cache_key
        self._cache_ttl = cache_ttl
        self._logger = logger
        # A TTL of 0 or less means that the rules in memory are never due.
        self._lifetime: float = cache_ttl if cache_ttl > 0 else math.inf
        # The last known turn of each process, by its id. In a forked child, a load of the parent
        # never ends, because the thread that runs it stayed behind.
        self._turns: dict[int, T] = {}
        # The time in the cache entry of the last rules that the API has replaced. When saving the
        # new ones failed, the cache still has that entry. It isn't newer then, even if the clock
        # was set back since.
        self._replaced_entry_time: Optional[float] = None
        # The same time, in the entry that was last read or saved.
        self._entry_time: Optional[float] = None
        self._warned_unreadable_flags: set[str] = set()
        self._warned_identifier_hash = False

    def __getstate__(self) -> dict[str, Any]:
        """For ``multiprocessing``, which pickles a client to send it to another process."""
        # The monotonic clock can be another one there.
        left = self.state.due - time.monotonic()
        return {**self.__dict__, "_turns": {}, "state": replace(self.state, due=time.time() + left)}

    def __setstate__(self, attributes: dict[str, Any]) -> None:
        self.__dict__.update(attributes)
        left = min(self.state.due - time.time(), self._lifetime)
        self.state = replace(self.state, due=time.monotonic() + left)

    def _new_turn(self, load: Load) -> T:
        raise NotImplementedError

    def _last_turn(self) -> T:
        process = os.getpid()
        turn = self._turns.get(process)
        if turn is None:
            first = self._new_turn(Load())
            first.number = self.state.number
            first.ended = True
            turn = self._turns.setdefault(process, first)
        following = turn.next()
        while following is not None:
            turn = following
            following = turn.next()
        self._turns[process] = turn
        return turn

    def _is_needed(self, load: Load) -> bool:
        if load.refresh:
            return not load.ended
        return time.monotonic() >= self.state.due

    # --- What a load does ---

    def _use_saved_rules(self, load: Load) -> Steps[bool]:
        """Use the rules in the cache, if they are newer than those in memory and still good."""
        state = self.state
        if load.refresh or state.ask_api:
            return False
        saved = yield from self._saved_rules(load)
        if saved is None or not self._is_newer(saved):
            return False
        left = self._time_left(saved)
        if left <= 0:
            return False
        self._end(load, RuleState(saved, time.monotonic() + left, number=load.number))
        return True

    def _use_response(
        self, load: Load, response: RulesResponse, asked_at: float
    ) -> Steps[None]:
        rules = self._read_rules(response, asked_at)
        self._end(load, RuleState(rules, time.monotonic() + self._lifetime, number=load.number))
        if self.state.rules is not rules:
            return
        self._replaced_entry_time = load.entry_time_before

        # Another process can have asked later than this one, and saved its rules while this load
        # waited for its answer. Those stay in the cache, and are used here too.
        load.cache_was_read = load.cache_failed
        saved = yield from self._saved_rules(load)
        if saved is not None and self._is_newer(saved):
            left = max(0.0, self._time_left(saved)) if self._cache_ttl > 0 else self._lifetime
            self._end(load, RuleState(saved, time.monotonic() + left, number=load.number))
        elif self.state.rules is rules:
            # Otherwise another event loop got newer rules while this one waited for the cache.
            self._replaced_entry_time = self._entry_time
            yield from self._save(load, response, asked_at)

    def _use_old_rules(self, load: Load, error: Exception) -> Steps[None]:
        """Start the wait after a load that failed, and log it.

        The old rules can be the ones in the cache, even if they are past the TTL: when an app
        starts in an outage, or when another process saved newer ones than this one has. When a
        refresh failed, an app that has rules keeps those.
        """
        state = self.state
        rules = state.rules
        if rules is None or not (load.refresh or state.ask_api):
            saved = yield from self._saved_rules(load)
            if saved is not None and self._is_newer(saved):
                rules = saved

        load.error, load.traceback = error, error.__traceback__
        if not load.refresh:
            # Nobody raises it, and it would keep the variables of the caller in memory.
            error.__traceback__ = None
        wait = min(FAILED_LOAD_WAIT_SECONDS, self._lifetime)
        self._end(
            load,
            RuleState(
                rules,
                time.monotonic() + wait,
                error=error,
                ask_api=state.ask_api or load.refresh,
                number=load.number,
            ),
        )
        if rules is None:
            message = "Failed to load rules, falling back to configured defaults: %s"
        else:
            message = "Failed to load rules, keeping the old rules: %s"
        self._warn(message, _reason(error))

    def _is_newer(self, saved: Rules) -> bool:
        """Whether saved rules are newer than those in memory, and weren't replaced here."""
        rules = self.state.rules
        was_replaced = (
            saved.entry_time is not None and saved.entry_time == self._replaced_entry_time
        )
        return saved.newer_than(rules) and (rules is None or not was_replaced)

    def _end(self, load: Load, state: RuleState) -> None:
        last = self.state
        if state.number < last.number:
            # A later load has ended first, on another event loop. If it failed, this one can still
            # have the newest rules. The wait after that one stays.
            has_newest = state.rules is not None and state.rules.newer_than(last.rules)
            state = replace(last, rules=state.rules) if has_newest else last
        self.state = state
        load.ended = True

    # --- The cache ---

    def _time_left(self, saved: Rules) -> float:
        """What is left of the lifetime of rules from the cache.

        An entry that doesn't say how old it is counts as new: an app may have put it there. With
        a TTL of 0 or less, one that does say has nothing left. It only serves an outage.
        """
        if saved.asked_at is None:
            return self._lifetime
        return self._cache_ttl - max(0.0, time.time() - saved.asked_at)

    def _saved_rules(self, load: Load) -> Steps[Optional[Rules]]:
        """The rules in the cache, or None when it has none that can be read.

        A load reads them when it starts or has failed, and again before it saves.
        """
        if not load.cache_was_read:
            load.saved = yield from self._read_cache(load)
            load.cache_was_read = True
        return load.saved

    def _read_cache(self, load: Load) -> Steps[Optional[Rules]]:
        try:
            cached = yield lambda: self._cache.get(self._cache_key)
        except Exception as error:
            load.cache_failed = True
            load.cache_timed_out = _is_timeout(error)
            self._warn("Failed to read the rules from the cache: %s", _reason(error))
            return None
        if cached is None:
            return None
        try:
            entry = json.loads(cached)
            if isinstance(entry, dict) and isinstance(entry.get("flags"), list):
                stored = entry.get(ASKED_AT_FIELD)
                rules = self._read_rules(entry, _read_time(stored))
                self._entry_time = stored if isinstance(stored, (int, float)) else None
                return replace(rules, entry_time=self._entry_time)
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def _save(self, load: Load, response: RulesResponse, asked_at: float) -> Steps[None]:
        """Replace the cache entry.

        When it can't be written it is deleted and written again, in case the old entry is in the
        way. If that fails too, the cache is left without one, so that a restart asks the API and
        doesn't bring back rules that were replaced. A cache that doesn't answer in time isn't
        asked again in the same load.
        """
        if load.cache_timed_out:
            return
        lifetime = max(self._cache_ttl, 0) + KEEP_EXPIRED_SECONDS
        try:
            entry = json.dumps({**response, ASKED_AT_FIELD: asked_at})
            try:
                yield lambda: self._cache.set(self._cache_key, entry, lifetime)
            except Exception as error:
                if _is_timeout(error):
                    raise
                yield lambda: self._cache.delete(self._cache_key)
                yield lambda: self._cache.set(self._cache_key, entry, lifetime)
            self._entry_time = asked_at
        except Exception as error:
            self._warn("Failed to save the rules to the cache: %s", _reason(error))

    # --- Reading a rules file ---

    def _read_rules(self, file: Any, asked_at: Optional[float]) -> Rules:
        """Read a rules file, leaving out any flag this SDK can't read.

        A flag left out is treated as missing, so one bad entry doesn't take the others down with
        it. Each flag keeps the file's identifier hash marker, so the two are never apart.
        """
        identifier_hash = self._read_identifier_hash(file.get("identifier_hash"))
        flags: list[Flag] = []
        by_key: dict[str, Flag] = {}
        for entry in file["flags"]:
            try:
                flag = Flag.from_dict(entry, identifier_hash)
            except (KeyError, TypeError, ValueError, OverflowError):
                self._warn_unreadable_flag_once(entry)
                continue
            flags.append(flag)
            by_key.setdefault(flag.key, flag)
        return Rules(flags, by_key, asked_at)

    def _read_identifier_hash(self, marker: object) -> Optional[IdentifierHash]:
        """The marker of a rules file, from the value of its ``identifier_hash`` field."""
        identifier_hash = IdentifierHash.from_marker(marker)
        if (
            identifier_hash is not None
            and not identifier_hash.is_usable
            and not self._warned_identifier_hash
        ):
            self._warned_identifier_hash = True
            self._warn(
                "The rules file lists identifiers as digests with an algorithm this SDK "
                "release can't use (%r) or a salt it can't read. Context and segment rules "
                "match nothing until it is upgraded; attribute rules, rollouts and flag "
                "values still work.",
                identifier_hash.algorithm,
            )
        return identifier_hash

    def _warn_unreadable_flag_once(self, entry: object) -> None:
        key = str(entry.get("key", "unknown")) if isinstance(entry, dict) else "unknown"
        if key in self._warned_unreadable_flags:
            return
        self._warned_unreadable_flags.add(key)
        self._warn(
            "Flag %r can't be read from the rules file; it is treated as missing, so the "
            "caller's default is served.",
            key,
        )

    def _warn(self, message: str, *args: object) -> None:
        if self._logger is not None:
            # A load must not fail because of the logger.
            with contextlib.suppress(Exception):
                self._logger.warning(message, *args)


def _reason(error: Exception) -> str:
    return str(error) or repr(error)


def _is_timeout(error: Exception) -> bool:
    # asyncio has one of its own before Python 3.11.
    return isinstance(error, (TimeoutError, asyncio.TimeoutError))


def _read_time(stored: object) -> Optional[float]:
    """When a cache entry says the API was asked. A time that makes no sense counts as long ago."""
    if stored is None:
        return None
    if isinstance(stored, bool) or not isinstance(stored, (int, float)):
        return 0.0
    try:
        asked_at = float(stored)
    except OverflowError:
        return 0.0
    return asked_at if 0 <= asked_at <= time.time() + CLOCK_TOLERANCE_SECONDS else 0.0


class ThreadTurn(Turn):
    """A load that runs on the thread of one of its callers."""

    def __init__(self, load: Load) -> None:
        super().__init__(load)
        self.thread = threading.get_ident()
        # The thread that runs the load holds it, so that others can wait.
        self.gate = threading.Lock()

    def is_running(self) -> bool:
        # An interruption can prevent one of the two, but not both.
        return not self.ended and self.gate.locked()

    def is_ours(self) -> bool:
        return self.thread == threading.get_ident()

    def wait(self) -> None:
        # Another thread that waits can be interrupted while it has the gate, and leave it closed.
        while self.is_running():
            if self.gate.acquire(timeout=LOOK_AGAIN_SECONDS):
                self.gate.release()


class RuleStore(BaseRuleStore[ThreadTurn]):
    """The rules of a ``FlagManager``.

    A caller runs the load on its own thread, and the others wait. An exception that is not about
    the load itself, such as ``KeyboardInterrupt`` or the time limit of a worker, goes to that
    caller only. It is not a failed load: the next caller, or one that waits, runs it again.
    """

    def __init__(
        self, api_client: ApiClient, cache: Cache, cache_ttl: int, logger: Optional[Logger]
    ) -> None:
        super().__init__(cache, api_client.rules_cache_key, cache_ttl, logger)
        self._api_client = api_client

    def current(self) -> RuleState:
        """The rules to evaluate with, loaded first when they are due."""
        while True:
            state = self.state
            if time.monotonic() < state.due:
                return state
            last = self._last_turn()
            if not last.is_running():
                if self._run(Load(), last):
                    return self.state
            elif state.rules is not None or last.is_ours():
                # The logger or the cache can evaluate a flag during a load, on the same thread.
                # It gets what there is, since the load can't go on until it has returned.
                return self.state
            else:
                last.wait()

    def refresh(self) -> None:
        """Load the rules from the API, with a request made after this was called."""
        load = Load(refresh=True)
        while not load.ended:
            last = self._last_turn()
            is_running = last.is_running()
            if not (is_running and last.load is load):
                load = last.share_refresh(load)
            if not is_running:
                self._run(load, last)
            elif last.is_ours():
                raise FetchRulesError(
                    "refresh_rules() can't be called by the cache or the logger while the rules "
                    "are being loaded"
                )
            else:
                last.wait()
        load.raise_error()

    def _new_turn(self, load: Load) -> ThreadTurn:
        return ThreadTurn(load)

    def _run(self, load: Load, last: ThreadTurn) -> bool:
        """Run a load after the last turn, which has ended.

        False when it isn't needed any more, or when another thread got the turn.
        """
        turn = ThreadTurn(load)
        with turn.gate:
            # One call, because Python 3.12 and 3.14 leave gaps between the instructions that a
            # ``with`` or a ``try`` covers.
            try:
                has_turn = self._take_turn(turn, last)
            finally:
                turn.ended = True
        return has_turn

    def _take_turn(self, turn: ThreadTurn, last: ThreadTurn) -> bool:
        if not (self._is_needed(turn.load) and last.precedes(turn)):
            return False
        self._load(turn.load)
        return True

    def _load(self, load: Load) -> None:
        if self._finish(self._use_saved_rules(load)):
            return
        asked_at = time.time()
        load.entry_time_before = self._entry_time
        try:
            response = self._api_client.get_rules()
        except (ZenmanageError, OSError) as error:
            self._finish(self._use_old_rules(load, error))
        else:
            self._finish(self._use_response(load, response, asked_at))

    def _finish(self, steps: Steps[R]) -> Optional[R]:
        return _advance(steps)[1]


class TaskTurn(Turn):
    """A load that runs as a task of its own on an event loop."""

    def __init__(self, load: Load, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        super().__init__(load)
        self.loop = loop
        self.task: Optional[asyncio.Future[Any]] = None

    def is_running(self) -> bool:
        # An event loop can end or be closed in the middle of a load, which then never ends.
        return (
            not self.ended
            and self.loop is not None
            and self.loop.is_running()
            and (self.task is None or not self.task.done())
        )

    def is_running_here(self) -> bool:
        return self.loop is asyncio.get_running_loop() and self.is_running()

    async def wait(self) -> None:
        """Wait for the load. A caller that is canceled stops waiting, and the load goes on."""
        if self.task is not None:
            await asyncio.wait({self.task})


class AsyncRuleStore(BaseRuleStore[TaskTurn]):
    """The rules of an ``AsyncFlagManager``.

    A load is a task of its own, so it goes on when the caller that started it is canceled. When
    it is canceled itself, or its event loop ends, it is not a failed load, and the next caller, or
    one that waits, starts another.
    """

    def __init__(
        self,
        api_client: AsyncApiClient,
        cache: Union[Cache, AsyncCache],
        cache_ttl: int,
        logger: Optional[Logger],
    ) -> None:
        super().__init__(cache, api_client.rules_cache_key, cache_ttl, logger)
        self._api_client = api_client
        # Event loops in several threads can end loads at the same time.
        self._ending = threading.Lock()

    async def current(self) -> RuleState:
        """The rules to evaluate with, loaded first when they are due."""
        cut_off = 0
        while time.monotonic() >= self.state.due and cut_off < MAX_CUT_OFF_LOADS:
            last = self._last_turn()
            if last.is_running() and self.state.rules is not None:
                break
            turn = last if last.is_running_here() else self._start(Load(), last)
            if turn is not None:
                await turn.wait()
                if turn.load.ended:
                    break
                cut_off += 1
        return self.state

    async def refresh(self) -> None:
        """Load the rules from the API, with a request made after this was called."""
        load = Load(refresh=True)
        cut_off = 0
        while not load.ended:
            last = self._last_turn()
            is_running = last.is_running_here()
            if not (is_running and last.load is load):
                load = last.share_refresh(load)
            turn = last if is_running else self._start(load, last)
            if turn is not None:
                await turn.wait()
                if not turn.load.ended:
                    cut_off += 1
                if cut_off == MAX_CUT_OFF_LOADS:
                    raise FetchRulesError("The load of the rules was cut off")
        load.raise_error()

    async def stop(self) -> None:
        """End the load in progress on this event loop, if there is one."""
        turn = self._last_turn()
        if turn.is_running_here() and turn.task is not None:
            turn.task.cancel()
            await asyncio.gather(turn.task, return_exceptions=True)

    def _new_turn(self, load: Load) -> TaskTurn:
        return TaskTurn(load)

    def _start(self, load: Load, last: TaskTurn) -> Optional[TaskTurn]:
        """Start a load after the last turn, which has ended or can't be waited for here.

        That is one on the event loop of another thread. Returns None when the load isn't needed
        any more, or when another thread got the turn.
        """
        loop = asyncio.get_running_loop()
        turn = TaskTurn(load, loop)
        try:
            if not (self._is_needed(load) and last.precedes(turn)):
                return None
            # Unlike a task, this logs nothing when the event loop is closed before it is done.
            turn.task = asyncio.gather(self._run(turn, loop), return_exceptions=True)
        except BaseException:
            turn.ended = True
            raise
        return turn

    async def _run(self, turn: TaskTurn, loop: asyncio.AbstractEventLoop) -> None:
        try:
            await self._load(turn.load)
        except (KeyboardInterrupt, SystemExit) as error:
            # It ends the event loop from here too. Raised by the task, it would also be logged as
            # an exception that was never retrieved.
            loop.call_soon(_raise, error)
        finally:
            turn.ended = True

    async def _load(self, load: Load) -> None:
        if await self._finish(self._use_saved_rules(load)):
            return
        asked_at = time.time()
        load.entry_time_before = self._entry_time
        try:
            response = await self._api_client.get_rules()
        # No caller runs the load, so an error that isn't about it can't be meant for one.
        except Exception as error:
            await self._finish(self._use_old_rules(load, error))
        else:
            await self._finish(self._use_response(load, response, asked_at))

    async def _finish(self, steps: Steps[R]) -> Optional[R]:
        """Take the steps of a load, and wait for the cache when it has to be awaited."""
        awaited, result = self._one_at_a_time(_advance, steps)
        while awaited is not None:
            answer, problem = None, None
            try:
                answer = await awaited
            except Exception as error:
                problem = error
            awaited, result = self._one_at_a_time(_advance, steps, answer, problem)
        return result

    def _one_at_a_time(self, use: Callable[..., R], *result: Any) -> R:
        """Use the result of a load while no other event loop does."""
        lock = self._ending
        if lock.acquire(timeout=LOOK_AGAIN_SECONDS):
            try:
                return use(*result)
            finally:
                lock.release()
        # An interruption can leave it held (see ``Turn``), so nothing waits for it forever.
        self._ending = threading.Lock()
        return use(*result)


def _raise(error: BaseException) -> NoReturn:
    raise error
