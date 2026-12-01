from zenmanage import Flag

BOOL_FLAG = Flag(
    version="1",
    type="boolean",
    key="feature",
    name="Feature",
    target={"value": {"value": {"boolean": True}}},
    rules=[],
)


STRING_FLAG = Flag(
    version="1",
    type="string",
    key="checkout-flow",
    name="Checkout",
    target={"value": {"value": {"string": "one-page"}}},
    rules=[],
)


NUMBER_FLAG = Flag(
    version="1",
    type="number",
    key="timeout",
    name="Timeout",
    target={"value": {"value": {"number": 42}}},
    rules=[],
)


JSON_FLAG = Flag(
    version="1",
    type="json",
    key="limits",
    name="Limits",
    target={"value": {"value": {"json": {"max": 10, "tags": ["a", "b"]}}}},
    rules=[],
)


def test_flag_accessors() -> None:
    assert BOOL_FLAG.is_enabled()
    assert BOOL_FLAG.as_bool() is True

    assert STRING_FLAG.as_string() == "one-page"
    assert STRING_FLAG.as_number() == 0.0

    assert NUMBER_FLAG.as_number() == 42.0
    assert NUMBER_FLAG.as_string() == ""

    assert JSON_FLAG.as_json() == {"max": 10, "tags": ["a", "b"]}
    assert JSON_FLAG.get_value() == {"max": 10, "tags": ["a", "b"]}


def test_as_json_returns_list_when_decoded_value_is_a_list() -> None:
    list_flag = Flag(
        version="1",
        type="json",
        key="ids",
        name="ids",
        target={"value": {"value": {"json": [1, 2, 3]}}},
        rules=[],
    )
    assert list_flag.as_json() == [1, 2, 3]


def test_as_json_safe_zero_value_for_non_json_flags() -> None:
    assert BOOL_FLAG.as_json() == {}
    assert STRING_FLAG.as_json() == {}
    assert NUMBER_FLAG.as_json() == {}


def test_as_json_safe_zero_value_for_bare_scalar_json() -> None:
    scalar_flag = Flag(
        version="1",
        type="json",
        key="odd",
        name="odd",
        target={"value": {"value": {"json": 5}}},
        rules=[],
    )
    assert scalar_flag.as_json() == {}


def test_flag_roundtrip() -> None:
    payload = STRING_FLAG.to_dict()
    hydrated = Flag.from_dict(payload)
    assert hydrated.key == STRING_FLAG.key
    assert hydrated.as_string() == "one-page"


def test_json_flag_roundtrip() -> None:
    payload = JSON_FLAG.to_dict()
    hydrated = Flag.from_dict(payload)
    assert hydrated.key == JSON_FLAG.key
    assert hydrated.as_json() == {"max": 10, "tags": ["a", "b"]}


def test_flag_bool_and_number_cross_casts() -> None:
    # Per the cross-SDK coercion contract, as_bool() returns True unconditionally
    # for every non-boolean type, regardless of the underlying value -- including
    # a number flag set to 0 or a string flag set to "".
    numeric = Flag(
        version="1",
        type="number",
        key="n",
        name="n",
        target={"value": {"value": {"number": 0}}},
        rules=[],
    )
    assert numeric.as_bool() is True

    as_bool_string = Flag(
        version="1",
        type="string",
        key="s",
        name="s",
        target={"value": {"value": {"string": ""}}},
        rules=[],
    )
    assert as_bool_string.as_bool() is True


def test_flag_number_fallback_branches() -> None:
    bool_payload = Flag(
        version="1",
        type="boolean",
        key="b",
        name="b",
        target={"value": {"value": {"boolean": True}}},
        rules=[],
    )
    assert bool_payload.as_number() == 0.0

    invalid_string = Flag(
        version="1",
        type="string",
        key="s",
        name="s",
        target={"value": {"value": {"string": "not-a-number"}}},
        rules=[],
    )
    assert invalid_string.as_number() == 0.0


def test_flag_get_value_unknown_shape_fallback() -> None:
    odd = Flag(
        version="1",
        type="string",
        key="odd",
        name="odd",
        target={"value": {"value": {"other": "x"}}},
        rules=[],
    )
    assert odd.get_value() == "x"


def test_is_enabled_false_for_non_boolean() -> None:
    assert not STRING_FLAG.is_enabled()


def test_as_string_safe_zero_value_for_boolean_and_number() -> None:
    # Per the cross-SDK coercion contract, the wrong accessor never converts.
    assert BOOL_FLAG.as_string() == ""
    assert NUMBER_FLAG.as_string() == ""


def test_as_string_safe_zero_value_for_false_and_zero() -> None:
    false_flag = Flag(
        version="1",
        type="boolean",
        key="f",
        name="f",
        target={"value": {"value": {"boolean": False}}},
        rules=[],
    )
    zero_flag = Flag(
        version="1",
        type="number",
        key="z",
        name="z",
        target={"value": {"value": {"number": 0}}},
        rules=[],
    )
    assert false_flag.as_string() == ""
    assert zero_flag.as_string() == ""


