"""Typed structures used by the SDK."""

from __future__ import annotations

from typing import Literal, Optional, Protocol, TypedDict, Union

FlagType = Literal["boolean", "string", "number", "json"]
FlagValue = Union[bool, str, int, float, dict, list]

# The flag types this SDK release knows how to evaluate. A rules payload may
# contain flags of a type added to the API after this SDK shipped — anything
# outside this set is treated as unknown and degraded to the caller's default
# rather than evaluated, since we have no safe way to interpret its value
# wrapper.
KNOWN_FLAG_TYPES = frozenset({"boolean", "string", "number", "json"})


class Logger(Protocol):
    """Minimal logger protocol compatible with stdlib logging.Logger."""

    def debug(self, msg: object, *args: object, **kwargs: object) -> None: ...

    def info(self, msg: object, *args: object, **kwargs: object) -> None: ...

    def warning(self, msg: object, *args: object, **kwargs: object) -> None: ...

    def error(self, msg: object, *args: object, **kwargs: object) -> None: ...


class ContextValueData(TypedDict):
    value: str


class ContextAttributeData(TypedDict):
    key: str
    values: list[ContextValueData]


class ContextData(TypedDict, total=False):
    type: str
    name: str
    identifier: str
    attributes: list[ContextAttributeData]


class RuleContextTarget(TypedDict, total=False):
    identifier: str
    type: Optional[str]


class RuleCondition(TypedDict, total=False):
    # Legacy field names (kept for backward compatibility with unit tests)
    attribute: str
    operator: str
    value: Union[str, list[str], RuleContextTarget, list[RuleContextTarget]]
    # Current API field names
    selector: str
    selector_subtype: Optional[str]
    comparer: str
    values: Union[str, list[str], RuleContextTarget, list[RuleContextTarget]]


class ValueWrapper(TypedDict, total=False):
    boolean: bool
    string: str
    number: float
    json: Union[dict, list]


class RuleValue(TypedDict, total=False):
    version: str
    value: ValueWrapper


class RuleData(TypedDict, total=False):
    version: str
    description: str
    criteria: RuleCondition
    clauses: list[RuleCondition]
    position: int
    value: RuleValue


class TargetData(TypedDict, total=False):
    version: str
    expired_at: Optional[str]
    published_at: Optional[str]
    scheduled_at: Optional[str]
    value: RuleValue


class RolloutData(TypedDict, total=False):
    target: TargetData
    rules: list[RuleData]
    percentage: int
    salt: str
    status: str


class FlagData(TypedDict, total=False):
    version: str
    type: FlagType
    key: str
    name: str
    target: TargetData
    rules: list[RuleData]
    rollout: RolloutData


class IdentifierHashData(TypedDict, total=False):
    algorithm: str
    salt: str


class _RulesResponseRequired(TypedDict):
    version: str
    flags: list[FlagData]


class RulesResponse(_RulesResponseRequired, total=False):
    # Present when the identifiers of the context and segment rules are digests.
    identifier_hash: IdentifierHashData
