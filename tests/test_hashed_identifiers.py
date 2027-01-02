"""Rules files that list the identifiers of context and segment rules as digests (ZEN-2248).

Format: the Engineering document "Hashed identifier format for flag JSON". Every case runs on the
sync and the async manager, from a download and from the cache.
"""

from __future__ import annotations

import json
import logging
import zlib
from typing import Any, Optional

import pytest
from rule_loading import CACHE_KEY

from zenmanage import Attribute, Context
from zenmanage.async_flag_manager import AsyncFlagManager
from zenmanage.cache import InMemoryCache
from zenmanage.flag_manager import FlagManager
from zenmanage.identifier_hash import IdentifierHash
from zenmanage.rule_engine import RuleEngine

SALT = "0123456789abcdef0123456789abcdef"
MARKER = {"algorithm": "sha256", "salt": SALT}
ROLLOUT_SALT = "hVGq3sYy0rZkXw2PbN7uJcLtE5aDmF1o"
DEFAULT = "unset"


def digest(identifier: str, salt: str = SALT) -> str:
    return IdentifierHash("sha256", salt).digest(identifier)


def _value(text: str) -> dict:
    return {"value": {"value": {"string": text}}}


def _flag(key: str, rules: list, **overrides: Any) -> dict:
    flag = {
        "version": "fla_1",
        "type": "string",
        "key": key,
        "name": key,
        "target": _value("base"),
        "rules": rules,
    }
    flag.update(overrides)
    return flag


def _rule(selector: str, comparer: str, values: list, subtype: Optional[str] = None) -> dict:
    return {
        "version": "rul_1",
        "position": 1,
        **_value("matched"),
        "criteria": {
            "selector": selector,
            "selector_subtype": subtype,
            "comparer": comparer,
            "values": values,
        },
    }


def _entry(identifier: str, type_: Optional[str] = None, hashed: bool = True) -> dict:
    return {"identifier": digest(identifier) if hashed else identifier, "type": type_}


def _file(flags: list, marker: Any = "default") -> dict:
    marker = dict(MARKER) if marker == "default" else marker
    payload: dict = {"version": "2026-02-24", "flags": flags}
    if marker is not ...:
        payload["identifier_hash"] = marker
    return payload


def _context_flag(comparer: str, *identifiers: str, hashed: bool = True) -> dict:
    return _flag(
        "f", [_rule("context", comparer, [_entry(i, "user", hashed) for i in identifiers])]
    )


def _segment_flag(
    comparer: str, members: list[tuple[str, Optional[str]]], hashed: bool = True
) -> dict:
    return _flag("f", [_rule("segment", comparer, [_entry(i, t, hashed) for i, t in members])])


class StubApiClient:
    rules_cache_key = CACHE_KEY

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.fetches = 0

    def get_rules(self) -> dict:
        self.fetches += 1
        return self.payload

    def report_usage(self, *args: object) -> None:
        pass


class StubAsyncApiClient(StubApiClient):
    async def get_rules(self) -> dict:  # type: ignore[override]
        return StubApiClient.get_rules(self)

    async def report_usage(self, *args: object) -> None:  # type: ignore[override]
        pass


class Served:
    """A manager of either kind, called the same way."""

    def __init__(
        self, payload: dict, source: str, kind: str, logger: Optional[logging.Logger] = None
    ) -> None:
        self.cache = InMemoryCache()
        if source == "cache":
            self.cache.set(CACHE_KEY, json.dumps(payload), 300)
        self.kind = kind
        if kind == "sync":
            self.api: StubApiClient = StubApiClient(payload)
            self.manager: Any = FlagManager(self.api, self.cache, RuleEngine(), 300, logger)
        else:
            self.api = StubAsyncApiClient(payload)
            self.manager = AsyncFlagManager(self.api, self.cache, RuleEngine(), 300, logger)

    async def _call(self, result: Any) -> Any:
        return await result if self.kind == "async" else result

    async def value(self, context: Optional[Context], key: str = "f") -> str:
        manager = self.manager if context is None else self.manager.with_context(context)
        flag = await self._call(manager.single(key, DEFAULT))
        return flag.as_string()

    async def keys(self, context: Context) -> list[str]:
        flags = await self._call(self.manager.with_context(context).all())
        return [flag.key for flag in flags]

    async def refresh(self) -> None:
        await self._call(self.manager.refresh_rules())


