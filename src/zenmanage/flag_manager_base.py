"""Shared non-I/O flag-evaluation logic for FlagManager and AsyncFlagManager."""

from __future__ import annotations

import copy
from typing import Callable, Optional, TypeVar

from .context import Context
from .defaults_collection import DefaultsCollection
from .errors import EvaluationError
from .flag import Flag
from .rollout import is_in_bucket
from .rule_engine import RuleEngine
from .rule_store import RuleState
from .types import (
    KNOWN_FLAG_TYPES,
    FlagType,
    FlagValue,
    Logger,
    TargetData,
    ValueWrapper,
)

T = TypeVar("T", bound="BaseFlagManager")


class BaseFlagManager:
    """Holds the flag-lookup, type-parsing, and default-fallback logic shared by
    the sync and async flag managers. Subclasses own I/O (loading rules, reporting
    usage) and must set ``self._api_client`` and ``self._rules`` themselves, since
    their types differ between the sync and async clients.
    """

    def __init__(self, rule_engine: RuleEngine, logger: Optional[Logger] = None) -> None:
        self._rule_engine = rule_engine
        self._logger = logger

        self._context = Context("anonymous")
        self._defaults = DefaultsCollection()
        self._warned_unknown_types: set[str] = set()

    def with_context(self: T, context: Context) -> T:
        """Return a copy of this manager that evaluates flags for ``context``.

        The copy shares the rules with this manager: when either of them loads or refreshes
        the rules, both evaluate with the new ones. Making one costs no request, so an app can
        make a copy for each request it handles.
        """
        clone = copy.copy(self)
        clone._context = context
        return clone

    def with_defaults(self: T, defaults: DefaultsCollection) -> T:
        """Return a copy of this manager that falls back to ``defaults``.

        It shares the rules with this manager, as a copy made by ``with_context()`` does.
        """
        clone = copy.copy(self)
        clone._defaults = defaults
        return clone

    def _resolve_effective_default(
        self, key: str, default_value: Optional[FlagValue]
    ) -> Optional[FlagValue]:
        if default_value is not None:
            return default_value
        return self._defaults.get(key) if self._defaults.has(key) else None

    def _known_type_flags(self, flags: list[Flag]) -> list[Flag]:
        known: list[Flag] = []
        for flag in flags:
            if flag.type not in KNOWN_FLAG_TYPES:
                self._warn_unknown_type_once(flag.key, flag.type)
                continue
            known.append(flag)
        return known

    def _warn_unknown_type_once(self, key: str, flag_type: str) -> None:
        if key in self._warned_unknown_types:
            return
        self._warned_unknown_types.add(key)
        if self._logger is not None:
            self._logger.warning(
                "Flag %r has unrecognized type %r; this SDK release does not know how to "
                "evaluate it and will fall back to the caller's default until it is upgraded.",
                key,
                flag_type,
            )

    def _usage_context(self) -> Optional[Context]:
        if (
            self._context.type == "anonymous"
            and self._context.name is None
            and self._context.identifier is None
            and len(self._context.get_attributes()) == 0
        ):
            return None
        return self._context

    def _serve_flag(self, flag: Flag) -> Optional[Flag]:
        """The flag as this context is served it, or ``None`` when it is missing.

        The value is checked after the rollout and the rules have chosen it. A context that
        is served a value this release can't read gets the flag as missing, so ``single()``
        serves the default and ``all()`` leaves it out. It is not served the rule after it, or
        the flag's own value; every other context is served as before.
        """
        evaluated = self._evaluate_flag(flag)
        if evaluated is None:
            return None
        if evaluated.has_readable_value():
            return evaluated
        if self._logger is not None:
            self._logger.debug(
                "Flag %r has a value this SDK release can't read for this context; "
                "treating it as missing.",
                flag.key,
            )
        return None

    def _served_flags(self, state: RuleState) -> list[Flag]:
        """Every flag as this context is served it, or the defaults when there are no rules."""
        if state.rules is None:
            defaults = ((key, self._defaults.get(key)) for key in self._defaults.keys())
            return [
                self._create_flag_from_default(key, value)
                for key, value in defaults
                if value is not None
            ]
        served = (self._serve_flag(flag) for flag in self._known_type_flags(state.rules.flags))
        return [flag for flag in served if flag is not None]

    def _reporting_when_read(
        self,
        flags: list[Flag],
        report: Callable[[str, Optional[Context], Optional[FlagValue]], None],
    ) -> list[Flag]:
        """Copies of the flags that each ``report`` the first time their value is read.

        The report is the one ``single()`` sends, with the context and defaults of now. They are
        copies because a flag can be the stored one, which every call to ``all()`` returns.
        """
        # The app can change these objects before a flag is read.
        context = copy.deepcopy(self._usage_context())

        def reporting(flag: Flag) -> Flag:
            default = copy.deepcopy(self._resolve_effective_default(flag.key, None))

            def send() -> None:
                try:
                    report(flag.key, context, default)
                except Exception as error:
                    # A read must not fail because of its report.
                    if self._logger is not None:
                        self._logger.debug(
                            "Failed to report usage of flag %r: %s", flag.key, error
                        )

            return flag.reporting_when_read(send)

        return [reporting(flag) for flag in flags]

    def _served_flag(self, state: RuleState, key: str) -> Optional[Flag]:
        """The flag with this key as this context is served it, or ``None`` when it is missing."""
        flag = None if state.rules is None else state.rules.by_key.get(key)
        if flag is None:
            return None
        if flag.type not in KNOWN_FLAG_TYPES:
            self._warn_unknown_type_once(flag.key, flag.type)
            return None
        return self._serve_flag(flag)

    def _not_found(self, state: RuleState, key: str) -> EvaluationError:
        if state.error is None:
            return EvaluationError(f"Flag not found: {key}")
        error = EvaluationError(f"Flag not found: {key} (rules failed to load: {state.error})")
        error.__cause__ = state.error
        return error

    def _evaluate_flag(self, flag: Flag) -> Optional[Flag]:
        """The flag with the target and rules that apply to this context.

        ``None`` for a flag whose only published value is in its rollout, for a context
        outside that rollout: it has no value to serve, so the flag is missing.
        """
        rollout = flag.rollout
        target = flag.target
        rules = flag.rules

        if rollout:
            in_bucket = is_in_bucket(
                rollout.get("salt", ""),
                self._context.identifier,
                int(rollout.get("percentage", 0)),
            )
            if in_bucket:
                target = rollout["target"]
                rules = rollout.get("rules", [])

        if target is None:
            return None

        if not rules:
            if target == flag.target and rollout is None:
                return flag
            return Flag(flag.version, flag.type, flag.key, flag.name, target, rules)

        if flag.identifier_hash is None:
            matched_rule = self._rule_engine.evaluate(rules, self._context)
        else:
            matched_rule = self._rule_engine.evaluate(rules, self._context, flag.identifier_hash)
        if matched_rule is not None:
            new_target: TargetData = {"value": matched_rule["value"]}
            if "version" in target:
                new_target["version"] = target["version"]
            if "expired_at" in target:
                new_target["expired_at"] = target["expired_at"]
            if "published_at" in target:
                new_target["published_at"] = target["published_at"]
            if "scheduled_at" in target:
                new_target["scheduled_at"] = target["scheduled_at"]
            return Flag(flag.version, flag.type, flag.key, flag.name, new_target, rules)

        if target == flag.target and rollout is None:
            return flag
        return Flag(flag.version, flag.type, flag.key, flag.name, target, rules)

    def _create_flag_from_default(self, key: str, default_value: FlagValue) -> Flag:
        if isinstance(default_value, bool):
            flag_type: FlagType = "boolean"
            value_payload: ValueWrapper = {"boolean": default_value}
        elif isinstance(default_value, (int, float)):
            flag_type = "number"
            value_payload = {"number": float(default_value)}
        elif isinstance(default_value, (dict, list)):
            flag_type = "json"
            value_payload = {"json": default_value}
        else:
            flag_type = "string"
            value_payload = {"string": str(default_value)}

        target: TargetData = {"value": {"value": value_payload}}
        return Flag(version="default", type=flag_type, key=key, name=key, target=target, rules=[])
