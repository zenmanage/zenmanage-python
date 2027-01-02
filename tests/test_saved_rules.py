"""The cache keeps the rules for 30 days past the TTL, for an app that restarts while the API is
down (ZEN-1762). They are used only when the API fails. Everything here goes through the SDK's own
write path, unless it says otherwise, and runs on the sync and on the async manager."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

import pytest
from rule_loading import (
    CACHE_KEY,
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
    managers_of,
)

from zenmanage import Cache, FileSystemCache, InMemoryCache

TIME_FIELD = "zenmanage_asked_at"

pytestmark = pytest.mark.usefixtures("clock")


@pytest.fixture(params=["memory", "filesystem"])
def open_cache(request: pytest.FixtureRequest, tmp_path: Path) -> Callable[[], Cache]:
    """Opens the cache, as each run of an app does. The memory cache is one that outlives a run."""
    if request.param == "filesystem":
        return lambda: FileSystemCache(str(tmp_path))
    memory = InMemoryCache()
    return lambda: memory


def _save_rules(calls: Calls, api: FakeApi, cache: Cache, ttl: int = HOUR) -> None:
    """An earlier run of the app."""
    assert_colors(calls, [calls.manager(api, ttl, cache)], "1")


@pytest.mark.parametrize(
    "age", [HOUR + 1, HOUR + 30 * DAY - 60], ids=["just past the TTL", "almost 30 days past it"]
)
def test_saved_rules_serve_a_restart_in_an_outage(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache], age: int
) -> None:
    api = FakeApi()
    _save_rules(calls, api, open_cache())
    clock.advance(age)
    api.status = 500

    log = ProblemLog()
    restarted = calls.manager(api, cache=open_cache(), logger=log)
    assert_colors(calls, managers_of(restarted), "1")
    assert api.asked == 1 + 3  # the API is asked first
    assert_one_warning(log, "old rules", "500")

    api.status = 200
    clock.advance(29)
    assert_colors(calls, managers_of(restarted), "1")
    assert api.asked == 4
    clock.advance(2)
    assert_colors(calls, managers_of(restarted), "5")


def test_saved_rules_past_the_ttl_do_not_serve_a_restart_when_the_api_works(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache]
) -> None:
    api = FakeApi()
    _save_rules(calls, api, open_cache())
    clock.advance(HOUR + 1)
    assert_colors(calls, managers_of(calls.manager(api, cache=open_cache())), "2")


def test_saved_rules_are_gone_after_30_days(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache]
) -> None:
    api = FakeApi()
    _save_rules(calls, api, open_cache())
    clock.advance(HOUR + 30 * DAY + 1)
    api.status = 403

    log = ProblemLog()
    assert_colors(calls, managers_of(calls.manager(api, cache=open_cache(), logger=log)), "default")
    assert_one_warning(log, "defaults", "403")


def test_saved_rules_are_used_for_the_rest_of_their_ttl(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache]
) -> None:
    api = FakeApi()
    _save_rules(calls, api, open_cache())
    clock.advance(50 * 60)

    restarted = calls.manager(api, cache=open_cache())
    assert_colors(calls, managers_of(restarted), "1")
    clock.advance(9 * 60)
    assert_colors(calls, managers_of(restarted), "1")
    assert api.asked == 1
    clock.advance(2 * 60)
    assert_colors(calls, managers_of(restarted), "2")


def test_all_uses_the_saved_rules_in_an_outage(calls: Calls, clock: Clock) -> None:
    api, cache = FakeApi(), InMemoryCache()
    _save_rules(calls, api, cache)
    clock.advance(HOUR + 1)
    api.status = 403
    flags = calls.all(calls.manager(api, cache=cache))
    assert [(flag.key, flag.as_string()) for flag in flags] == [("color", "1")]


def test_a_failed_refresh_as_the_first_load_serves_the_saved_rules(
    calls: Calls, clock: Clock
) -> None:
    """An app can refresh before it evaluates anything. The rules of an earlier run are then the
    old rules, and the next load still asks the API, although they are within their TTL."""
    api, cache = FakeApi(), InMemoryCache()
    _save_rules(calls, api, cache)
    clock.advance(60)

    log = ProblemLog()
    restarted = calls.manager(api, cache=cache, logger=log)
    api.status = 403
    assert_refresh_fails(calls, restarted, 403)
    assert_colors(calls, managers_of(restarted), "1")
    assert api.asked == 2
    assert_one_warning(log, "old rules", "403")

    api.status = 200
    clock.advance(31)
    assert_colors(calls, managers_of(restarted), "3")


def test_newer_saved_rules_replace_older_ones_when_a_reload_fails(
    calls: Calls, clock: Clock
) -> None:
    """Processes can share a cache. A process with few requests must not serve values from long ago
    when newer ones are at hand."""
    api, shared = FakeApi(), InMemoryCache()
    log = ProblemLog()
    quiet = calls.manager(api, 10, shared, log)
    refreshing, busy = calls.manager(api, 10, shared), calls.manager(api, 10, shared)
    assert_colors(calls, [quiet, refreshing], "1")
    clock.advance(HOUR)
    assert_colors(calls, [busy], "2")
    clock.advance(11)
    api.status = 403

    assert_colors(calls, managers_of(quiet), "2")
    assert api.asked == 3
    assert_one_warning(log, "old rules", "403")

    # A failed refresh changes nothing.
    assert_refresh_fails(calls, refreshing, 403)
    assert_colors(calls, managers_of(refreshing), "1")


class ReadOnly(InMemoryCache):
    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        raise PermissionError("read-only")

    def delete(self, key: str) -> None:
        raise PermissionError("read-only")


def test_older_saved_rules_never_replace_newer_ones(calls: Calls, clock: Clock) -> None:
    api, cache = FakeApi(), InMemoryCache()
    _save_rules(calls, api, cache)
    clock.advance(HOUR + 1)
    read_only = ReadOnly()
    read_only._store = cache._store
    manager = calls.manager(api, cache=read_only)
    assert_colors(calls, managers_of(manager), "2")
    clock.advance(HOUR + 1)
    api.status = 403
    assert_colors(calls, managers_of(manager), "2")


def _save_color(cache: Cache, color: str, asked_at: object) -> None:
    """An entry as another process saves it."""
    cache.set(CACHE_KEY, json.dumps({**color_file(color), TIME_FIELD: asked_at}), 1000 * DAY)


def _saved_color(cache: Cache) -> object:
    entry = json.loads(cache.get(CACHE_KEY) or "")
    return entry["flags"][0]["target"]["value"]["value"]["string"]


@pytest.mark.parametrize("ttl", [HOUR, 0])
def test_a_slow_load_leaves_newer_rules_that_another_process_saved(
    calls: Calls, clock: Clock, ttl: int
) -> None:
    """Processes that share a cache can load the rules at the same time (ZEN-2785)."""
    api, cache = FakeApi(), InMemoryCache()

    def save_newer() -> None:
        clock.advance(5)
        _save_color(cache, "newer", clock.time())

    api.during_request = save_newer
    manager = calls.manager(api, ttl, cache)
    assert_colors(calls, managers_of(manager), "newer")
    assert _saved_color(cache) == "newer"

    api.during_request = lambda: None
    clock.advance(HOUR - 1)
    assert_colors(calls, managers_of(manager), "newer")
    clock.advance(2)
    assert_colors(calls, managers_of(manager), "2" if ttl else "newer")


def test_a_slow_load_replaces_older_rules_that_another_process_saved(
    calls: Calls, clock: Clock
) -> None:
    api, cache = FakeApi(), InMemoryCache()
    older = clock.time() - 1
    api.during_request = lambda: _save_color(cache, "older", older)
    assert_colors(calls, managers_of(calls.manager(api, cache=cache)), "1")
    assert _saved_color(cache) == "1"


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("hours_back", [[2], [2, 0], [2, -3, 2]])
def test_replaced_rules_do_not_come_back_when_the_clock_was_set_back(
    calls: Calls, clock: Clock, hours_back: list[int], restarts: bool
) -> None:
    """The cache still has them, with a later time, because it can't be written (ZEN-2792)."""
    api, cache = FakeApi(), ReadOnly()
    InMemoryCache.set(
        cache, CACHE_KEY, json.dumps({**color_file("old"), TIME_FIELD: clock.time()}), 1000 * DAY
    )
    manager = calls.manager(api, cache=cache)
    assert_colors(calls, managers_of(manager), "old")

    if restarts:
        manager = calls.manager(api, cache=cache)
    for hours in hours_back:
        clock.set_back(hours * HOUR)
        clock.advance(5)
        calls.refresh(manager)
        assert_colors(calls, managers_of(manager), str(api.asked))
    newest = str(api.asked)

    clock.advance(2 * HOUR)
    api.status = 403
    assert_colors(calls, managers_of(manager), newest)


