"""Feature flag model and typed accessors."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from threading import Lock
from typing import Any, Callable, ClassVar, Mapping, Optional, Union

from .identifier_hash import IdentifierHash
from .types import FlagData, FlagType, FlagValue, RolloutData, RuleData, TargetData, ValueWrapper

_TYPED_WRAPPERS = ("boolean", "string", "number", "json")


def _has_typed_wrapper(value: Mapping[str, object]) -> bool:
    return any(key in value for key in _TYPED_WRAPPERS)


def _require_value(holder: Any) -> None:
    """Raise unless a target or a rule holds a value that evaluation can read."""
    value = holder["value"]["value"]
    if not isinstance(value, dict) or not value:
        raise ValueError("No readable value")


def _has_value(holder: Any) -> bool:
    """Whether a target holds a value to serve, however the rest of it looks."""
    try:
        value = holder["value"]["value"]
    except (KeyError, TypeError):
        return False
    return isinstance(value, dict) and bool(value)


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, (dict, list)) and not value)


def _holds_nothing(target: Any) -> bool:
    """Whether a raw target has nothing in it: absent, null, ``[]`` or ``{}``, or no value or an
    empty one. A value that is there but isn't an object, such as a string, is not nothing: it
    is one this release can't read."""
    if _is_empty(target):
        return True
    if not isinstance(target, dict):
        return False
    wrapper = target.get("value")
    if _is_empty(wrapper):
        return True
    return isinstance(wrapper, dict) and _is_empty(wrapper.get("value"))


def _require_condition(condition: Any) -> None:
    """Raise unless the rule engine can read a rule's condition."""
    if not isinstance(condition, dict):
        raise TypeError("A rule condition must be an object")
    for field in ("selector", "selector_subtype", "attribute", "comparer", "operator"):
        if not isinstance(condition.get(field), (str, type(None))):
            raise TypeError(f"A rule condition's {field} must be a string")


def _require_rule(rule: Any) -> None:
    _require_value(rule)
    # The rule engine reads the clauses, or the single criteria when there are none.
    clauses = rule.get("clauses")
    if clauses:
        if not isinstance(clauses, list):
            raise TypeError("A rule's clauses must be a list")
        for clause in clauses:
            _require_condition(clause)
    elif rule.get("criteria"):
        _require_condition(rule["criteria"])


def _require_readable(target: Any, rules: Any) -> None:
    """Raise unless a target and its rules can be evaluated."""
    _require_value(target)
    for rule in rules or []:
        _require_rule(rule)


class UnreportedUsage:
    """The usage report a flag from ``all()`` sends when its value is first read."""

    def __init__(self, report: Callable[[], None]) -> None:
        self._report = report
        self._sent = Lock()

    def send_once(self) -> None:
        # Never released, so only the first read gets it, whichever thread that is on.
        if self._sent.acquire(blocking=False):
            self._report()

    def __deepcopy__(self, memo: object) -> "UnreportedUsage":
        # Copies of a flag share its report.
        return self

    def __reduce__(self) -> tuple[Callable[[], None], tuple[()]]:
        # A pickled flag may be read in another process, which can't send this client's reports.
        return _no_usage, ()


def _no_usage() -> None:
    """What a pickled ``UnreportedUsage`` loads as."""


