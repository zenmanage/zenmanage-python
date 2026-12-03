import pytest

from zenmanage import Attribute, Context
from zenmanage.rule_engine import RuleEngine


def _rule(attribute: str, operator: str, value: object, result: bool = True) -> dict:
    return {
        "clauses": [{"attribute": attribute, "operator": operator, "value": value}],
        "value": {"value": {"boolean": result}},
    }


def test_returns_first_matching_rule() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("country", ["US"]))

    rules = [_rule("country", "equal", "US"), _rule("country", "equal", "CA")]
    assert engine.evaluate(rules, context) == rules[0]


def test_numeric_operators() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("age", ["21"]))

    assert engine.evaluate([_rule("age", "gt", "18")], context) is not None
    assert engine.evaluate([_rule("age", "gte", "21")], context) is not None
    assert engine.evaluate([_rule("age", "lt", "25")], context) is not None
    assert engine.evaluate([_rule("age", "lte", "21")], context) is not None


def test_context_target_rule_matching() -> None:
    engine = RuleEngine()
    context = Context.single("organization", "org-1")

    rule = _rule(
        "context",
        "equal",
        [
            {"identifier": "org-1", "type": "organization"},
            {"identifier": "user-2", "type": "user"},
        ],
    )

    assert engine.evaluate([rule], context) is not None


def test_non_matching_rule_returns_none() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("plan", ["free"]))

    assert engine.evaluate([_rule("plan", "equal", "pro")], context) is None


def test_rule_without_conditions_matches() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    rule = {"value": {"value": {"boolean": True}}}
    assert engine.evaluate([rule], context) == rule


def test_criteria_mode_works() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("email", ["a@acme.com"]))
    rule = {
        "criteria": {"attribute": "email", "operator": "contains", "value": "@acme.com"},
        "value": {"value": {"boolean": True}},
    }
    assert engine.evaluate([rule], context) == rule


def test_all_string_operators() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("email", ["test@acme.com"]))
    context.add_attribute(Attribute.from_strings("country", ["US"]))

    assert engine.evaluate([_rule("email", "contains", "@acme")], context) is not None
    assert engine.evaluate([_rule("email", "contains", "@other")], context) is None
    assert engine.evaluate([_rule("email", "notcontains", "@other")], context) is not None
    assert engine.evaluate([_rule("email", "notcontains", "@acme")], context) is None
    assert engine.evaluate([_rule("country", "in", ["US", "CA"])], context) is not None
    assert engine.evaluate([_rule("country", "notin", ["FR", "DE"])], context) is not None
    assert engine.evaluate([_rule("email", "startswith", "test")], context) is not None
    assert engine.evaluate([_rule("email", "notstartswith", "admin")], context) is not None
    assert engine.evaluate([_rule("email", "notstartswith", "test")], context) is None
    assert engine.evaluate([_rule("email", "endswith", ".com")], context) is not None
    assert engine.evaluate([_rule("email", "notendswith", ".org")], context) is not None
    assert engine.evaluate([_rule("email", "notendswith", ".com")], context) is None


def test_invalid_operator_or_clause_value_returns_none() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("age", ["x"]))

    assert engine.evaluate([_rule("age", "unknown", "1")], context) is None
    assert engine.evaluate([_rule("age", "gt", "not-num")], context) is None


def test_clause_missing_attribute_or_operator_returns_false() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    rule = {"clauses": [{"attribute": "x"}], "value": {"value": {"boolean": True}}}
    assert engine.evaluate([rule], context) is None


def test_context_rule_fails_without_identifier() -> None:
    engine = RuleEngine()
    context = Context("user")
    rule = _rule("context", "equal", {"identifier": "u-1", "type": "user"})
    assert engine.evaluate([rule], context) is None


def test_context_target_parsing_with_malformed_values() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    malformed = _rule("context", "equal", [{"bad": "value"}, 1, None])
    assert engine.evaluate([malformed], context) is None


def test_attribute_value_rejects_non_string_list() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("country", ["US"]))
    rule = _rule("country", "in", [{"identifier": "x"}])
    assert engine.evaluate([rule], context) is None


def test_isnull_with_absent_attribute() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    assert engine.evaluate([_rule("tag", "isnull", None)], context) is not None


def test_isnull_with_empty_value() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("tag", [""]))
    assert engine.evaluate([_rule("tag", "isnull", None)], context) is not None


def test_isnull_with_nonempty_value_does_not_match() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("tag", ["active"]))
    assert engine.evaluate([_rule("tag", "isnull", None)], context) is None


def test_notnull_with_value_matches() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("tag", ["active"]))
    assert engine.evaluate([_rule("tag", "notnull", None)], context) is not None


def test_notnull_with_absent_attribute_does_not_match() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    assert engine.evaluate([_rule("tag", "notnull", None)], context) is None


def test_notequal_with_absent_attribute_matches() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    assert engine.evaluate([_rule("missing", "notequal", "x")], context) is not None


