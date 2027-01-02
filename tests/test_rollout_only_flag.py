"""A flag whose only published value is in its rollout: both managers, cache and download."""

from __future__ import annotations

import json
from typing import Any

import pytest
from rule_loading import CACHE_KEY

from zenmanage import Attribute, Context
from zenmanage.async_flag_manager import AsyncFlagManager
from zenmanage.cache import InMemoryCache
from zenmanage.errors import EvaluationError
from zenmanage.flag import Flag
from zenmanage.flag_manager import FlagManager
from zenmanage.rollout import is_in_bucket
from zenmanage.rule_engine import RuleEngine

SALT = "test-salt"
PERCENTAGE = 50


def _identifier(inside: bool) -> str:
    return next(
        f"user-{number}"
        for number in range(1000)
        if is_in_bucket(SALT, f"user-{number}", PERCENTAGE) is inside
    )


INSIDE = Context.single("user", _identifier(True))
OUTSIDE = Context.single("user", _identifier(False))


def _value(text: str) -> dict:
    return {"version": "tar_1", "value": {"version": "val_1", "value": {"string": text}}}


def _country_rule(country: str, text: str) -> dict:
    return {
        "version": "rul_1",
        "position": 1,
        "criteria": {
            "selector": "attribute",
            "selector_subtype": "country",
            "comparer": "equal",
            "values": [country],
        },
        "value": {"version": "val_2", "value": {"string": text}},
    }


def _flag(key: str = "new-flag", **overrides: Any) -> dict:
    flag = {
        "version": "fla_1",
        "type": "string",
        "key": key,
        "name": key,
        "target": [],
        "rules": [],
        "rollout": {
            "target": _value("rollout"),
            "rules": [],
            "percentage": PERCENTAGE,
            "salt": SALT,
            "status": "active",
        },
    }
    flag.update(overrides)
    return flag


def _fine() -> dict:
    return _flag("fine", target=_value("served"), rollout=None)


# What a file can hold for a flag with no value of its own.
NO_BASE_VALUE = {
    "empty list": [],
    "empty object": {},
    "null": None,
    "no value": {"version": "tar_1"},
    "empty wrapper": {"version": "tar_1", "value": {"version": "val_1", "value": {}}},
}


class StubApiClient:
    rules_cache_key = CACHE_KEY

    def __init__(self, flags: list) -> None:
        self.flags = flags
        self.fetches = 0
        self.reports: list[str] = []

    def get_rules(self) -> dict:
        self.fetches += 1
        return {"version": "2026-01-01", "flags": self.flags}

    def report_usage(self, key: str, *args: object) -> None:
        self.reports.append(key)


class StubAsyncApiClient(StubApiClient):
    async def get_rules(self) -> dict:  # type: ignore[override]
        return StubApiClient.get_rules(self)

    async def report_usage(self, key: str, *args: object) -> None:  # type: ignore[override]
        self.reports.append(key)


def _cache(flags: list, source: str) -> InMemoryCache:
    cache = InMemoryCache()
    if source == "cache":
        cache.set(CACHE_KEY, json.dumps({"version": "2026-01-01", "flags": flags}), 300)
    return cache


def _sync(flags: list, source: str, context: Context) -> tuple:
    api = StubApiClient(flags)
    manager = FlagManager(api, _cache(flags, source), RuleEngine(), 300)
    return api, manager.with_context(context)


@pytest.mark.parametrize("source", ["cache", "download"])
@pytest.mark.parametrize("base", NO_BASE_VALUE.values(), ids=NO_BASE_VALUE.keys())
def test_a_context_inside_the_rollout_is_served_the_rollout_value(base: Any, source: str) -> None:
    flags = [_flag(target=base), _fine()]
    api, manager = _sync(flags, source, INSIDE)

    assert manager.single("new-flag", "fallback").as_string() == "rollout"
    assert manager.single("new-flag").as_string() == "rollout"
    assert [flag.key for flag in manager.all()] == ["new-flag", "fine"]
    assert manager.single("fine").as_string() == "served"
    assert api.fetches == (0 if source == "cache" else 1)


@pytest.mark.parametrize("source", ["cache", "download"])
@pytest.mark.parametrize("base", NO_BASE_VALUE.values(), ids=NO_BASE_VALUE.keys())
def test_a_context_outside_the_rollout_is_served_the_default(base: Any, source: str) -> None:
    flags = [_flag(target=base), _fine()]
    _, manager = _sync(flags, source, OUTSIDE)

    assert manager.single("new-flag", "fallback").as_string() == "fallback"
    with pytest.raises(EvaluationError, match="Flag not found: new-flag"):
        manager.single("new-flag")
    assert [flag.key for flag in manager.all()] == ["fine"]
    assert manager.single("fine").as_string() == "served"


