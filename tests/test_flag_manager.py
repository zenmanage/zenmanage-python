from __future__ import annotations

import json
from typing import Optional

import pytest
from rule_loading import CACHE_KEY

from zenmanage import Attribute, Context, DefaultsCollection
from zenmanage.api_client import ApiClient
from zenmanage.errors import EvaluationError, FetchRulesError, InvalidRulesError
from zenmanage.flag_manager import FlagManager
from zenmanage.rule_engine import RuleEngine


class StubApiClient:
    rules_cache_key = CACHE_KEY

    def __init__(self, flags: list[dict]) -> None:
        self.flags = flags
        self.reported: list[tuple[str, object, object]] = []

    def get_rules(self) -> dict:
        return {"version": "2026-01-01", "flags": self.flags}

    def report_usage(self, key: str, context: object = None, default_value: object = None) -> None:
        self.reported.append((key, context, default_value))


class StubCache:
    def __init__(self, cached: Optional[str] = None) -> None:
        self.cached = cached
        self.saved: Optional[str] = None

    def get(self, key: str) -> Optional[str]:
        return self.cached

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self.saved = value

    def has(self, key: str) -> bool:
        return self.cached is not None

    def delete(self, key: str) -> None:
        self.cached = None

    def clear(self) -> None:
        self.cached = None


def _base_flag(**overrides: object) -> dict:
    payload = {
        "version": "fla_1",
        "type": "boolean",
        "key": "new-ui",
        "name": "new-ui",
        "target": {"value": {"value": {"boolean": False}}},
        "rules": [],
    }
    payload.update(overrides)
    return payload


def test_single_returns_existing_flag() -> None:
    api = StubApiClient([_base_flag()])
    cache = StubCache()

    manager = FlagManager(api, cache, RuleEngine(), 300)
    flag = manager.single("new-ui")

    assert flag.as_bool() is False
    assert api.reported[0][0] == "new-ui"
    assert api.reported[0][2] is None


def test_single_reports_inline_default_when_flag_found() -> None:
    api = StubApiClient([_base_flag()])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flag = manager.single("new-ui", False)
    assert flag.as_bool() is False
    assert api.reported[-1] == ("new-ui", None, False)


def test_single_reports_defaults_collection_value_when_flag_found() -> None:
    api = StubApiClient([_base_flag()])
    defaults = DefaultsCollection.from_dict({"new-ui": True})
    manager = FlagManager(api, StubCache(), RuleEngine(), 300).with_defaults(defaults)

    flag = manager.single("new-ui")
    assert flag.as_bool() is False
    assert api.reported[-1] == ("new-ui", None, True)


def test_single_uses_inline_default() -> None:
    api = StubApiClient([])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flag = manager.single("missing", True)
    assert flag.as_bool() is True
    assert api.reported[-1] == ("missing", None, True)


def test_single_uses_defaults_collection() -> None:
    api = StubApiClient([])
    defaults = DefaultsCollection.from_dict({"welcome": "hello"})
    manager = FlagManager(api, StubCache(), RuleEngine(), 300).with_defaults(defaults)

    flag = manager.single("welcome")
    assert flag.as_string() == "hello"
    assert api.reported[-1] == ("welcome", None, "hello")


def test_single_missing_raises() -> None:
    manager = FlagManager(StubApiClient([]), StubCache(), RuleEngine(), 300)
    with pytest.raises(EvaluationError):
        manager.single("missing")


def test_with_context_and_with_defaults_return_flag_manager_instances() -> None:
    manager = FlagManager(StubApiClient([]), StubCache(), RuleEngine(), 300)

    assert isinstance(manager.with_context(Context.single("user", "u1")), FlagManager)
    assert isinstance(manager.with_defaults(DefaultsCollection()), FlagManager)


def test_rollout_path_evaluates_rollout_target() -> None:
    flag_data = _base_flag(
        rollout={
            "target": {"value": {"value": {"boolean": True}}},
            "rules": [],
            "percentage": 100,
            "salt": "salt",
            "status": "active",
        }
    )
    manager = FlagManager(StubApiClient([flag_data]), StubCache(), RuleEngine(), 300)
    flag = manager.with_context(Context.single("user", "user-1")).single("new-ui")
    assert flag.as_bool() is True


def test_rule_match_overrides_target_value() -> None:
    flag_data = _base_flag(
        type="string",
        target={"value": {"value": {"string": "fallback"}}},
        rules=[
            {
                "clauses": [{"attribute": "country", "operator": "equal", "value": "US"}],
                "value": {"value": {"string": "match"}},
            }
        ],
    )

    context = Context.single("user", "user-1")
    context.add_attribute(Attribute.from_strings("country", ["US"]))

    manager = FlagManager(StubApiClient([flag_data]), StubCache(), RuleEngine(), 300)
    flag = manager.with_context(context).single("new-ui")
    assert flag.as_string() == "match"


def test_loads_from_cache_before_api() -> None:
    cached = json.dumps({"version": "1", "flags": [_base_flag()]})
    api = StubApiClient([])
    manager = FlagManager(api, StubCache(cached), RuleEngine(), 300)

    flag = manager.single("new-ui")
    assert flag.key == "new-ui"


