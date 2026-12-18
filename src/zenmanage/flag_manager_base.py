"""Shared non-I/O flag-evaluation logic for FlagManager and AsyncFlagManager."""

from __future__ import annotations

import copy
import json
from typing import Optional, TypeVar

from .cache import Cache
from .context import Context
from .defaults_collection import DefaultsCollection
from .flag import Flag
from .identifier_hash import IdentifierHash
from .rollout import is_in_bucket
from .rule_engine import RuleEngine
from .types import (
    KNOWN_FLAG_TYPES,
    FlagData,
    FlagType,
    FlagValue,
    Logger,
    RulesResponse,
    TargetData,
    ValueWrapper,
)

# 2.2.0, the release that matches hashed identifiers, moved the key. Rules saved under it can hold
# digests in place of identifiers, which an older release would compare to raw identifiers, so an
# older release must never read them. It reads only the old key.
CACHE_KEY = "zenmanage_rules_v2"

T = TypeVar("T", bound="BaseFlagManager")


class BaseFlagManager:
    """Holds the flag-lookup, type-parsing, and default-fallback logic shared by
    the sync and async flag managers. Subclasses own I/O (loading rules, reporting
    usage) and must set ``self._api_client`` themselves, since its type differs
    between the sync and async clients.
    """

    def __init__(
        self,
        cache: Cache,
        rule_engine: RuleEngine,
        cache_ttl: int,
        logger: Optional[Logger] = None,
    ) -> None:
        self._cache = cache
        self._rule_engine = rule_engine
        self._cache_ttl = cache_ttl
        self._logger = logger

        self._flags: Optional[list[Flag]] = None
        self._context = Context("anonymous")
        self._defaults = DefaultsCollection()
        self._warned_unknown_types: set[str] = set()
        self._warned_unreadable_flags: set[str] = set()
        # A set, so the clones of ``with_context()`` share it and warn once between them.
        self._warned_identifier_hash: set[str] = set()

    def with_context(self: T, context: Context) -> T:
        """Return a clone of this manager scoped to ``context``.

        The clone snapshots the parent's currently-loaded flags at the moment
        it's created. Calling ``refresh_rules()`` on either the clone or the
        parent afterwards only updates that instance — the two do not share
        state, so the other keeps evaluating against the flags it already
        had. This is intentional: it keeps a scoped manager's results stable
        for its lifetime instead of shifting underfoot from an unrelated
        refresh elsewhere.
        """
        clone = copy.copy(self)
        clone._context = context
        return clone

    def with_defaults(self: T, defaults: DefaultsCollection) -> T:
        """Return a clone of this manager scoped to ``defaults``.

        See ``with_context()`` for the clone/refresh isolation semantics —
        they apply identically here.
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

    def _read_identifier_hash(self, marker: object) -> Optional[IdentifierHash]:
        """The marker of a rules file, from the value of its ``identifier_hash`` field."""
        identifier_hash = IdentifierHash.from_marker(marker)
        if (
            identifier_hash is not None
            and not identifier_hash.is_usable
            and not self._warned_identifier_hash
        ):
            self._warned_identifier_hash.add("unusable")
            if self._logger is not None:
                self._logger.warning(
                    "The rules file lists identifiers as digests with an algorithm this SDK "
                    "release can't use (%r) or a salt it can't read. Context and segment rules "
                    "match nothing until it is upgraded; attribute rules, rollouts and flag "
                    "values still work.",
                    identifier_hash.algorithm,
                )
        return identifier_hash

    def _parse_flags(
        self, entries: list[FlagData], identifier_hash: Optional[IdentifierHash] = None
    ) -> list[Flag]:
        """Read the flags of a rules file, leaving out any this SDK can't read.

        A flag left out is treated as missing, so one bad entry doesn't take the others
        down with it. Each flag keeps the file's marker, so the two are never apart.
        """
        flags: list[Flag] = []
        for entry in entries:
            try:
                flags.append(Flag.from_dict(entry, identifier_hash))
            except (KeyError, TypeError, ValueError, OverflowError):
                self._warn_unreadable_flag_once(entry)
        return flags

    def _warn_unreadable_flag_once(self, entry: object) -> None:
        key = str(entry.get("key", "unknown")) if isinstance(entry, dict) else "unknown"
        if key in self._warned_unreadable_flags:
            return
        self._warned_unreadable_flags.add(key)
        if self._logger is not None:
            self._logger.warning(
                "Flag %r can't be read from the rules file; it is treated as missing, so the "
                "caller's default is served.",
                key,
            )

    def _load_cached_flags(self) -> Optional[list[Flag]]:
        cached = self._cache.get(CACHE_KEY)
        if cached is None:
            return None
        try:
            data = json.loads(cached)
            if isinstance(data, dict) and isinstance(data.get("flags"), list):
                return self._parse_flags(
                    data["flags"], self._read_identifier_hash(data.get("identifier_hash"))
                )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
        return None

    def _set_flags_from_response(self, response: RulesResponse) -> None:
        self._flags = self._parse_flags(
            response["flags"], self._read_identifier_hash(response.get("identifier_hash"))
        )
        self._cache.set(CACHE_KEY, json.dumps(response), self._cache_ttl)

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

    def _served_flags(self, flags: list[Flag]) -> list[Flag]:
        served = (self._serve_flag(flag) for flag in self._known_type_flags(flags))
        return [flag for flag in served if flag is not None]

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
