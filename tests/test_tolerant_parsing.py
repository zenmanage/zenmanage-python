"""A rules file the SDK can't fully read, on both managers, from the cache and from a download."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import pytest
from rule_loading import CACHE_KEY

from zenmanage import Context
from zenmanage.async_flag_manager import AsyncFlagManager
from zenmanage.cache import InMemoryCache
from zenmanage.errors import EvaluationError
from zenmanage.flag import Flag
from zenmanage.flag_manager import FlagManager
from zenmanage.rule_engine import RuleEngine

USER = Context.single("user", "user-1")


def _value(text: str) -> dict:
    return {"value": {"value": {"string": text}}}


def _flag(key: str = "bad", **overrides: Any) -> dict:
    flag = {
        "version": "fla_1",
        "type": "string",
        "key": key,
        "name": key,
        "target": _value("served"),
        "rules": [],
    }
    flag.update(overrides)
    return flag


def _without(field: str) -> dict:
    flag = _flag()
    del flag[field]
    return flag


def _rollout(**overrides: Any) -> dict:
    rollout = {"target": _value("rollout"), "rules": [], "percentage": 100, "salt": "salt"}
    rollout.update(overrides)
    return rollout


UNREADABLE = {
    "no target": _without("target"),
    "no type": _without("type"),
    "no version": _without("version"),
    "no name": _without("name"),
    "type that is not a string": _flag(type=["string"]),
    "empty target list": _flag(target=[]),
    "empty target list with a rollout that has no target": _flag(
        target=[], rollout=_rollout(target=[])
    ),
    "empty target list with a rollout that is not an object": _flag(target=[], rollout="active"),
    "empty target list with a rollout rule without a value": _flag(
        target=[], rollout=_rollout(rules=[{}])
    ),
    "null target": _flag(target=None),
    "target without a value": _flag(target={"version": "tar_1"}),
    "empty value wrapper": _flag(target={"value": {"value": {}}}),
    "value that is not an object": _flag(target={"value": {"value": "served"}}),
    "rule without a value": _flag(rules=[{"version": "rul_1"}]),
    "rule that is not an object": _flag(rules=["rule"]),
    "clause that is null": _flag(rules=[{**_value("rule"), "clauses": [None]}]),
    "clauses that are not a list": _flag(rules=[{**_value("rule"), "clauses": {"a": "b"}}]),
    "criteria that are not an object": _flag(rules=[{**_value("rule"), "criteria": ["a"]}]),
    "selector that is not a string": _flag(
        rules=[{**_value("rule"), "criteria": {"selector": ["context"], "comparer": "equal"}}]
    ),
    "comparer that is not a string": _flag(
        rules=[{**_value("rule"), "criteria": {"selector": "segment", "comparer": ["equal"]}}]
    ),
    "rollout clause that is null": _flag(
        rollout=_rollout(rules=[{**_value("rule"), "clauses": [None]}])
    ),
    "rollout rule without a value": _flag(rollout=_rollout(rules=[{}])),
    "rollout that is not an object": _flag(rollout="active"),
    "null percentage": _flag(rollout=_rollout(percentage=None)),
    "infinite percentage": _flag(rollout=_rollout(percentage=float("inf"))),
    "entry that is not an object": "bad",
}


class StubApiClient:
    rules_cache_key = CACHE_KEY

    def __init__(self, flags: list) -> None:
        self.flags = flags
        self.fetches = 0

    def get_rules(self) -> dict:
        self.fetches += 1
        return {"version": "2026-01-01", "flags": self.flags}

    def report_usage(self, *args: object) -> None:
        pass


class StubAsyncApiClient(StubApiClient):
    async def get_rules(self) -> dict:  # type: ignore[override]
        return StubApiClient.get_rules(self)

    async def report_usage(self, *args: object) -> None:  # type: ignore[override]
        pass


def _cached(flags: list) -> InMemoryCache:
    cache = InMemoryCache()
    cache.set(CACHE_KEY, json.dumps({"version": "2026-01-01", "flags": flags}), 300)
    return cache


def _sync(flags: list, cache: InMemoryCache, logger: Optional[logging.Logger] = None) -> tuple:
    api = StubApiClient(flags)
    return api, FlagManager(api, cache, RuleEngine(), 300, logger).with_context(USER)


@pytest.mark.parametrize("bad", UNREADABLE.values(), ids=UNREADABLE.keys())
@pytest.mark.parametrize("source", ["cache", "download"])
def test_an_unreadable_flag_is_treated_as_missing(bad: object, source: str) -> None:
    flags = [bad, _flag("good")]
    cache = _cached(flags) if source == "cache" else InMemoryCache()
    api, manager = _sync(flags, cache)

    assert manager.single("bad", "fallback").as_string() == "fallback"
    assert manager.single("good").as_string() == "served"
    assert [flag.key for flag in manager.all()] == ["good"]
    with pytest.raises(EvaluationError, match="Flag not found: bad"):
        manager.single("bad")
    assert api.fetches == (0 if source == "cache" else 1)
    # The cached file is kept as it arrived, for a later release to read.
    assert json.loads(cache.get(CACHE_KEY) or "")["flags"] == json.loads(json.dumps(flags))


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["cache", "download"])
async def test_the_async_manager_treats_an_unreadable_flag_as_missing(source: str) -> None:
    flags = [_flag(target=[]), _flag("good")]
    cache = _cached(flags) if source == "cache" else InMemoryCache()
    api = StubAsyncApiClient(flags)
    manager = AsyncFlagManager(api, cache, RuleEngine(), 300).with_context(USER)

    assert (await manager.single("bad", "fallback")).as_string() == "fallback"
    assert (await manager.single("good")).as_string() == "served"
    assert [flag.key for flag in await manager.all()] == ["good"]
    assert api.fetches == (0 if source == "cache" else 1)


def test_an_unreadable_flag_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    flags = [_flag(target=[]), "nameless", _flag("good")]
    _, manager = _sync(flags, InMemoryCache(), logging.getLogger("zenmanage.test"))

    with caplog.at_level(logging.WARNING):
        manager.refresh_rules()
        manager.refresh_rules()

    assert [record.args for record in caplog.records] == [("bad",), ("unknown",)]


VALUELESS_ROLLOUT_TARGETS = [
    None,
    [],
    {},
    {"value": None},
    {"value": []},
    {"value": {}},
    {"value": {"value": {}}},
    {"value": {"value": None}},
]


@pytest.mark.parametrize("target", VALUELESS_ROLLOUT_TARGETS, ids=repr)
@pytest.mark.parametrize("source", ["cache", "download"])
def test_a_rollout_with_no_value_of_its_own_is_ignored(target: Any, source: str) -> None:
    rule = {"criteria": None, "value": {"value": {"string": "rule"}}}
    rollout = _rollout(target=target, rules=[rule])
    if target is None:
        del rollout["target"]
    flags = [_flag("gradual", rollout=rollout), _flag("good")]
    cache = _cached(flags) if source == "cache" else InMemoryCache()
    api, manager = _sync(flags, cache)

    assert manager.single("gradual", "fallback").as_string() == "served"
    assert manager.single("gradual").as_string() == "served"
    assert [flag.key for flag in manager.all()] == ["gradual", "good"]
    assert api.fetches == (0 if source == "cache" else 1)
    assert json.loads(cache.get(CACHE_KEY) or "")["flags"] == json.loads(json.dumps(flags))


@pytest.mark.asyncio
async def test_the_async_manager_ignores_a_rollout_with_no_value_of_its_own() -> None:
    flags = [_flag("gradual", rollout=_rollout(target=[]))]
    api = StubAsyncApiClient(flags)
    manager = AsyncFlagManager(api, InMemoryCache(), RuleEngine(), 300).with_context(USER)

    assert (await manager.single("gradual", "fallback")).as_string() == "served"
    assert [flag.key for flag in await manager.all()] == ["gradual"]


MALFORMED_ROLLOUT_TARGETS = [
    "unexpected",
    ["unexpected"],
    {"value": "unexpected"},
    {"value": ["unexpected"]},
    {"value": {"value": "unexpected"}},
    {"value": {"value": ["unexpected"]}},
]


@pytest.mark.parametrize("target", MALFORMED_ROLLOUT_TARGETS, ids=repr)
def test_a_rollout_value_that_is_there_but_malformed_is_not_ignored(target: Any) -> None:
    flags = [_flag("gradual", rollout=_rollout(target=target)), _flag("good")]
    _, manager = _sync(flags, InMemoryCache())

    assert manager.single("gradual", "fallback").as_string() == "fallback"
    assert [flag.key for flag in manager.all()] == ["good"]


def test_a_rollout_value_the_sdk_cant_read_still_makes_the_flag_missing_inside_it() -> None:
    unreadable = {"value": {"value": {"duration": "PT5S"}}}
    flags = [_flag("gradual", rollout=_rollout(target=unreadable, percentage=100)), _flag("good")]
    _, manager = _sync(flags, InMemoryCache())

    assert manager.single("gradual", "fallback").as_string() == "fallback"
    assert [flag.key for flag in manager.all()] == ["good"]


def test_a_flag_with_no_value_and_a_rollout_with_no_value_is_still_dropped() -> None:
    flags = [_flag("gradual", target=[], rollout=_rollout(target=[])), _flag("good")]
    _, manager = _sync(flags, InMemoryCache())

    assert manager.single("gradual", "fallback").as_string() == "fallback"
    assert [flag.key for flag in manager.all()] == ["good"]


@pytest.mark.parametrize(("percentage", "expected"), [(150, "rollout"), (-50, "served")])
def test_a_percentage_outside_0_to_100_is_clamped(percentage: int, expected: str) -> None:
    flags = [_flag(rollout=_rollout(percentage=percentage))]
    _, manager = _sync(flags, InMemoryCache())

    assert manager.single("bad", "fallback").as_string() == expected
    assert [flag.as_string() for flag in manager.all()] == [expected]


@pytest.mark.parametrize("bad", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_from_dict_raises_for_an_entry_it_cannot_read(bad: Any) -> None:
    with pytest.raises((KeyError, TypeError, ValueError, OverflowError)):
        Flag.from_dict(bad)
