"""A flag of a known type whose chosen value the SDK can't read is missing, on both managers.

The value is checked after the rollout and the rules have chosen it. A context that is served
a value it can't read gets the flag as missing: ``single()`` serves the default and ``all()``
leaves it out. Every other context is served as before.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import pytest
from rule_loading import CACHE_KEY

from zenmanage import Context
from zenmanage.async_flag_manager import AsyncFlagManager
from zenmanage.cache import InMemoryCache
from zenmanage.defaults_collection import DefaultsCollection
from zenmanage.errors import EvaluationError
from zenmanage.flag import Flag
from zenmanage.flag_manager import FlagManager
from zenmanage.rule_engine import RuleEngine

ALICE = Context.single("user", "alice")
BOB = Context.single("user", "bob")
ANONYMOUS = Context("anonymous")

# What a value can hold that a string flag can't read.
UNREADABLE = {
    "an unknown wrapper": {"duration": "PT5S"},
    "a value of another type": {"boolean": True},
    "a wrapper of the wrong shape": {"string": 7},
    "a null wrapper": {"string": None},
}


def _value(wrapper: dict) -> dict:
    return {"version": "1", "value": wrapper}


def _target(wrapper: dict) -> dict:
    return {"version": "1", "value": _value(wrapper)}


def _rule(wrapper: dict, who: str = "alice", position: int = 1) -> dict:
    return {
        "version": "1",
        "description": "rule",
        "position": position,
        "criteria": {
            "selector": "context",
            "comparer": "equal",
            "values": [{"identifier": who}],
        },
        "value": _value(wrapper),
    }


def _rollout(wrapper: dict, percentage: int = 100, rules: Optional[list] = None) -> dict:
    return {
        "target": _target(wrapper),
        "rules": rules or [],
        "percentage": percentage,
        "salt": "salt",
        "status": "active",
    }


def _flag(key: str = "odd", flag_type: str = "string", **overrides: Any) -> dict:
    flag = {
        "version": "1",
        "type": flag_type,
        "key": key,
        "name": key,
        "target": _target({"string": "base"}),
        "rules": [],
    }
    flag.update(overrides)
    return flag


GOOD = _flag("good", target=_target({"string": "live"}))


class RecordingApiClient:
    rules_cache_key = CACHE_KEY

    def __init__(self, flags: list) -> None:
        self.flags = flags
        self.usage: list[tuple] = []

    def get_rules(self) -> dict:
        return {"version": "1", "flags": self.flags}

    def report_usage(self, key: str, context: object, default: object) -> None:
        self.usage.append((key, default))


class RecordingAsyncApiClient(RecordingApiClient):
    async def get_rules(self) -> dict:  # type: ignore[override]
        return RecordingApiClient.get_rules(self)

    async def report_usage(self, key: str, context: object, default: object) -> None:  # type: ignore[override]
        self.usage.append((key, default))


def _manager(
    flags: list, context: Context, logger: Optional[logging.Logger] = None
) -> tuple[RecordingApiClient, FlagManager]:
    api = RecordingApiClient(flags)
    manager = FlagManager(api, InMemoryCache(), RuleEngine(), 300, logger)  # type: ignore[arg-type]
    return api, manager.with_context(context)


def _all_keys(manager: FlagManager) -> list[str]:
    return [flag.key for flag in manager.all()]


@pytest.mark.parametrize("wrapper", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_an_unreadable_base_value_is_missing(wrapper: dict) -> None:
    api, manager = _manager([_flag(target=_target(wrapper)), GOOD], BOB)

    assert manager.single("odd", "fallback").as_string() == "fallback"
    assert manager.single("good").as_string() == "live"
    assert _all_keys(manager) == ["good"]
    with pytest.raises(EvaluationError, match="Flag not found: odd"):
        manager.single("odd")
    # Reported with the default, as for any flag that is missing.
    assert ("odd", "fallback") in api.usage


def test_a_default_from_the_collection_is_listed_and_served() -> None:
    _, manager = _manager([_flag(target=_target(UNREADABLE["an unknown wrapper"]))], BOB)
    manager = manager.with_defaults(DefaultsCollection.from_dict({"odd": "from-collection"}))

    assert manager.single("odd").as_string() == "from-collection"


@pytest.mark.parametrize("wrapper", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_an_unreadable_value_of_a_matching_rule_is_missing_without_falling_through(
    wrapper: dict,
) -> None:
    rules = [_rule(wrapper), _rule({"string": "second"}, position=2)]
    flags = [_flag(rules=rules)]

    # The context that matches the rule is not served the rule after it, or the base value.
    _, alice = _manager(flags, ALICE)
    assert alice.single("odd", "fallback").as_string() == "fallback"
    assert _all_keys(alice) == []
    # Another context is served as before.
    _, bob = _manager(flags, BOB)
    assert bob.single("odd", "fallback").as_string() == "base"
    assert _all_keys(bob) == ["odd"]


@pytest.mark.parametrize("wrapper", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_an_unreadable_rollout_value_is_missing_inside_the_rollout(wrapper: dict) -> None:
    inside = [_flag(rollout=_rollout(wrapper, percentage=100))]
    _, manager = _manager(inside, ALICE)
    assert manager.single("odd", "fallback").as_string() == "fallback"
    assert _all_keys(manager) == []

    outside = [_flag(rollout=_rollout(wrapper, percentage=0))]
    _, manager = _manager(outside, ALICE)
    assert manager.single("odd", "fallback").as_string() == "base"
    assert _all_keys(manager) == ["odd"]


def test_an_unreadable_value_of_a_rollout_rule_is_missing() -> None:
    rollout = _rollout({"string": "rolled"}, rules=[_rule({"duration": "PT5S"})])
    flags = [_flag(rollout=rollout)]

    _, alice = _manager(flags, ALICE)
    assert alice.single("odd", "fallback").as_string() == "fallback"
    _, bob = _manager(flags, BOB)
    assert bob.single("odd", "fallback").as_string() == "rolled"


def test_a_readable_rule_serves_over_an_unreadable_base_value() -> None:
    flags = [_flag(target=_target({"duration": "PT5S"}), rules=[_rule({"string": "ruled"})])]

    _, alice = _manager(flags, ALICE)
    assert alice.single("odd", "fallback").as_string() == "ruled"
    _, bob = _manager(flags, BOB)
    assert bob.single("odd", "fallback").as_string() == "fallback"


def test_a_readable_rollout_serves_over_an_unreadable_base_value() -> None:
    flags = [_flag(target=_target({"duration": "PT5S"}), rollout=_rollout({"string": "rolled"}))]

    _, inside = _manager(flags, ALICE)
    assert inside.single("odd", "fallback").as_string() == "rolled"
    # Without an identifier a context is never inside the rollout.
    _, anonymous = _manager(flags, ANONYMOUS)
    assert anonymous.single("odd", "fallback").as_string() == "fallback"


@pytest.mark.parametrize(
    ("flag_type", "wrapper"),
    [
        ("boolean", {"string": "yes"}),
        ("boolean", {"boolean": "true"}),
        ("number", {"string": "1"}),
        ("number", {"number": "1"}),
        ("number", {"number": True}),
        ("json", {"string": "x"}),
        ("json", {"json": 5}),
        ("json", {"json": "text"}),
        ("json", {"json": True}),
        ("json", {"json": None}),
    ],
)
def test_the_value_is_checked_against_the_type_of_the_flag(flag_type: str, wrapper: dict) -> None:
    _, manager = _manager([_flag(flag_type=flag_type, target=_target(wrapper)), GOOD], BOB)

    assert _all_keys(manager) == ["good"]
    assert manager.single("odd", "fallback").as_string() == "fallback"


@pytest.mark.parametrize(
    ("flag_type", "wrapper"),
    [
        ("boolean", {"boolean": False}),
        ("string", {"string": ""}),
        ("number", {"number": 0}),
        ("number", {"number": 1.5}),
        ("json", {"json": {}}),
        ("json", {"json": []}),
        ("json", {"json": {"a": 1}}),
    ],
)
def test_a_falsy_value_of_the_right_type_is_still_served(flag_type: str, wrapper: dict) -> None:
    _, manager = _manager([_flag(flag_type=flag_type, target=_target(wrapper))], BOB)

    assert _all_keys(manager) == ["odd"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["base", "rule", "rollout"])
async def test_the_async_manager_treats_an_unreadable_value_as_missing(source: str) -> None:
    odd = {"duration": "PT5S"}
    flag = {
        "base": _flag(target=_target(odd)),
        "rule": _flag(rules=[_rule(odd)]),
        "rollout": _flag(rollout=_rollout(odd)),
    }[source]
    api = RecordingAsyncApiClient([flag, GOOD])
    manager = AsyncFlagManager(api, InMemoryCache(), RuleEngine(), 300).with_context(ALICE)  # type: ignore[arg-type]

    assert (await manager.single("odd", "fallback")).as_string() == "fallback"
    assert (await manager.single("good")).as_string() == "live"
    assert [flag.key for flag in await manager.all()] == ["good"]
    with pytest.raises(EvaluationError, match="Flag not found: odd"):
        await manager.single("odd")
    assert ("odd", "fallback") in api.usage


@pytest.mark.asyncio
async def test_the_async_manager_still_serves_the_other_contexts() -> None:
    flags = [_flag(rules=[_rule({"duration": "PT5S"})])]
    api = RecordingAsyncApiClient(flags)
    manager = AsyncFlagManager(api, InMemoryCache(), RuleEngine(), 300)  # type: ignore[arg-type]

    assert (await manager.with_context(BOB).single("odd", "fallback")).as_string() == "base"


def test_a_served_flag_reports_usage_without_the_unreadable_default() -> None:
    api, manager = _manager([_flag()], BOB)

    manager.single("odd")

    assert api.usage == [("odd", None)]


def test_an_unreadable_value_is_logged_at_debug_with_the_flag_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, manager = _manager(
        [_flag(target=_target({"duration": "PT5S"}))], BOB, logging.getLogger("zenmanage.test")
    )

    with caplog.at_level(logging.DEBUG, logger="zenmanage.test"):
        manager.single("odd", "fallback")

    debug = [record for record in caplog.records if record.levelno == logging.DEBUG]
    assert [record.args for record in debug] == [("odd",)]


def test_has_readable_value_on_a_flag_built_by_hand() -> None:
    def build(flag_type: str, raw: object) -> Flag:
        return Flag("1", flag_type, "k", "k", {"value": {"value": raw}}, [])  # type: ignore[arg-type]

    assert build("string", {"string": "x"}).has_readable_value()
    assert not build("string", "plain").has_readable_value()
    assert not build("string", {}).has_readable_value()
    assert not build("boolean", {"string": "x"}).has_readable_value()