def test_refresh_rules_fetches_again() -> None:
    api = StubApiClient([_base_flag()])
    cache = StubCache()
    manager = FlagManager(api, cache, RuleEngine(), 300)

    manager.refresh_rules()
    assert cache.saved is not None


def test_clone_sees_parent_refresh() -> None:
    api = StubApiClient([_base_flag(type="string", target={"value": {"value": {"string": "old"}}})])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)
    clone = manager.with_context(Context.single("user", "u1"))

    clone.single("new-ui")

    api.flags = [_base_flag(type="string", target={"value": {"value": {"string": "new"}}})]
    manager.refresh_rules()

    assert clone.single("new-ui").as_string() == "new"


def test_parent_sees_clone_refresh() -> None:
    api = StubApiClient([_base_flag(type="string", target={"value": {"value": {"string": "old"}}})])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)
    clone = manager.with_context(Context.single("user", "u1"))

    manager.single("new-ui")

    api.flags = [_base_flag(type="string", target={"value": {"value": {"string": "new"}}})]
    clone.refresh_rules()

    assert manager.single("new-ui").as_string() == "new"


def test_all_returns_evaluated_flags() -> None:
    api = StubApiClient([_base_flag(key="f1"), _base_flag(key="f2")])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)
    flags = manager.all()
    assert [f.key for f in flags] == ["f1", "f2"]


def test_cached_invalid_json_falls_back_to_api() -> None:
    api = StubApiClient([_base_flag()])
    manager = FlagManager(api, StubCache("{"), RuleEngine(), 300)
    assert manager.single("new-ui").key == "new-ui"


def test_usage_context_included_for_non_anonymous() -> None:
    api = StubApiClient([_base_flag()])
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)
    context = Context.single("user", "u1")
    manager.with_context(context).single("new-ui")
    assert api.reported[-1][1] is context


def test_rollout_outside_bucket_with_rules_returns_fallback_target() -> None:
    flag_data = _base_flag(
        type="string",
        target={"value": {"value": {"string": "fallback"}}},
        rules=[],
        rollout={
            "target": {"value": {"value": {"string": "rollout"}}},
            "rules": [],
            "percentage": 0,
            "salt": "salt",
            "status": "active",
        },
    )
    manager = FlagManager(StubApiClient([flag_data]), StubCache(), RuleEngine(), 300)
    flag = manager.with_context(Context.single("user", "u1")).single("new-ui")
    assert flag.as_string() == "fallback"


def test_default_value_type_inference() -> None:
    manager = FlagManager(StubApiClient([]), StubCache(), RuleEngine(), 300)
    assert manager.single("n", 3.14).as_number() == 3.14
    assert manager.single("s", "hello").as_string() == "hello"


class RecordingLogger:
    """Minimal logger stub that records warning() calls for assertions."""

    def __init__(self) -> None:
        self.warnings: list[tuple[object, ...]] = []

    def debug(self, msg: object, *args: object, **kwargs: object) -> None:
        pass

    def info(self, msg: object, *args: object, **kwargs: object) -> None:
        pass

    def warning(self, msg: object, *args: object, **kwargs: object) -> None:
        self.warnings.append((msg, *args))

    def error(self, msg: object, *args: object, **kwargs: object) -> None:
        pass


def _enum_flag(**overrides: object) -> dict:
    """A flag using a type the API may start serving before this SDK knows about it."""
    payload = {
        "version": "fla_enum",
        "type": "enum",
        "key": "enum-flag",
        "name": "enum-flag",
        "target": {"value": {"value": {"enum": "north-america"}}},
        "rules": [],
    }
    payload.update(overrides)
    return payload


def _mixed_type_payload() -> list[dict]:
    return [
        _base_flag(key="bool-flag", type="boolean", target={"value": {"value": {"boolean": True}}}),
        _base_flag(key="str-flag", type="string", target={"value": {"value": {"string": "hello"}}}),
        _base_flag(key="num-flag", type="number", target={"value": {"value": {"number": 42}}}),
        _base_flag(
            key="json-flag",
            type="json",
            target={"value": {"value": {"json": {"nested": "value", "count": 3}}}},
        ),
        _enum_flag(),
    ]


def test_single_unrecognized_flag_type_resolves_to_inline_default() -> None:
    """A rules payload with a future/unknown flag type (e.g. "enum") must not raise, and the
    unknown flag must resolve to the caller's default rather than a garbage/mis-parsed value —
    while every other flag in the same payload evaluates normally."""
    api = StubApiClient(_mixed_type_payload())
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    assert manager.single("bool-flag", False).is_enabled() is True
    assert manager.single("str-flag", "fallback").as_string() == "hello"
    assert manager.single("num-flag", 0).as_number() == 42.0
    assert manager.single("json-flag", {}).as_json() == {"nested": "value", "count": 3}

    enum_flag = manager.single("enum-flag", "my-default")
    assert enum_flag.as_string() == "my-default"
    assert enum_flag.get_value() == "my-default"

    enum_flag_bool_default = manager.single("enum-flag", True)
    assert enum_flag_bool_default.is_enabled() is True