@pytest.fixture(params=["sync", "async"])
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture(params=["download", "cache"])
def source(request: pytest.FixtureRequest) -> str:
    return request.param


def user(identifier: Optional[str], type_: str = "user") -> Context:
    return Context(type=type_, identifier=identifier)


pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Context rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("comparer", "identifiers", "who", "expected"),
    [
        ("equal", ["user-123"], "user-123", "matched"),
        ("equal", ["user-123"], "user-456", "base"),
        ("notequal", ["user-123"], "user-123", "base"),
        ("notequal", ["user-123"], "user-456", "matched"),
        ("in", ["alice@example.com", "user-123"], "user-123", "matched"),
        ("in", ["alice@example.com", "user-123"], "bob@example.com", "base"),
        ("notin", ["alice@example.com", "user-123"], "user-123", "base"),
        ("notin", ["alice@example.com", "user-123"], "bob@example.com", "matched"),
    ],
)
async def test_a_context_rule_compares_digests(
    kind: str, source: str, comparer: str, identifiers: list, who: str, expected: str
) -> None:
    served = Served(_file([_context_flag(comparer, *identifiers)]), source, kind)

    assert await served.value(user(who)) == expected


async def test_a_context_rule_of_another_type_is_not_matched(kind: str, source: str) -> None:
    served = Served(_file([_context_flag("equal", "user-123")]), source, kind)

    assert await served.value(user("user-123", "team")) == "base"


async def test_a_negated_rule_matches_a_type_the_list_does_not_name(kind: str, source: str) -> None:
    served = Served(_file([_context_flag("notin", "user-123")]), source, kind)

    assert await served.value(user("user-123", "team")) == "matched"


@pytest.mark.parametrize(
    ("identifier", "other"),
    [
        ("alice@example.com", "Alice@example.com"),
        ("user-123", " user-123"),
        ("user-123", "user-123 "),
        ("j\u00fcrgen-\U0001f600", "ju\u0308rgen-\U0001f600"),
    ],
)
async def test_an_identifier_is_hashed_as_given(
    kind: str, source: str, identifier: str, other: str
) -> None:
    served = Served(_file([_context_flag("equal", identifier)]), source, kind)

    assert await served.value(user(identifier)) == "matched"
    assert await served.value(user(other)) == "base"


async def test_a_context_rule_without_the_marker_is_unchanged(kind: str, source: str) -> None:
    flag = _context_flag("in", "user-123", "alice@example.com", hashed=False)
    served = Served(_file([flag], marker=...), source, kind)

    assert await served.value(user("user-123")) == "matched"
    assert await served.value(user("bob@example.com")) == "base"
    # A raw identifier doesn't match a list of digests, and the other way round.
    assert (
        await Served(_file([_context_flag("equal", "user-123")], marker=...), source, kind).value(
            user("user-123")
        )
        == "base"
    )


async def test_a_null_marker_is_no_marker(kind: str, source: str) -> None:
    flag = _context_flag("equal", "user-123", hashed=False)
    served = Served(_file([flag], marker=None), source, kind)

    assert await served.value(user("user-123")) == "matched"


async def test_a_marker_with_unknown_fields_still_matches(kind: str, source: str) -> None:
    payload = _file([_context_flag("equal", "user-123")], marker={**MARKER, "rounds": 3})
    payload["something_new"] = {"a": 1}
    served = Served(payload, source, kind)

    assert await served.value(user("user-123")) == "matched"


# ---------------------------------------------------------------------------
# Segment rules
# ---------------------------------------------------------------------------

MEMBERS: list[tuple[str, Optional[str]]] = [
    ("alice@example.com", "user"),
    ("user-123", None),  # a lookup value has no type
    ("bob@example.com", "user"),
]