def test_negative_operators_with_absent_attribute_match() -> None:
    engine = RuleEngine()
    context = Context.single("user", "u-1")
    for op in ("notequal", "notin", "notcontains", "notstartswith", "notendswith"):
        result = engine.evaluate([_rule("missing", op, "x")], context)
        assert result is not None, f"{op} should match absent attr"


def _segment_rule(comparer: str, members: list) -> dict:
    """A segment rule in the flag JSON shape, which lists every member as a value."""
    return {
        "criteria": {"selector": "segment", "comparer": comparer, "values": members},
        "value": {"value": {"boolean": True}},
    }


_MEMBERS = [
    {"identifier": "a", "type": "user"},
    {"identifier": "b", "type": "user"},
    {"identifier": "c", "type": None},
]


@pytest.mark.parametrize("comparer", ["equal", "in"])
@pytest.mark.parametrize(
    ("identifier", "expected"), [("a", True), ("b", True), ("c", True), ("z", False)]
)
def test_segment_matches_every_member(comparer: str, identifier: str, expected: bool) -> None:
    rule = _segment_rule(comparer, _MEMBERS)
    matched = RuleEngine().evaluate([rule], Context.single("user", identifier))
    assert (matched is not None) is expected


@pytest.mark.parametrize("comparer", ["notequal", "notin"])
@pytest.mark.parametrize(
    ("identifier", "expected"), [("a", False), ("b", False), ("c", False), ("z", True)]
)
def test_negated_segment_matches_only_non_members(
    comparer: str, identifier: str, expected: bool
) -> None:
    rule = _segment_rule(comparer, _MEMBERS)
    matched = RuleEngine().evaluate([rule], Context.single("user", identifier))
    assert (matched is not None) is expected


@pytest.mark.parametrize(
    ("comparer", "expected"),
    [("equal", False), ("in", False), ("notequal", True), ("notin", True)],
)
@pytest.mark.parametrize(
    ("members", "context_type"),
    [([], "user"), ([{"identifier": "a", "type": "user"}], "organization")],
    ids=["empty-segment", "member-of-another-type"],
)
def test_segment_without_an_applicable_member_contains_nobody(
    comparer: str, expected: bool, members: list, context_type: str
) -> None:
    rule = _segment_rule(comparer, members)
    matched = RuleEngine().evaluate([rule], Context.single(context_type, "a"))
    assert (matched is not None) is expected


@pytest.mark.parametrize("comparer", ["equal", "in", "notequal", "notin"])
def test_segment_never_matches_a_context_without_an_identifier(comparer: str) -> None:
    rule = _segment_rule(comparer, _MEMBERS)
    assert RuleEngine().evaluate([rule], Context("user")) is None


@pytest.mark.parametrize("comparer", ["equal", "in", "notequal", "notin"])
@pytest.mark.parametrize(
    "condition",
    [
        {},
        {"values": None},
        {"values": 7},
        {"values": [7]},
        {"values": [{"id": "a"}]},
        {"values": [{"identifier": "z", "type": "user"}, None]},
    ],
    ids=["missing", "null", "number", "number-entry", "no-identifier", "partly-unreadable"],
)
def test_segment_without_a_readable_member_list_never_matches(
    comparer: str, condition: dict
) -> None:
    rule = {
        "criteria": {"selector": "segment", "comparer": comparer, **condition},
        "value": {"value": {"boolean": True}},
    }
    assert RuleEngine().evaluate([rule], Context.single("user", "a")) is None


@pytest.mark.parametrize("comparer", ["equal", "notequal", "in", "notin"])
def test_context_rule_with_an_empty_value_list_never_matches(comparer: str) -> None:
    rule = _segment_rule(comparer, [])
    rule["criteria"]["selector"] = "context"
    assert RuleEngine().evaluate([rule], Context.single("user", "a")) is None


@pytest.mark.parametrize(
    ("comparer", "expected"),
    [("equal", False), ("in", True), ("notequal", True), ("notin", False)],
)
def test_context_rule_still_compares_only_the_first_value_for_equal(
    comparer: str, expected: bool
) -> None:
    rule = _segment_rule(
        comparer,
        [{"identifier": "z", "type": "user"}, {"identifier": "a", "type": "user"}],
    )
    rule["criteria"]["selector"] = "context"
    matched = RuleEngine().evaluate([rule], Context.single("user", "a"))
    assert (matched is not None) is expected


_NEGATED = ["notequal", "notin", "notcontains", "notstartswith", "notendswith"]
_ALICE = {"identifier": "alice", "type": "user"}
_BOB = {"identifier": "bob", "type": "user"}


def _matches(selector: str, comparer: str, values: object, context: Context) -> bool:
    """Evaluate one condition in the flag JSON shape."""
    criteria = {"selector": selector, "comparer": comparer, "values": values}
    if selector == "attribute":
        criteria["selector_subtype"] = "groups"
    rule = {"criteria": criteria, "value": {"value": {"boolean": True}}}
    return RuleEngine().evaluate([rule], context) is not None