def test_as_number_safe_zero_value_for_other_types() -> None:
    numeric_string = Flag(
        version="1",
        type="string",
        key="s",
        name="s",
        target={"value": {"value": {"string": "42"}}},
        rules=[],
    )
    assert numeric_string.as_number() == 0
    assert BOOL_FLAG.as_number() == 0
    assert JSON_FLAG.as_number() == 0
    assert STRING_FLAG.as_number() == 0


def test_matching_accessor_still_returns_its_own_value() -> None:
    float_flag = Flag(
        version="1",
        type="number",
        key="n",
        name="n",
        target={"value": {"value": {"number": 3.5}}},
        rules=[],
    )
    assert float_flag.as_number() == 3.5
    assert STRING_FLAG.as_string() == "one-page"
    empty_string = Flag(
        version="1",
        type="string",
        key="e",
        name="e",
        target={"value": {"value": {"string": ""}}},
        rules=[],
    )
    assert empty_string.as_string() == ""


def test_as_string_unwrapped_value_fallback_matches_php() -> None:
    def unwrapped(raw: object) -> Flag:
        return Flag(
            version="1",
            type="string",
            key="x",
            name="x",
            target={"value": {"value": {"other": raw}}},
            rules=[],
        )

    assert unwrapped("x").as_string() == "x"
    assert unwrapped(7).as_string() == "7"
    assert unwrapped(7.5).as_string() == "7.5"
    assert unwrapped(True).as_string() == "1"
    assert unwrapped(False).as_string() == ""
    assert unwrapped({"a": 1}).as_string() == ""
    assert unwrapped([1]).as_string() == ""
    assert unwrapped(None).as_string() == ""
    empty = Flag(
        version="1",
        type="string",
        key="x",
        name="x",
        target={"value": {"value": {}}},
        rules=[],
    )
    assert empty.as_string() == ""


def test_as_string_safe_zero_value_for_json_flag() -> None:
    # Per the cross-SDK coercion contract (zenmanage-php README), calling the
    # "wrong" accessor on a json-typed flag returns that type's safe zero
    # value instead of stringifying the decoded dict/list.
    assert JSON_FLAG.as_string() == ""


def test_as_string_safe_zero_value_for_json_list_flag() -> None:
    list_flag = Flag(
        version="1",
        type="json",
        key="ids",
        name="ids",
        target={"value": {"value": {"json": [1, 2, 3]}}},
        rules=[],
    )
    assert list_flag.as_string() == ""


def test_as_bool_true_for_empty_json_flag() -> None:
    # as_bool() must not fall through to the raw truthiness of the decoded
    # value -- an empty {}/[] is falsy in Python but must still return True,
    # per the cross-SDK coercion contract.
    empty_object = Flag(
        version="1",
        type="json",
        key="obj",
        name="obj",
        target={"value": {"value": {"json": {}}}},
        rules=[],
    )
    assert empty_object.as_bool() is True

    empty_list = Flag(
        version="1",
        type="json",
        key="list",
        name="list",
        target={"value": {"value": {"json": []}}},
        rules=[],
    )
    assert empty_list.as_bool() is True


def test_as_number_from_first_fallback_variants() -> None:
    bool_first = Flag(
        version="1",
        type="string",
        key="x",
        name="x",
        target={"value": {"value": {"other": True}}},
        rules=[],
    )
    # A bare bool isn't numeric, matching the PHP SDK.
    assert bool_first.as_number() == 0.0

    str_first = Flag(
        version="1",
        type="string",
        key="x",
        name="x",
        target={"value": {"value": {"other": "7.5"}}},
        rules=[],
    )
    assert str_first.as_number() == 7.5

    none_first = Flag(
        version="1",
        type="string",
        key="x",
        name="x",
        target={"value": {"value": {}}},
        rules=[],
    )
    assert none_first.as_number() == 0.0

    int_first = Flag(
        version="1",
        type="number",
        key="x",
        name="x",
        target={"value": {"value": {"other": 3}}},
        rules=[],
    )
    assert int_first.as_number() == 3.0

    junk_first = Flag(
        version="1",
        type="string",
        key="x",
        name="x",
        target={"value": {"value": {"other": "abc"}}},
        rules=[],
    )
    assert junk_first.as_number() == 0.0

    container_first = Flag(
        version="1",
        type="json",
        key="x",
        name="x",
        target={"value": {"value": {"other": {"a": 1}}}},
        rules=[],
    )
    assert container_first.as_number() == 0.0


def test_get_value_prefers_typed_values() -> None:
    assert BOOL_FLAG.get_value() is True
    assert STRING_FLAG.get_value() == "one-page"
    assert NUMBER_FLAG.get_value() == 42


def test_to_dict_includes_rollout_when_present() -> None:
    rollout_flag = Flag(
        version="1",
        type="boolean",
        key="feature",
        name="Feature",
        target={"value": {"value": {"boolean": False}}},
        rules=[],
        rollout={
            "target": {"value": {"value": {"boolean": True}}},
            "rules": [],
            "percentage": 100,
            "salt": "salt",
            "status": "active",
        },
    )
    assert "rollout" in rollout_flag.to_dict()