@pytest.mark.parametrize(
    ("comparer", "who", "expected"),
    [
        ("in", "alice@example.com", "matched"),
        ("in", "user-123", "matched"),
        ("in", "bob@example.com", "matched"),
        ("in", "carol@example.com", "base"),
        ("equal", "bob@example.com", "matched"),
        ("notin", "alice@example.com", "base"),
        ("notin", "carol@example.com", "matched"),
        ("notequal", "user-123", "base"),
        ("notequal", "carol@example.com", "matched"),
    ],
)
async def test_a_segment_rule_compares_digests_of_every_member(
    kind: str, source: str, comparer: str, who: str, expected: str
) -> None:
    served = Served(_file([_segment_flag(comparer, MEMBERS)]), source, kind)

    assert await served.value(user(who)) == expected


async def test_a_segment_member_keeps_its_type(kind: str, source: str) -> None:
    served = Served(_file([_segment_flag("in", [("alice@example.com", "user")])]), source, kind)

    assert await served.value(user("alice@example.com", "team")) == "base"


async def test_a_segment_rule_without_the_marker_is_unchanged(kind: str, source: str) -> None:
    flag = _segment_flag("in", MEMBERS, hashed=False)
    served = Served(_file([flag], marker=...), source, kind)

    assert await served.value(user("user-123")) == "matched"
    assert await served.value(user("carol@example.com")) == "base"


async def test_an_empty_segment_is_still_an_empty_segment(kind: str, source: str) -> None:
    served = Served(_file([_flag("f", [_rule("segment", "notin", [])])]), source, kind)

    # The member list is readable and empty, so nobody is in it, as without the marker.
    assert await served.value(user("user-123")) == "matched"


# ---------------------------------------------------------------------------
# Contexts with no identifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("comparer", ["equal", "notequal", "in", "notin"])
@pytest.mark.parametrize("selector", ["context", "segment"])
@pytest.mark.parametrize("identifier", [None, ""], ids=["none", "empty"])
async def test_no_identifier_matches_no_hashed_rule(
    kind: str, source: str, comparer: str, selector: str, identifier: Optional[str]
) -> None:
    rule = _rule(selector, comparer, [_entry("user-123", "user")])
    served = Served(_file([_flag("f", [rule])]), source, kind)

    assert await served.value(user(identifier)) == "base"


@pytest.mark.parametrize("comparer", ["equal", "notequal", "in", "notin"])
async def test_no_context_at_all_matches_no_hashed_rule(
    kind: str, source: str, comparer: str
) -> None:
    served = Served(_file([_context_flag(comparer, "user-123")]), source, kind)

    assert await served.value(None) == "base"


async def test_an_identifier_that_is_not_text_is_not_hashed(kind: str, source: str) -> None:
    served = Served(_file([_context_flag("notequal", "123")]), source, kind)

    # It can't equal a digest, so a negated rule matches it, as it matched it against a raw value.
    assert await served.value(user(123)) == "matched"  # type: ignore[arg-type]
    assert (
        await Served(_file([_context_flag("equal", "123")]), source, kind).value(
            user(123)  # type: ignore[arg-type]
        )
        == "base"
    )


# ---------------------------------------------------------------------------
# A marker the SDK can't use
# ---------------------------------------------------------------------------

UNUSABLE = {
    "unknown algorithm": {"algorithm": "sha512", "salt": SALT},
    "algorithm in capitals": {"algorithm": "SHA256", "salt": SALT},
    "no algorithm": {"salt": SALT},
    "no salt": {"algorithm": "sha256"},
    "numeric salt": {"algorithm": "sha256", "salt": 1234},
    "null salt": {"algorithm": "sha256", "salt": None},
    "empty salt": {"algorithm": "sha256", "salt": ""},
    "empty marker": {},
    "marker that is a string": "sha256",
    "marker that is a list": [],
    "marker that is false": False,
}


@pytest.mark.parametrize("marker", UNUSABLE.values(), ids=UNUSABLE.keys())
@pytest.mark.parametrize("comparer", ["equal", "notequal", "in", "notin"])
async def test_a_marker_the_sdk_cant_use_stops_context_and_segment_rules(
    kind: str, source: str, marker: Any, comparer: str
) -> None:
    flags = [
        _flag("ctx", [_rule("context", comparer, [_entry("user-123", "user")])]),
        _flag("seg", [_rule("segment", comparer, [_entry("user-123", "user")])]),
    ]
    served = Served(_file(flags, marker=marker), source, kind)

    # Not even a negated rule matches: guessing at a raw comparison would serve the wrong value.
    for who in ("user-123", "user-456"):
        assert await served.value(user(who), "ctx") == "base"
        assert await served.value(user(who), "seg") == "base"