@pytest.mark.parametrize(
    ("comparer", "values", "expected"),
    [
        ("in", ["staff"], True),
        ("notin", ["staff"], False),
        ("notin", ["ops"], True),
        ("notin", ["ops", "beta"], False),
        ("equal", ["staff"], True),
        ("equal", ["beta"], True),
        ("equal", ["ops"], False),
        ("notequal", ["staff"], False),
        ("notequal", ["beta"], False),
        ("notequal", ["ops"], True),
        ("contains", ["bet"], True),
        ("notcontains", ["bet"], False),
        ("notcontains", ["ops"], True),
        ("startswith", ["be"], True),
        ("notstartswith", ["be"], False),
        ("notstartswith", ["op"], True),
        ("endswith", ["ta"], True),
        ("notendswith", ["ta"], False),
        ("notendswith", ["ps"], True),
    ],
)
def test_attribute_rules_consider_every_context_value(
    comparer: str, values: list, expected: bool
) -> None:
    context = Context.single("user", "u-1")
    context.add_attribute(Attribute.from_strings("groups", ["staff", "beta"]))
    assert _matches("attribute", comparer, values, context) is expected


@pytest.mark.parametrize(
    ("comparer", "expected"),
    [(comparer, True) for comparer in [*_NEGATED, "isnull"]]
    + [
        (comparer, False)
        for comparer in [
            "equal", "in", "contains", "startswith", "endswith", "gt", "gte", "lt", "lte", "notnull"
        ]
    ],
)
@pytest.mark.parametrize("present", [False, True], ids=["missing", "empty-value-list"])
def test_attribute_rules_without_attribute_values(
    present: bool, comparer: str, expected: bool
) -> None:
    context = Context.single("user", "u-1")
    if present:
        context.add_attribute(Attribute.from_strings("groups", []))
    assert _matches("attribute", comparer, ["1"], context) is expected


@pytest.mark.parametrize(
    ("targets", "context_type", "identifier", "listed", "negated"),
    [
        ([_ALICE], "user", "alice", True, False),
        ([_ALICE], "user", "bob", False, True),
        ([_ALICE], "organization", "acme", False, True),
        ([_ALICE], "organization", "alice", False, True),
        ([_ALICE], "user", None, False, False),
        ([_ALICE], "user", "", False, False),
        ([_ALICE], "organization", "", False, False),
        ([], "user", "alice", False, False),
        ([], "user", "", False, False),
        (None, "user", "alice", False, False),
        ([{"id": "alice"}, 7, None], "user", "alice", False, False),
        ([{"identifier": "alice", "type": None}], "organization", "alice", True, False),
        ([_ALICE, _BOB], "user", "carol", False, True),
    ],
    ids=[
        "listed",
        "not-listed",
        "no-applicable-target",
        "listed-identifier-of-another-type",
        "no-identifier",
        "empty-identifier",
        "empty-identifier-and-no-applicable-target",
        "empty-targets",
        "empty-targets-and-empty-identifier",
        "missing-targets",
        "unreadable-targets",
        "untyped-target",
        "none-of-several",
    ],
)
@pytest.mark.parametrize("comparer", ["equal", "in", "notequal", "notin"])
def test_context_rules(
    comparer: str,
    targets: object,
    context_type: str,
    identifier: str,
    listed: bool,
    negated: bool,
) -> None:
    context = Context(context_type, identifier=identifier)
    expected = negated if comparer.startswith("not") else listed
    assert _matches("context", comparer, targets, context) is expected


@pytest.mark.parametrize("identifier", ["alice", "bob"])
def test_negated_in_never_matches_a_listed_context(identifier: str) -> None:
    context = Context.single("user", identifier)
    assert _matches("context", "in", [_ALICE, _BOB], context) is True
    assert _matches("context", "notin", [_ALICE, _BOB], context) is False


@pytest.mark.parametrize(
    "comparer",
    ["contains", "notcontains", "startswith", "notstartswith", "endswith", "notendswith"],
)
@pytest.mark.parametrize(
    ("context_type", "identifier"), [("organization", "acme"), ("user", ""), ("user", None)]
)
def test_other_context_comparers_need_an_identifier_and_an_applicable_target(
    comparer: str, context_type: str, identifier: str
) -> None:
    context = Context(context_type, identifier=identifier)
    assert _matches("context", comparer, [_ALICE], context) is False


@pytest.mark.parametrize("comparer", ["equal", "in", "notequal", "notin", "notcontains"])
@pytest.mark.parametrize("members", [[_ALICE], []], ids=["members", "empty-segment"])
def test_segment_never_matches_a_context_with_an_empty_identifier(
    comparer: str, members: list
) -> None:
    assert _matches("segment", comparer, members, Context.single("user", "")) is False