def test_a_context_with_no_identifier_is_never_inside_the_rollout() -> None:
    _, manager = _sync([_flag(), _fine()], "download", Context("anonymous"))

    assert manager.single("new-flag", "fallback").as_string() == "fallback"
    assert [flag.key for flag in manager.all()] == ["fine"]


@pytest.mark.parametrize("percentage", [100, 0])
def test_the_whole_audience_is_in_or_out_at_the_ends(percentage: int) -> None:
    rollout = _flag()["rollout"]
    rollout["percentage"] = percentage
    _, manager = _sync([_flag(rollout=rollout)], "download", OUTSIDE)

    expected = ["new-flag"] if percentage == 100 else []
    assert [flag.key for flag in manager.all()] == expected


def test_a_rollout_rule_is_evaluated_inside_the_rollout() -> None:
    rollout = _flag()["rollout"]
    rollout["rules"] = [_country_rule("US", "rollout-us")]
    flags = [_flag(rollout=rollout)]
    us = Context.single("user", INSIDE.identifier or "").add_attribute(
        Attribute.from_strings("country", ["US"])
    )
    _, matching = _sync(flags, "download", us)
    _, other = _sync(flags, "download", INSIDE)

    assert matching.single("new-flag").as_string() == "rollout-us"
    assert other.single("new-flag").as_string() == "rollout"


def test_rules_on_a_flag_with_no_value_of_its_own_are_not_evaluated() -> None:
    us = Context.single("user", OUTSIDE.identifier or "").add_attribute(
        Attribute.from_strings("country", ["US"])
    )
    flags = [_flag(rules=[_country_rule("US", "base-rule")])]
    _, manager = _sync(flags, "download", us)

    assert manager.single("new-flag", "fallback").as_string() == "fallback"
    assert manager.all() == []


def test_usage_is_reported_for_a_served_flag_and_not_for_a_missing_one_with_no_default() -> None:
    api, inside = _sync([_flag()], "download", INSIDE)
    inside.single("new-flag")
    assert api.reports == ["new-flag"]

    api, outside = _sync([_flag()], "download", OUTSIDE)
    with pytest.raises(EvaluationError):
        outside.single("new-flag")
    assert api.reports == []


def test_a_flag_with_no_value_of_its_own_is_not_warned_about_as_unreadable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    api = StubApiClient([_flag(), _fine()])
    manager = FlagManager(
        api, InMemoryCache(), RuleEngine(), 300, logging.getLogger("zenmanage.test")
    ).with_context(OUTSIDE)

    with caplog.at_level(logging.WARNING):
        manager.all()

    assert caplog.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["cache", "download"])
async def test_the_async_manager_serves_the_rollout_value_inside_only(source: str) -> None:
    flags = [_flag(), _fine()]
    api = StubAsyncApiClient(flags)
    base = AsyncFlagManager(api, _cache(flags, source), RuleEngine(), 300)
    inside = base.with_context(INSIDE)
    outside = base.with_context(OUTSIDE)

    assert (await inside.single("new-flag", "fallback")).as_string() == "rollout"
    assert [flag.key for flag in await inside.all()] == ["new-flag", "fine"]
    assert (await outside.single("new-flag", "fallback")).as_string() == "fallback"
    with pytest.raises(EvaluationError, match="Flag not found: new-flag"):
        await outside.single("new-flag")
    assert [flag.key for flag in await outside.all()] == ["fine"]


def test_the_flag_keeps_no_base_target_and_reads_back_from_to_dict() -> None:
    flag = Flag.from_dict(_flag())  # type: ignore[arg-type]

    assert flag.target is None
    assert flag.to_dict()["target"] == {}
    assert Flag.from_dict(flag.to_dict()).target is None


def test_a_flag_with_a_value_of_its_own_still_serves_it_outside_the_rollout() -> None:
    flags = [_flag(target=_value("base"))]
    _, inside = _sync(flags, "download", INSIDE)
    _, outside = _sync(flags, "download", OUTSIDE)

    assert inside.single("new-flag").as_string() == "rollout"
    assert outside.single("new-flag").as_string() == "base"


@pytest.mark.parametrize("percentage", [100, 0])
def test_a_rollout_value_this_release_cannot_read_is_missing(percentage: int) -> None:
    rollout = _flag()["rollout"]
    rollout["target"] = {"value": {"value": {"duration": "PT5S"}}}
    rollout["percentage"] = percentage
    _, manager = _sync([_flag(rollout=rollout)], "download", INSIDE)

    assert manager.single("new-flag", "fallback").as_string() == "fallback"
    assert manager.all() == []


def test_cached_file_is_kept_as_it_arrived() -> None:
    flags = [_flag(), _fine()]
    cache = _cache(flags, "cache")
    api = StubApiClient(flags)
    FlagManager(api, cache, RuleEngine(), 300).with_context(OUTSIDE).all()

    assert json.loads(cache.get(CACHE_KEY) or "")["flags"] == json.loads(json.dumps(flags))
    assert api.fetches == 0