@pytest.mark.parametrize("marker", UNUSABLE.values(), ids=UNUSABLE.keys())
async def test_a_marker_the_sdk_cant_use_leaves_the_rest_working(
    kind: str, source: str, marker: Any
) -> None:
    attribute = {
        **_value("attribute"),
        "criteria": {
            "selector": "attribute",
            "selector_subtype": "country",
            "comparer": "equal",
            "values": ["US"],
        },
    }
    flags = [
        _flag("attr", [attribute]),
        _flag("plain", []),
        _flag(
            "gradual",
            [],
            rollout={"target": _value("rollout"), "rules": [], "percentage": 100, "salt": "s"},
        ),
    ]
    served = Served(_file(flags, marker=marker), source, kind)
    context = Context(type="user", identifier="user-123")
    context.add_attribute(Attribute.from_strings("country", ["US"]))

    assert await served.value(context, "attr") == "attribute"
    assert await served.value(context, "plain") == "base"
    assert await served.value(context, "gradual") == "rollout"
    assert await served.keys(context) == ["attr", "plain", "gradual"]


@pytest.mark.parametrize(
    "marker", [UNUSABLE["unknown algorithm"], UNUSABLE["empty salt"]], ids=["algorithm", "salt"]
)
async def test_an_unusable_marker_is_warned_about_once(
    kind: str, marker: Any, caplog: pytest.LogCaptureFixture
) -> None:
    served = Served(
        _file([_context_flag("equal", "user-123")], marker=marker),
        "download",
        kind,
        logging.getLogger("t"),
    )

    with caplog.at_level(logging.WARNING):
        await served.value(user("user-123"))
        await served.refresh()
        await served.refresh()
        await served.value(user("user-123"))

    warnings = [record for record in caplog.records if "digests" in record.getMessage()]
    assert len(warnings) == 1