def test_single_unrecognized_flag_type_resolves_to_defaults_collection() -> None:
    api = StubApiClient(_mixed_type_payload())
    defaults = DefaultsCollection.from_dict({"enum-flag": "collection-default"})
    manager = FlagManager(api, StubCache(), RuleEngine(), 300).with_defaults(defaults)

    flag = manager.single("enum-flag")
    assert flag.as_string() == "collection-default"


def test_single_unrecognized_flag_type_raises_when_no_default() -> None:
    api = StubApiClient(_mixed_type_payload())
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    with pytest.raises(EvaluationError):
        manager.single("enum-flag")


def test_all_skips_unrecognized_flag_type_but_returns_the_rest() -> None:
    api = StubApiClient(_mixed_type_payload())
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flags = manager.all()
    assert sorted(f.key for f in flags) == ["bool-flag", "json-flag", "num-flag", "str-flag"]


def test_single_unrecognized_flag_type_logs_once() -> None:
    logger = RecordingLogger()
    api = StubApiClient(_mixed_type_payload())
    manager = FlagManager(api, StubCache(), RuleEngine(), 300, logger=logger)

    manager.single("enum-flag", "a")
    manager.single("enum-flag", "b")
    manager.all()

    assert len(logger.warnings) == 1
    assert "enum-flag" in logger.warnings[0]
    assert "enum" in logger.warnings[0]


def test_single_json_flag_evaluates_normally() -> None:
    api = StubApiClient(_mixed_type_payload())
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flag = manager.single("json-flag")
    assert flag.as_json() == {"nested": "value", "count": 3}


def test_default_value_type_inference_dict_and_list() -> None:
    manager = FlagManager(StubApiClient([]), StubCache(), RuleEngine(), 300)

    dict_flag = manager.single("d", {"a": 1})
    assert dict_flag.type == "json"
    assert dict_flag.as_json() == {"a": 1}

    list_flag = manager.single("l", [1, 2, 3])
    assert list_flag.type == "json"
    assert list_flag.as_json() == [1, 2, 3]


class FailingApiClient:
    rules_cache_key = CACHE_KEY

    """Stub API client simulating an invalid/unreachable environment key: every
    rules fetch raises, as the real ApiClient does after exhausting retries."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.reported: list[tuple[str, object, object]] = []

    def get_rules(self) -> dict:
        raise self.error

    def report_usage(self, key: str, context: object = None, default_value: object = None) -> None:
        self.reported.append((key, context, default_value))


def test_single_falls_back_to_inline_default_when_rules_fetch_fails() -> None:
    api = FailingApiClient(FetchRulesError("unreachable environment", status_code=401))
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flag = manager.single("new-ui", True)
    assert flag.as_bool() is True


def test_single_falls_back_to_defaults_collection_when_rules_fetch_fails() -> None:
    api = FailingApiClient(FetchRulesError("unreachable environment", status_code=401))
    defaults = DefaultsCollection.from_dict({"welcome": "hello"})
    manager = FlagManager(api, StubCache(), RuleEngine(), 300).with_defaults(defaults)

    flag = manager.single("welcome")
    assert flag.as_string() == "hello"


def test_single_raises_when_rules_fetch_fails_and_no_default() -> None:
    api = FailingApiClient(FetchRulesError("unreachable environment", status_code=401))
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    with pytest.raises(EvaluationError) as exc_info:
        manager.single("missing")

    # The original fetch error must stay attached as the cause, so a caller
    # inspecting the traceback can tell "rules failed to load" apart from an
    # actually-missing flag key.
    assert isinstance(exc_info.value.__cause__, FetchRulesError)


def test_single_falls_back_to_default_when_rules_response_is_invalid() -> None:
    api = FailingApiClient(InvalidRulesError("API response is not valid JSON"))
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    flag = manager.single("new-ui", False)
    assert flag.as_bool() is False


def test_single_logs_warning_when_rules_fetch_fails() -> None:
    logger = RecordingLogger()
    api = FailingApiClient(FetchRulesError("unreachable environment", status_code=401))
    manager = FlagManager(api, StubCache(), RuleEngine(), 300, logger=logger)

    manager.single("new-ui", True)

    assert len(logger.warnings) == 1
    assert "unreachable environment" in logger.warnings[0][0] % logger.warnings[0][1:]


class RejectingSession:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.get_count = 0

    def get(self, *args: object, **kwargs: object) -> "RejectingSession":
        self.get_count += 1
        return self


@pytest.mark.parametrize("status", [401, 403, 404])
def test_single_serves_default_after_one_rejected_rules_request(status: int) -> None:
    session = RejectingSession(status)
    api = ApiClient("srv_test", session=session, enable_usage_reporting=False)
    manager = FlagManager(api, StubCache(), RuleEngine(), 300)

    assert manager.single("new-ui", True).as_bool() is True
    assert session.get_count == 1
