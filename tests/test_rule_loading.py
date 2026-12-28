"""What a manager and its copies do when the rules are loaded, reloaded and refreshed, and when that
fails (ZEN-1762). Every test runs on the sync and on the async manager."""

from __future__ import annotations

import json
from typing import Any

import pytest
from rule_loading import (
    DAY,
    HOUR,
    Calls,
    Clock,
    FakeApi,
    ForeverCache,
    ProblemLog,
    assert_colors,
    assert_one_warning,
    assert_refresh_fails,
    color_file,
    copies_of,
    managers_of,
)

from zenmanage import (
    DefaultsCollection,
    EvaluationError,
    FetchRulesError,
    FileSystemCache,
    InMemoryCache,
    NullCache,
)

CACHE_KEY = "zenmanage_rules_v3"

pytestmark = pytest.mark.usefixtures("clock")


# --- 1. A manager and its copies share the rules, and everything about them ---


def test_one_load_serves_copies_made_before_and_after_it(calls: Calls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    early = copies_of(manager)

    # A copy loads first, so sharing has to work both ways.
    assert_colors(calls, early, "1")
    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 1


def test_a_reload_by_any_of_them_serves_all(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    early = copies_of(manager)
    assert_colors(calls, managers_of(manager), "1")

    clock.advance(61)

    assert_colors(calls, early, "2")
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2


def test_a_refresh_of_any_of_them_serves_all(calls: Calls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    everyone = [*copies_of(manager), *managers_of(manager)]
    assert_colors(calls, everyone, "1")

    for number, refreshed in enumerate(everyone, start=2):
        calls.refresh(refreshed)
        assert_colors(calls, everyone, str(number))


def test_a_failed_first_load_by_any_of_them_makes_all_wait(calls: Calls) -> None:
    api = FakeApi(status=500)
    manager = calls.manager(api)
    early = copies_of(manager)

    assert_colors(calls, early, "default")
    assert_colors(calls, managers_of(manager), "default")
    assert api.asked == 3  # the attempts of one load


def test_a_failed_reload_by_any_of_them_makes_all_wait(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    early = copies_of(manager)
    assert_colors(calls, [manager], "1")
    api.status = 500

    clock.advance(61)

    assert_colors(calls, early, "1")
    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 1 + 3


def test_they_share_the_last_load_error(calls: Calls, clock: Clock) -> None:
    api = FakeApi(status=403)
    manager = calls.manager(api)
    early = copies_of(manager)
    assert_colors(calls, [manager], "default")

    for one in [*early, *managers_of(manager)]:
        with pytest.raises(EvaluationError, match="403") as raised:
            calls.single(one, "missing")
        assert isinstance(raised.value.__cause__, FetchRulesError)
    assert api.asked == 1

    api.status = 200
    calls.refresh(early[0])
    for one in [*early, *managers_of(manager)]:
        with pytest.raises(EvaluationError, match="^Flag not found: missing$") as raised:
            calls.single(one, "missing")
        assert raised.value.__cause__ is None


# --- 2. One load at a time ---


def test_evaluations_share_the_first_load(calls: Calls) -> None:
    api = FakeApi()
    api.hold()
    pending = [calls.begin("color", one) for one in managers_of(calls.manager(api)) * 3]
    assert not any(call.ended() for call in pending)
    api.release()

    assert [call.result() for call in pending] == ["1"] * 12
    assert api.asked == 1


def test_evaluations_share_a_first_load_that_fails(calls: Calls) -> None:
    api = FakeApi(status=500)
    api.hold()
    pending = [calls.begin("color", one) for one in managers_of(calls.manager(api)) * 3]
    api.release()

    assert [call.result() for call in pending] == ["default"] * 12
    assert api.asked == 3  # the attempts of one load


def test_evaluations_during_a_reload_get_the_old_rules_at_once(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    assert_colors(calls, [manager], "1")
    clock.advance(61)

    api.hold()
    reload = calls.begin("color", manager)
    during = [calls.begin("color", one) for one in managers_of(manager)]
    assert all(call.ended() for call in during)
    assert [call.result() for call in during] == ["1"] * 4
    assert not reload.ended()
    api.release()

    assert reload.result() == "2"
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2


def test_evaluations_during_a_refresh_get_the_old_rules_at_once(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    assert_colors(calls, [manager], "1")

    api.hold()
    refresh = calls.begin("refresh", manager)
    for _ in range(2):  # before the rules are due, and when they are
        during = [calls.begin("color", one) for one in managers_of(manager)]
        assert all(call.ended() for call in during)
        assert [call.result() for call in during] == ["1"] * 4
        clock.advance(61)
    api.release()

    refresh.result()
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2


def test_evaluations_wait_for_a_refresh_when_there_are_no_rules(calls: Calls) -> None:
    api = FakeApi()
    manager = calls.manager(api)
    api.hold()
    refresh = calls.begin("refresh", manager)
    evaluations = [calls.begin("color", one) for one in managers_of(manager)]
    assert not any(call.ended() for call in evaluations)
    api.release()

    refresh.result()
    assert [call.result() for call in evaluations] == ["1"] * 4
    assert api.asked == 1


@pytest.mark.parametrize(
    ("loaded_before", "load"),
    [(0, "color"), (1, "color"), (0, "refresh"), (1, "refresh")],
    ids=["a first load", "a reload", "a refresh that is the first load", "a refresh"],
)
def test_refreshes_during_a_load_wait_and_then_share_one_of_their_own(
    calls: Calls, clock: Clock, loaded_before: int, load: str
) -> None:
    """They were called after the load had asked for its rules, so those are not new enough."""
    api = FakeApi()
    manager = calls.manager(api, ttl=60)
    if loaded_before:
        assert_colors(calls, [manager], "1")
        clock.advance(61)

    api.hold()
    first = calls.begin(load, manager)
    refreshes = [calls.begin("refresh", one) for one in managers_of(manager)]
    assert api.asked == loaded_before + 1
    assert not any(refresh.ended() for refresh in refreshes)
    api.release()

    for refresh in refreshes:
        refresh.result()
    first.result()
    assert_colors(calls, managers_of(manager), str(loaded_before + 2))
    assert api.asked == loaded_before + 2
    assert not api.overlapped


def test_a_refresh_after_a_first_load_that_failed_gets_rules(calls: Calls) -> None:
    answers = [403]
    api = FakeApi(status=lambda: answers.pop() if answers else 200)
    manager = calls.manager(api)
    api.hold()
    evaluation = calls.begin("color", manager)
    refresh = calls.begin("refresh", manager)
    api.release()

    # Which of the two goes on first isn't settled, so the evaluation can get either.
    assert evaluation.result() in ("default", "2")
    refresh.result()
    assert_colors(calls, managers_of(manager), "2")


def test_refreshes_share_a_failure(calls: Calls) -> None:
    api = FakeApi()
    log = ProblemLog()
    manager = calls.manager(api, logger=log)
    api.hold()
    first = calls.begin("refresh", manager)
    refreshes = [calls.begin("refresh", one) for one in managers_of(manager)]
    answers = [200, 200]  # the first refresh works: one answer for each of its requests
    api.status = lambda: answers.pop() if answers else 403
    api.release()

    first.result()
    for refresh in refreshes:
        with pytest.raises(FetchRulesError, match="403"):
            refresh.result()
    assert api.asked == 2
    assert_one_warning(log, "old rules", "403")
    assert_colors(calls, managers_of(manager), "1")


# --- 3. The wait after a failed load ---

WAITS = {
    "30 seconds with a TTL of an hour": (HOUR, 29, 31),
    "30 seconds with rules that never expire": (0, 29, 31),
    "the TTL when that is shorter": (10, 9, 11),
}
wait_lengths = pytest.mark.parametrize(("ttl", "still", "again"), WAITS.values(), ids=WAITS.keys())


def _assert_wait(
    calls: Calls, clock: Clock, api: FakeApi, manager: Any, served: str, still: int, again: int
) -> None:
    """A load has just failed. ``still`` seconds later the wait goes on, at ``again`` it is over."""
    asked = api.asked
    assert_colors(calls, managers_of(manager), served)
    clock.advance(still)
    assert_colors(calls, managers_of(manager), served)
    calls.all(manager)
    assert api.asked == asked
    clock.advance(again - still)
    assert_colors(calls, managers_of(manager), served)
    assert api.asked == asked + 1

    # That one failed as well, so there is another wait, and then it works.
    api.status = 200
    clock.advance(still)
    assert_colors(calls, managers_of(manager), served)
    assert api.asked == asked + 1
    clock.advance(again - still)
    assert_colors(calls, managers_of(manager), str(asked + 2))
    assert api.asked == asked + 2


@wait_lengths
def test_the_wait_after_a_failed_first_load(
    calls: Calls, clock: Clock, ttl: int, still: int, again: int
) -> None:
    api = FakeApi(status=403)
    manager = calls.manager(api, ttl)
    assert_colors(calls, [manager], "default")
    _assert_wait(calls, clock, api, manager, "default", still, again)


@pytest.mark.parametrize(("ttl", "still", "again"), [(HOUR, 29, 31), (10, 9, 11)])
def test_the_wait_after_a_failed_reload(
    calls: Calls, clock: Clock, ttl: int, still: int, again: int
) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl)
    assert_colors(calls, [manager], "1")
    clock.advance(ttl + 1)
    api.status = 403
    assert_colors(calls, [manager], "1")
    assert api.asked == 2
    _assert_wait(calls, clock, api, manager, "1", still, again)


@wait_lengths
def test_the_wait_after_a_failed_refresh(
    calls: Calls, clock: Clock, ttl: int, still: int, again: int
) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl)
    assert_colors(calls, [manager], "1")
    api.status = 403
    assert_refresh_fails(calls, manager, 403)
    _assert_wait(calls, clock, api, manager, "1", still, again)


@wait_lengths
def test_a_failed_refresh_during_the_wait_starts_it_again(
    calls: Calls, clock: Clock, ttl: int, still: int, again: int
) -> None:
    api = FakeApi(status=403)
    manager = calls.manager(api, ttl)
    assert_colors(calls, [manager], "default")
    clock.advance(still)
    assert_refresh_fails(calls, manager, 403)
    assert api.asked == 2
    _assert_wait(calls, clock, api, manager, "default", still, again)


def test_a_refresh_that_works_ends_the_wait(calls: Calls, clock: Clock) -> None:
    api = FakeApi(status=403)
    manager = calls.manager(api)
    assert_colors(calls, [manager], "default")
    api.status = 200

    calls.refresh(manager)

    assert_colors(calls, managers_of(manager), "2")
    clock.advance(HOUR - 1)
    assert_colors(calls, managers_of(manager), "2")
    assert api.asked == 2


# --- 4. Reloading after the cache TTL ---


@pytest.mark.parametrize("backend", ["memory", "filesystem", "null", "forever"])
def test_the_rules_are_loaded_again_after_the_ttl(
    calls: Calls, clock: Clock, backend: str, tmp_path: Any
) -> None:
    cache = {
        "memory": InMemoryCache,
        "filesystem": lambda: FileSystemCache(str(tmp_path)),
        "null": NullCache,
        "forever": ForeverCache,
    }[backend]()
    api = FakeApi()
    manager = calls.manager(api, ttl=10, cache=cache)
    for load in ("1", "2", "3"):
        assert_colors(calls, managers_of(manager), load)
        clock.advance(9)
        assert_colors(calls, managers_of(manager), load)
        assert api.asked == int(load)
        clock.advance(1)  # exactly the TTL


@pytest.mark.parametrize("ttl", [0, -5])
def test_without_a_ttl_the_rules_never_expire(calls: Calls, clock: Clock, ttl: int) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl)
    assert_colors(calls, managers_of(manager), "1")
    clock.advance(1000 * DAY)
    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 1

    calls.refresh(manager)
    assert_colors(calls, managers_of(manager), "2")


def test_the_load_after_a_failed_refresh_asks_the_api(calls: Calls, clock: Clock) -> None:
    """The cache still has the rules that the refresh was to replace, well within their TTL."""
    api = FakeApi()
    cache = InMemoryCache()
    manager = calls.manager(api, cache=cache)
    assert_colors(calls, [manager], "1")
    clock.advance(60)
    api.status = 403
    assert_refresh_fails(calls, manager, 403)
    assert cache.has(CACHE_KEY)

    clock.advance(31)
    assert_colors(calls, managers_of(manager), "1")
    assert api.asked == 3
    api.status = 200
    clock.advance(31)
    assert_colors(calls, managers_of(manager), "4")


def test_a_failed_refresh_keeps_loads_from_the_cache_until_the_api_answers(
    calls: Calls, clock: Clock
) -> None:
    """Another process can save rules that are newer, but this one asked for newer ones still."""
    api = FakeApi()
    shared = InMemoryCache()
    one, other = calls.manager(api, cache=shared), calls.manager(api, cache=shared)
    assert_colors(calls, [one], "1")
    clock.advance(60)
    calls.refresh(other)
    api.status = 403
    assert_refresh_fails(calls, one, 403)

    for asked in (4, 5):
        clock.advance(31)
        assert_colors(calls, managers_of(one), "1")
        assert api.asked == asked
    api.status = 200
    clock.advance(31)
    assert_colors(calls, managers_of(one), "6")


def test_newer_rules_that_another_process_saved_are_used(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    shared = InMemoryCache()
    one, other = calls.manager(api, cache=shared), calls.manager(api, cache=shared)
    assert_colors(calls, [one], "1")
    clock.advance(HOUR / 2)
    calls.refresh(other)

    clock.advance(HOUR / 2 + 1)
    assert_colors(calls, managers_of(one), "2")
    assert api.asked == 2


# --- 5. all() without rules ---

DEFAULTS = {
    "b-string": "text",
    "a-bool": True,
    "c-int": 7,
    "d-float": 1.5,
    "e-object": {"mode": "dark"},
    "f-array": ["x"],
}


def test_all_serves_the_defaults_as_single_does(calls: Calls) -> None:
    api = FakeApi(status=403)
    manager = calls.manager(api).with_defaults(DefaultsCollection.from_dict(DEFAULTS))

    for _ in ("the failed load", "during the wait"):
        flags = calls.all(manager)
        assert flags == [calls.single(manager, key) for key in DEFAULTS]
        assert [flag.get_value() for flag in flags] == list(DEFAULTS.values())
        assert [flag.type for flag in flags] == [
            "string",
            "boolean",
            "number",
            "number",
            "json",
            "json",
        ]
    assert api.asked == 1


def test_all_leaves_out_a_default_that_single_would_not_serve(calls: Calls) -> None:
    defaults = DefaultsCollection.from_dict({"nothing": None, "color": "red"})  # type: ignore[dict-item]
    manager = calls.manager(FakeApi(status=403)).with_defaults(defaults)

    assert [flag.key for flag in calls.all(manager)] == ["color"]
    with pytest.raises(EvaluationError):
        calls.single(manager, "nothing")


def test_all_is_empty_without_defaults(calls: Calls) -> None:
    manager = calls.manager(FakeApi(status=403))
    for one in managers_of(manager):
        assert calls.all(one) == []


def test_all_never_adds_defaults_to_rules(calls: Calls, clock: Clock) -> None:
    api = FakeApi()
    manager = calls.manager(api, ttl=60).with_defaults(DefaultsCollection.from_dict(DEFAULTS))
    for status in (200, 403):
        api.status = status
        assert [(flag.key, flag.as_string()) for flag in calls.all(manager)] == [("color", "1")]
        clock.advance(61)
    assert api.asked == 2


def test_all_never_adds_defaults_to_rules_without_flags(calls: Calls, clock: Clock) -> None:
    """An environment without flags has rules: they say that there is none."""
    cache = InMemoryCache()
    cache.set(CACHE_KEY, json.dumps({"version": "1", "flags": []}), 60)
    manager = calls.manager(FakeApi(status=403), ttl=60, cache=cache).with_defaults(
        DefaultsCollection.from_dict(DEFAULTS)
    )
    for _ in ("loaded", "after a failed reload"):
        assert calls.all(manager) == []
        clock.advance(61)


def test_single_names_the_load_error_when_there_is_no_default(calls: Calls, clock: Clock) -> None:
    api = FakeApi(status=500)
    manager = calls.manager(api)
    for _ in ("the failed load", "during the wait"):
        with pytest.raises(EvaluationError, match=r"Flag not found: color .*rules.*500") as raised:
            calls.single(manager)
        assert isinstance(raised.value.__cause__, FetchRulesError)
        clock.advance(10)
    assert api.asked == 3


# --- 6. One warning for each failed load ---


def _three_in_turn(calls: Calls, api: FakeApi, manager: Any) -> list[str]:
    return [calls.color(manager) for _ in range(3)]


def _twelve_at_once(calls: Calls, api: FakeApi, manager: Any) -> list[str]:
    api.hold()
    pending = [calls.begin("color", one) for one in managers_of(manager) * 3]
    api.release()
    return [call.result() for call in pending]


evaluations = pytest.mark.parametrize("evaluate", [_three_in_turn, _twelve_at_once])


@evaluations
def test_a_failed_first_load_logs_one_warning(calls: Calls, evaluate: Any) -> None:
    log = ProblemLog()
    api = FakeApi(status=500)
    manager = calls.manager(api, logger=log)

    assert set(evaluate(calls, api, manager)) == {"default"}
    calls.all(manager)

    assert_one_warning(log, "defaults", "500")


@evaluations
def test_a_failed_reload_logs_one_warning(calls: Calls, clock: Clock, evaluate: Any) -> None:
    log = ProblemLog()
    api = FakeApi()
    manager = calls.manager(api, ttl=60, logger=log)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.status = 500

    assert set(evaluate(calls, api, manager)) == {"1"}

    assert_one_warning(log, "old rules", "500")


def test_a_failed_refresh_logs_one_warning(calls: Calls) -> None:
    log = ProblemLog()
    api = FakeApi()
    manager = calls.manager(api, logger=log)
    assert_colors(calls, [manager], "1")
    api.status = 403

    assert_refresh_fails(calls, manager, 403)
    assert_colors(calls, managers_of(manager), "1")

    assert_one_warning(log, "old rules", "403")


def test_each_failed_load_logs_a_warning(calls: Calls, clock: Clock) -> None:
    log = ProblemLog()
    manager = calls.manager(FakeApi(status=403), logger=log)
    for _ in range(4):
        assert_colors(calls, managers_of(manager), "default")
        clock.advance(31)
    assert len(log.loads) == 4


# --- Caches and loggers that fail ---


class BrokenCache(InMemoryCache):
    """A custom cache that raises in the methods that are named, until it is mended."""

    def __init__(self, *broken: str) -> None:
        super().__init__()
        self.broken = set(broken)

    def _use(self, method: str) -> None:
        if method in self.broken:
            raise RuntimeError(f"a bug in {method}")

    def get(self, key: str) -> Any:
        self._use("get")
        return super().get(key)

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self._use("set")
        super().set(key, value, ttl_seconds)

    def delete(self, key: str) -> None:
        self._use("delete")
        super().delete(key)


def test_a_cache_that_cannot_be_read_is_an_empty_one(calls: Calls, clock: Clock) -> None:
    log = ProblemLog()
    api = FakeApi()
    manager = calls.manager(api, ttl=60, cache=BrokenCache("get"), logger=log)

    assert_colors(calls, managers_of(manager), "1")
    assert len(log.entries) == 1
    assert "rules" in log.entries[0]
    assert "a bug in get" in log.entries[0]

    clock.advance(61)
    assert_colors(calls, managers_of(manager), "2")


def test_a_cache_that_cannot_be_read_during_an_outage(calls: Calls) -> None:
    log = ProblemLog()
    api = FakeApi(status=403)
    manager = calls.manager(api, cache=BrokenCache("get"), logger=log)

    assert_colors(calls, managers_of(manager), "default")
    assert api.asked == 1
    # The cache is read once for a load, so there is one entry about it, and one about the load.
    assert len(log.loads) == 2
    assert all("rules" in entry for entry in log.entries)


@pytest.mark.parametrize("broken", [("set",), ("set", "delete")], ids=["set", "set and delete"])
def test_rules_that_cannot_be_saved_are_used(calls: Calls, broken: tuple) -> None:
    log = ProblemLog()
    api = FakeApi()
    cache = BrokenCache()
    assert_colors(calls, [calls.manager(api, cache=cache)], "1")  # an earlier run saves its rules
    manager = calls.manager(api, cache=cache, logger=log)
    cache.broken = set(broken)

    calls.refresh(manager)

    assert_colors(calls, managers_of(manager), "2")
    assert len(log.entries) == 1
    assert "rules" in log.entries[0]
    assert "a bug in" in log.entries[0]
    # A restart must not find the rules that were replaced, if the cache can forget them.
    assert cache.has(CACHE_KEY) == ("delete" in broken)


def test_a_cache_entry_in_the_way_is_replaced(calls: Calls) -> None:
    class Locked(InMemoryCache):
        def set(self, key: str, value: str, ttl_seconds: int) -> None:
            if key in self._store:
                raise PermissionError("the old entry can't be written")
            super().set(key, value, ttl_seconds)

    log = ProblemLog()
    cache = Locked()
    cache.set(CACHE_KEY, json.dumps(color_file("old")), HOUR)
    manager = calls.manager(FakeApi(), cache=cache, logger=log)

    calls.refresh(manager)

    assert json.loads(cache.get(CACHE_KEY) or "")["flags"] == color_file("1")["flags"]
    assert log.entries == []


class BrokenLogger(ProblemLog):
    """Raises for the entries about a load, not for those about an attempt."""

    def warning(self, msg: object, *args: object, **kwargs: Any) -> None:
        super().warning(msg, *args)
        if "attempt" not in kwargs.get("extra", {}):
            raise RuntimeError("a bug in the logger")


def test_a_logger_that_fails_changes_nothing(calls: Calls, clock: Clock) -> None:
    log = BrokenLogger()
    api = FakeApi(status=403)
    manager = calls.manager(api, logger=log)

    assert_colors(calls, managers_of(manager), "default")
    assert api.asked == 1
    assert_one_warning(log, "defaults", "403")
    assert_refresh_fails(calls, manager, 403)

    api.status = 200
    clock.advance(31)
    assert_colors(calls, managers_of(manager), "3")


def test_an_operating_system_error_is_a_failed_load(calls: Calls, clock: Clock) -> None:
    """``requests`` lets one through when the certificates are gone, for example."""

    def no_certificates() -> None:
        raise OSError("no certificates")

    log = ProblemLog()
    api = FakeApi()
    manager = calls.manager(api, ttl=60, logger=log)
    assert_colors(calls, [manager], "1")
    clock.advance(61)
    api.during_request = no_certificates

    assert_colors(calls, managers_of(manager), "1")
    assert_one_warning(log, "old rules", "no certificates")
    with pytest.raises(OSError, match="no certificates"):
        calls.refresh(manager)