@pytest.mark.parametrize("ahead", [31, 1000 * DAY])
def test_saved_rules_from_far_ahead_count_as_old(calls: Calls, clock: Clock, ahead: int) -> None:
    api, cache = FakeApi(), InMemoryCache()
    _save_color(cache, "ahead", clock.time() + ahead)
    assert_colors(calls, managers_of(calls.manager(api, cache=cache)), "1")
    assert _saved_color(cache) == "1"

    _save_color(cache, "ahead", clock.time() + ahead)
    api.status = 403
    assert_colors(calls, managers_of(calls.manager(api, cache=cache)), "ahead")


class RecordingCache(InMemoryCache):
    """A cache that remembers the keys it was asked for and the lifetimes it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.keys: set[str] = set()
        self.lifetimes: list[int] = []

    def get(self, key: str) -> Optional[str]:
        self.keys.add(key)
        return super().get(key)

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self.keys.add(key)
        self.lifetimes.append(ttl_seconds)
        super().set(key, value, ttl_seconds)

    def has(self, key: str) -> bool:
        self.keys.add(key)
        return super().has(key)

    def delete(self, key: str) -> None:
        self.keys.add(key)
        super().delete(key)


@pytest.mark.parametrize(
    ("ttl", "expected"), [(HOUR, HOUR + 30 * DAY), (10, 10 + 30 * DAY), (0, 30 * DAY)]
)
def test_the_lifetime_given_to_the_cache(calls: Calls, ttl: int, expected: int) -> None:
    cache = RecordingCache()
    assert_colors(calls, [calls.manager(FakeApi(), ttl, cache)], "1")
    assert cache.lifetimes == [expected]
    assert isinstance(cache.lifetimes[0], int)


def test_the_key_of_older_releases_is_neither_read_nor_written(calls: Calls, clock: Clock) -> None:
    """2.2.0 would use an entry that was kept past its TTL without ever loading the rules again."""
    api, cache = FakeApi(), RecordingCache()
    old = json.dumps(color_file("old"))
    for key in ("zenmanage_rules", "zenmanage_rules_v2", "zenmanage_rules_v3"):
        InMemoryCache.set(cache, key, old, 1000 * DAY)
    manager = calls.manager(api, cache=cache)

    assert_colors(calls, managers_of(manager), "1")
    calls.refresh(manager)
    clock.advance(HOUR + 1)
    api.status = 403
    assert_colors(calls, managers_of(manager), "2")

    assert cache.keys == {CACHE_KEY}
    for key in ("zenmanage_rules", "zenmanage_rules_v2", "zenmanage_rules_v3"):
        assert InMemoryCache.get(cache, key) == old


def test_the_entry_says_when_the_api_was_asked(calls: Calls, clock: Clock) -> None:
    api, cache = FakeApi(), InMemoryCache()
    asked_at = clock.time()
    api.during_request = lambda: clock.advance(5)
    _save_rules(calls, api, cache)

    entry = json.loads(cache.get(CACHE_KEY) or "")
    assert entry[TIME_FIELD] == asked_at
    assert entry["flags"] == color_file("1")["flags"]
    assert entry["version"] == "2026-01-01"


# --- Without a TTL ---


def test_without_a_ttl_a_restart_asks_the_api(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache]
) -> None:
    """As before: a TTL of 0 never let a restart use saved rules without asking."""
    api = FakeApi()
    _save_rules(calls, api, open_cache(), ttl=0)
    assert_colors(calls, managers_of(calls.manager(api, 0, open_cache())), "2")


def test_without_a_ttl_a_restart_in_an_outage_uses_the_saved_rules(
    calls: Calls, clock: Clock, open_cache: Callable[[], Cache]
) -> None:
    api = FakeApi()
    _save_rules(calls, api, open_cache(), ttl=0)
    clock.advance(29 * DAY)
    api.status = 403
    restarted = calls.manager(api, 0, open_cache())
    assert_colors(calls, managers_of(restarted), "1")
    assert api.asked == 2


# --- Entries that the SDK didn't write ---


@pytest.mark.parametrize("ttl", [HOUR, 0])
def test_an_entry_without_a_time_counts_as_new(calls: Calls, clock: Clock, ttl: int) -> None:
    """An app may put one there, to start from a rules file of its own."""
    api, cache = FakeApi(), ForeverCache()
    cache.set(CACHE_KEY, json.dumps(color_file("seeded")), 0)
    manager = calls.manager(api, ttl, cache)
    assert_colors(calls, managers_of(manager), "seeded")
    clock.advance(HOUR - 1)
    assert_colors(calls, managers_of(manager), "seeded")
    assert api.asked == 0

    # It is good for one TTL, and never replaces the rules in memory.
    clock.advance(2)
    assert_colors(calls, managers_of(manager), "1" if ttl else "seeded")


def test_an_entry_without_a_time_serves_an_outage(calls: Calls, clock: Clock) -> None:
    api, cache = FakeApi(status=403), ForeverCache()
    cache.set(CACHE_KEY, json.dumps(color_file("seeded")), 0)
    manager = calls.manager(api, cache=cache)
    assert_colors(calls, [manager], "seeded")
    clock.advance(HOUR + 1)
    assert_colors(calls, managers_of(manager), "seeded")
    assert api.asked == 1


@pytest.mark.parametrize(
    "stored",
    ['"yesterday"', "[]", "{}", "NaN", "Infinity", "-Infinity", "1" + "0" * 400, "true"],
)
def test_an_entry_with_a_time_that_makes_no_sense_counts_as_old(calls: Calls, stored: str) -> None:
    """How old it is can't be told, so the API is asked first. It still serves an outage."""
    entry = json.dumps(color_file("odd"))[:-1] + f', "{TIME_FIELD}": {stored}}}'
    cache = InMemoryCache()
    cache.set(CACHE_KEY, entry, HOUR)

    assert_colors(calls, [calls.manager(FakeApi(status=403), cache=cache)], "odd")
    assert_colors(calls, [calls.manager(FakeApi(), cache=cache)], "1")


@pytest.mark.parametrize("entry", ["{", "[]", "null", '{"flags": {}}', '{"version": "1"}', "3"])
def test_an_entry_that_is_no_rules_file_is_ignored(calls: Calls, entry: str) -> None:
    for status, expected in ((200, "1"), (403, "default")):
        cache = InMemoryCache()
        cache.set(CACHE_KEY, entry, HOUR)
        manager = calls.manager(FakeApi(status=status), cache=cache)
        assert_colors(calls, managers_of(manager), expected)