@dataclass(frozen=True)
class Flag:
    """An evaluated flag.

    A flag from ``all()`` reports its usage the first time ``is_enabled()``, ``get_value()`` or
    one of the ``as_`` methods is called on it. Nothing else on it reports.
    """

    version: str
    type: FlagType
    key: str
    name: str
    # ``None`` for a flag whose only published value is in its rollout: it has no value of its
    # own, so a context outside the rollout is not served it.
    target: Optional[TargetData]
    rules: list[RuleData]
    rollout: Optional[RolloutData] = None
    # The marker of the rules file this flag was read from, when its context and segment rules
    # list digests. It travels with the flag, so the marker and the flags are always replaced
    # together. Left out of ``==`` and ``repr()``, and of ``to_dict()``.
    identifier_hash: Optional[IdentifierHash] = dataclass_field(
        default=None, repr=False, compare=False
    )
    # Set on a flag from ``all()``, by ``reporting_when_read()``. It isn't a field, so ``==``,
    # ``repr()``, ``dataclasses.asdict()`` and ``to_dict()`` don't see it.
    _unreported_usage: ClassVar[Optional[UnreportedUsage]] = None

    def reporting_when_read(self, report: Callable[[], None]) -> "Flag":
        """A copy of this flag that calls ``report`` when its value is first read."""
        flag = copy.copy(self)
        object.__setattr__(flag, "_unreported_usage", UnreportedUsage(report))
        return flag

    def _mark_read(self) -> None:
        if self._unreported_usage is not None:
            self._unreported_usage.send_once()

    def _wrapper(self) -> ValueWrapper:
        return self.target["value"]["value"] if self.target is not None else {}

    def has_readable_value(self) -> bool:
        """Whether the flag holds a value of its own type to serve.

        A value in a wrapper this release doesn't know, such as ``{"duration": "PT5S"}`` in a
        string flag, or in one of another type, is not readable, and neither is a json value
        that isn't an object or an array, since ``as_json()`` can't return it.
        """
        value = self._wrapper()
        if not isinstance(value, dict):
            return False
        if self.type == "boolean":
            return isinstance(value.get("boolean"), bool)
        if self.type == "string":
            return isinstance(value.get("string"), str)
        if self.type == "number":
            number = value.get("number")
            return isinstance(number, (int, float)) and not isinstance(number, bool)
        return isinstance(value.get("json"), (dict, list))

    def is_enabled(self) -> bool:
        self._mark_read()
        if self.type != "boolean":
            return False
        return self.as_bool()

    def as_bool(self) -> bool:
        self._mark_read()
        value = self._wrapper()
        if "boolean" in value:
            return bool(value["boolean"])
        # Per the cross-SDK coercion contract, every non-boolean type returns True
        # unconditionally -- the value is wrapped in a non-empty structure, and
        # that wrapper is truthy, regardless of the underlying value (including a
        # number flag set to 0, a string flag set to "", or an empty json {}/[]).
        if "number" in value or "string" in value or "json" in value:
            return True
        return bool(next(iter(value.values()), False))

    def as_string(self) -> str:
        self._mark_read()
        # Only recognizes its own wrapper. A boolean, number, or json flag returns
        # "" instead of a lossy conversion, per the cross-SDK coercion contract.
        value = self._wrapper()
        if "string" in value:
            return str(value["string"])
        if _has_typed_wrapper(value):
            return ""
        # Unwrapped value (no recognized wrapper), mirroring the PHP SDK: scalars
        # are cast to a string, anything else is "".
        first = next(iter(value.values()), "")
        if isinstance(first, bool):
            return "1" if first else ""
        if isinstance(first, (int, float, str)):
            return str(first)
        return ""

    def as_number(self) -> float:
        self._mark_read()
        # Only recognizes its own wrapper. A boolean, string, or json flag returns
        # 0 instead of a lossy conversion, per the cross-SDK coercion contract.
        value = self._wrapper()
        if "number" in value:
            return float(value["number"])
        if _has_typed_wrapper(value):
            return 0.0
        # Unwrapped value (no recognized wrapper), mirroring the PHP SDK: only a
        # number or a numeric string converts. A bool is not numeric.
        first = next(iter(value.values()), None)
        if isinstance(first, bool):
            return 0.0
        if isinstance(first, (int, float, str)):
            try:
                return float(first)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def as_json(self) -> Union[dict, list]:
        self._mark_read()
        # Only recognizes its own wrapper — no lossy cross-type coercion, per the PHP SDK.
        value = self._wrapper()
        json_value = value.get("json")
        if isinstance(json_value, (dict, list)):
            return json_value
        return {}

    def get_value(self) -> FlagValue:
        self._mark_read()
        value = self._wrapper()
        if "boolean" in value:
            return value["boolean"]
        if "string" in value:
            return value["string"]
        if "number" in value:
            return value["number"]
        if "json" in value:
            return value["json"]
        first = next(iter(value.values()), "")
        if isinstance(first, bool):
            return first
        if isinstance(first, (int, float)):
            return first
        return str(first)

    @classmethod
    def from_dict(
        cls, data: FlagData, identifier_hash: Optional[IdentifierHash] = None
    ) -> "Flag":
        """Build a flag from one entry of the rules file.

        Raises ``KeyError``, ``TypeError``, ``ValueError`` or ``OverflowError`` for an entry
        this SDK can't read, such as one with no ``type`` or a ``target`` of ``[]``.
        """
        target = data["target"]
        rollout = data.get("rollout")
        # A rollout with no value of its own is ignored, rules and all, as in the JavaScript, Java
        # and Kotlin SDKs. One whose value this release can't read still counts: it makes the flag
        # missing for the contexts it serves.
        if isinstance(rollout, dict) and _holds_nothing(rollout.get("target")):
            rollout = None
        # A flag with no value of its own is kept when its rollout can serve one, as in
        # the JavaScript SDK. Its rules go with the value they would replace.
        base: Optional[TargetData] = target if _has_value(target) else None
        if base is None and not rollout:
            raise ValueError("No readable value")

        flag = cls(
            version=data["version"],
            type=data["type"],
            key=data["key"],
            name=data["name"],
            target=base,
            rules=data.get("rules", []),
            rollout=rollout,
            identifier_hash=identifier_hash,
        )
        if not isinstance(flag.key, str) or not isinstance(flag.type, str):
            raise TypeError("A flag's key and type must be strings")

        # Everything evaluation reads is checked here, so a bad entry can't raise later.
        if flag.target is not None:
            _require_readable(flag.target, flag.rules)
        if flag.rollout:
            _require_readable(flag.rollout["target"], flag.rollout.get("rules"))
            int(flag.rollout.get("percentage", 0))

        return flag

    def to_dict(self) -> FlagData:
        output: FlagData = {
            "version": self.version,
            "type": self.type,
            "key": self.key,
            "name": self.name,
            "target": self.target if self.target is not None else {},
            "rules": self.rules,
        }
        if self.rollout is not None:
            output["rollout"] = self.rollout
        return output