async def test_a_usable_marker_is_not_warned_about(
    kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    served = Served(
        _file([_context_flag("equal", "user-123")]), "download", kind, logging.getLogger("t")
    )

    with caplog.at_level(logging.WARNING):
        await served.value(user("user-123"))

    assert caplog.records == []


@pytest.mark.parametrize(
    "comparer", ["contains", "notcontains", "startswith", "endswith", "gt", "lt"]
)
async def test_a_comparer_that_needs_the_identifier_matches_nothing_against_digests(
    kind: str, source: str, comparer: str
) -> None:
    flag = _flag("f", [_rule("context", comparer, [_entry("user-123", "user")])])
    served = Served(_file([flag]), source, kind)

    assert await served.value(user("user-123")) == "base"


# ---------------------------------------------------------------------------
# Rollouts, and the marker travelling with the flags
# ---------------------------------------------------------------------------


def _bucket(identifier: str) -> int:
    return zlib.crc32(f"{ROLLOUT_SALT}:{identifier}".encode()) % 100


def _identifier_with(wanted: Any) -> str:
    number = 1
    while True:
        identifier = f"rollout-user-{number}"
        if wanted(_bucket(identifier) < 50, _bucket(digest(identifier)) < 50):
            return identifier
        number += 1


async def test_a_rollout_buckets_on_the_raw_identifier(kind: str, source: str) -> None:
    flag = _flag(
        "f",
        [_rule("context", "in", [_entry("user-123", "user")])],
        rollout={"target": _value("rollout"), "rules": [], "percentage": 50, "salt": ROLLOUT_SALT},
    )
    served = Served(_file([flag]), source, kind)
    raw_only = _identifier_with(lambda by_identifier, by_digest: by_identifier and not by_digest)
    digest_only = _identifier_with(lambda by_identifier, by_digest: by_digest and not by_identifier)

    assert await served.value(user(raw_only)) == "rollout"
    assert await served.value(user(digest_only)) == "base"


async def test_rollout_rules_match_digests_too(kind: str, source: str) -> None:
    flag = _flag(
        "f",
        [],
        rollout={
            "target": _value("rollout"),
            "rules": [_rule("context", "equal", [_entry("user-123", "user")])],
            "percentage": 100,
            "salt": ROLLOUT_SALT,
        },
    )
    served = Served(_file([flag]), source, kind)

    assert await served.value(user("user-123")) == "matched"
    assert await served.value(user("user-456")) == "rollout"


async def test_a_scoped_manager_keeps_the_marker(kind: str, source: str) -> None:
    served = Served(_file([_context_flag("equal", "user-123")]), source, kind)

    assert await served.value(user("user-123")) == "matched"
    assert await served.keys(user("user-123")) == ["f"]
    assert await served.value(user("user-456")) == "base"


async def test_a_reload_replaces_the_marker_and_the_flags_together(kind: str) -> None:
    served = Served(_file([_context_flag("equal", "user-123")]), "download", kind)
    assert await served.value(user("user-123")) == "matched"

    # The next file has no marker and raw identifiers: the old salt must not linger.
    served.api.payload = _file([_context_flag("equal", "user-456", hashed=False)], marker=...)
    await served.refresh()

    assert await served.value(user("user-456")) == "matched"
    assert await served.value(user("user-123")) == "base"
    assert "identifier_hash" not in json.loads(served.cache.get(CACHE_KEY) or "")


async def test_a_reload_with_a_new_salt_uses_the_new_salt(kind: str) -> None:
    new_salt = "ffffffffffffffffffffffffffffffff"
    served = Served(_file([_context_flag("equal", "user-123")]), "download", kind)
    assert await served.value(user("user-123")) == "matched"

    flag = _flag(
        "f",
        [_rule("context", "equal", [{"identifier": digest("user-123", new_salt), "type": "user"}])],
    )
    served.api.payload = _file([flag], marker={"algorithm": "sha256", "salt": new_salt})
    await served.refresh()

    assert await served.value(user("user-123")) == "matched"


# ---------------------------------------------------------------------------
# The cache
# ---------------------------------------------------------------------------


async def test_a_downloaded_file_is_cached_with_its_marker_under_the_new_key(kind: str) -> None:
    served = Served(_file([_context_flag("equal", "user-123")]), "download", kind)

    assert await served.value(user("user-123")) == "matched"

    saved = json.loads(served.cache.get(CACHE_KEY) or "")
    assert saved["identifier_hash"] == MARKER
    assert saved["flags"] == served.api.payload["flags"]
    assert served.cache.get("zenmanage_rules") is None


async def test_a_second_manager_reads_the_marker_back_from_the_cache(kind: str) -> None:
    first = Served(_file([_context_flag("equal", "user-123")]), "download", kind)
    assert await first.value(user("user-123")) == "matched"

    second = Served(_file([]), "download", kind)
    second.cache = first.cache
    second.manager._rules._cache = first.cache

    assert await second.value(user("user-123")) == "matched"
    assert await second.value(user("user-456")) == "base"
    assert second.api.fetches == 0


async def test_rules_under_the_old_key_are_not_read(kind: str) -> None:
    served = Served(
        _file([_context_flag("equal", "user-123", hashed=False)], marker=...), "download", kind
    )
    old = InMemoryCache()
    old.set(
        "zenmanage_rules",
        json.dumps(_file([_context_flag("equal", "nobody", hashed=False)], marker=...)),
        300,
    )
    served.manager._rules._cache = served.cache = old

    # The old cache held an unhashed file. It is not read: the rules are fetched once, and saved
    # under the new key.
    assert await served.value(user("user-123")) == "matched"
    assert served.api.fetches == 1
    assert old.get(CACHE_KEY) is not None


async def test_a_cached_file_the_sdk_cant_use_is_still_a_cached_file(kind: str) -> None:
    served = Served(
        _file([_context_flag("equal", "user-123")], marker={"algorithm": "sha512", "salt": SALT}),
        "cache",
        kind,
    )

    assert await served.value(user("user-123")) == "base"
    assert served.api.fetches == 0
