"""herd_common.upstream_body.read_json_body (issue #1577).

The helper's contract, row by row: a body the decoder refuses is `not_json` or
`too_deep`, a parsed body that is not an instance of `expect` is `wrong_type`, and
anything else is returned as parsed. The exception carries only its fixed reason:
no body bytes in its text, and neither `__cause__` nor `__context__` holds the
decoder's exception (a `JSONDecodeError` keeps the whole body as its `doc`).
"""

import json

import httpx
import pytest
from herd_common import upstream_body
from herd_common.upstream_body import (
    LIST_REPEATED,
    LIST_UNENDED,
    LIST_WALK_MAX_PAGES,
    NOT_JSON,
    REASONS,
    TOO_DEEP,
    WRONG_FIELD,
    WRONG_TYPE,
    UpstreamBodyUnusable,
    is_page_total,
    is_uuid_text,
    list_walk_pages,
    read_json_body,
    read_relayed_body,
)

from tests.test_json_depth import _arrays, _objects

MARKER = "upstream-body-marker"
# Far past every interpreter's recursion limit: the depth at which `json` raises
# differs between 3.12 and 3.14 (#1487, #1538).
DEPTH = 100_000

UNPARSEABLE = {
    "empty": (b"", NOT_JSON),
    "not_json": (f"<html>{MARKER}</html>".encode(), NOT_JSON),
    "truncated": (b'{"a": "' + MARKER.encode(), NOT_JSON),
    "not_utf8": (b'{"a": "' + MARKER.encode() + b'\xff\xfe"}', NOT_JSON),
    "huge_integer": (b"9" * 5_000, NOT_JSON),
    "deep_array": (b"[" * DEPTH + b"]" * DEPTH, TOO_DEEP),
    "deep_object": (b'{"a":' * DEPTH + b"1" + b"}" * DEPTH, TOO_DEEP),
}

PARSED = {
    "object": {"a": MARKER},
    "list": [MARKER],
    "string": MARKER,
    "integer": 5,
    "float": 1.5,
    "boolean": True,
    "null": None,
}

# For each `expect`, the PARSED names it admits; every other parsed value is wrong_type.
ADMITS = {
    "dict": (dict, {"object"}),
    "list": (list, {"list"}),
    "dict_or_none": ((dict, type(None)), {"object", "null"}),
    "object": (object, set(PARSED)),
}


def _response(body: bytes) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": "application/json"})


def _assert_carries_nothing(exc: UpstreamBodyUnusable) -> None:
    assert str(exc) == f"upstream body unusable: {exc.reason}"
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert MARKER not in repr(exc)


@pytest.mark.parametrize("expect_name", ADMITS)
@pytest.mark.parametrize(("body", "reason"), UNPARSEABLE.values(), ids=UNPARSEABLE.keys())
def test_a_body_the_decoder_refuses_is_its_fixed_reason_for_every_expect(body, reason, expect_name):
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_json_body(_response(body), expect=ADMITS[expect_name][0])
    assert caught.value.reason == reason
    _assert_carries_nothing(caught.value)


@pytest.mark.parametrize("expect_name", ADMITS)
@pytest.mark.parametrize("value_name", PARSED)
def test_a_parsed_body_is_returned_or_wrong_type_by_expect(value_name, expect_name):
    expect, admitted = ADMITS[expect_name]
    resp = _response(json.dumps(PARSED[value_name]).encode())
    if value_name in admitted:
        assert read_json_body(resp, expect=expect) == PARSED[value_name]
        return
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_json_body(resp, expect=expect)
    assert caught.value.reason == WRONG_TYPE
    _assert_carries_nothing(caught.value)


def test_the_reasons_are_the_six_fixed_codes_and_no_other_is_accepted():
    assert REASONS == {
        NOT_JSON,
        TOO_DEEP,
        WRONG_TYPE,
        WRONG_FIELD,
        LIST_UNENDED,
        LIST_REPEATED,
    }
    assert UpstreamBodyUnusable(WRONG_FIELD).reason == WRONG_FIELD
    assert str(UpstreamBodyUnusable(LIST_UNENDED)) == "upstream body unusable: list_unended"
    assert str(UpstreamBodyUnusable(LIST_REPEATED)) == "upstream body unusable: list_repeated"
    with pytest.raises(ValueError):
        UpstreamBodyUnusable(MARKER)


def test_it_parses_through_the_responses_own_json_method():
    """A stub that defines only `json(**kwargs)` works, as the services' unit tests
    use (MagicMock included); the helper passes its `parse_constant` hook."""
    seen: dict = {}

    class Stub:
        def json(self, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

    assert read_json_body(Stub(), expect=dict) == {"ok": True}
    assert set(seen) == {"parse_constant", "parse_float"}


# Bodies the decoder accepts that no response can render again (`allow_nan=False`,
# then UTF-8): each is not_json for every expect.
UNRENDERABLE = {
    "nan": b'{"a": NaN}',
    "infinity": b"[Infinity]",
    "minus_infinity": b"-Infinity",
    "nested_nan": b'{"a": [1, {"b": NaN}]}',
    "overflowing_float": b'{"a": 1e400}',
    "overflowing_negative_float": b"[-1.5e999]",
    "lone_high_surrogate": b'{"a": "\\ud800"}',
    "lone_low_surrogate": b'"\\udfff"',
    "lone_surrogate_key": b'{"\\udc00": 1}',
    "nested_lone_surrogate": b'[[{"a": ["x\\ud800y"]}]]',
}


@pytest.mark.parametrize("expect_name", ADMITS)
@pytest.mark.parametrize("body", UNRENDERABLE.values(), ids=UNRENDERABLE.keys())
def test_a_non_finite_constant_or_a_lone_surrogate_is_not_json(body, expect_name):
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_json_body(_response(body), expect=ADMITS[expect_name][0])
    assert caught.value.reason == NOT_JSON
    _assert_carries_nothing(caught.value)


@pytest.mark.parametrize(
    ("body", "value"),
    [
        (b'{"a": "\\ud83d\\ude00"}', {"a": "\U0001f600"}),
        (b'{"a": 1e308, "b": -0.0, "c": "NaN"}', {"a": 1e308, "b": -0.0, "c": "NaN"}),
    ],
    ids=["surrogate_pair", "finite_numbers_and_the_text_nan"],
)
def test_a_surrogate_pair_and_finite_numbers_are_honest(body, value):
    """The honest neighbours of the table above are returned as parsed."""
    assert read_json_body(_response(body), expect=dict) == value


def test_the_table_is_not_vacuous():
    """Each decoder failure class and each JSON type is in the tables."""
    assert {reason for _, reason in UNPARSEABLE.values()} == {NOT_JSON, TOO_DEEP}
    assert {type(v).__name__ for v in PARSED.values()} == {
        "dict",
        "list",
        "str",
        "int",
        "float",
        "bool",
        "NoneType",
    }


# Issue #1977: the values a list page's `total` can hold, as `json.loads` yields them.
PAGE_TOTALS = {
    "zero": (0, True),
    "one": (1, True),
    "a_page": (500, True),
    "large": (10**18, True),
    "true": (True, False),
    "false": (False, False),
    "minus_one": (-1, False),
    "with_a_fraction": (500.0, False),
    "string": ("500", False),
    "null": (None, False),
    "list": ([500], False),
    "object": ({"total": 500}, False),
}


@pytest.mark.parametrize(("raw", "usable"), PAGE_TOTALS.values(), ids=PAGE_TOTALS.keys())
def test_only_a_non_negative_json_integer_is_a_page_total(raw, usable):
    """`is_page_total`: a JSON integer at or above 0, and nothing else. Each value
    goes through `json.dumps` and `json.loads` first, so the table is what a parsed
    body holds (a boolean stays a bool, `500.0` stays a float)."""
    assert is_page_total(json.loads(json.dumps(raw))) is usable


# --- issue #1991: the one page bound of every walk over another service's list ---


def test_the_page_bound_is_200_pages():
    """The bound the specs state (RES-FORK-15, INV-GRP-12, OPS-REPORT-10): 200 pages,
    40,000 active forks at cabling's 200 a page and 100,000 rows at 500 a page."""
    assert LIST_WALK_MAX_PAGES == 200
    assert list(list_walk_pages()) == list(range(200))


def test_the_walk_reads_the_bound_when_it_starts(monkeypatch):
    """`list_walk_pages` reads the module's constant on each call, so the constant is
    the one place every walk's bound is set; a copy taken at import would not move."""
    monkeypatch.setattr(upstream_body, "LIST_WALK_MAX_PAGES", 3)
    assert list(list_walk_pages()) == [0, 1, 2]


# --- read_relayed_body: a body a route answers its own caller with (issue #2033) ---


@pytest.mark.parametrize("nested", [_objects, _arrays], ids=["objects", "arrays"])
@pytest.mark.parametrize("bound", [None, 1, 5, 65])
def test_a_relayed_body_is_returned_at_its_bound_and_too_deep_one_level_past(nested, bound):
    """Both sides of the bound, the default (63) and a relay's own: at it the value is
    returned as sent, one level deeper is `too_deep`."""
    kwargs = {} if bound is None else {"max_depth": bound}
    at = 63 if bound is None else bound
    honest = nested(at)
    assert read_relayed_body(_response(json.dumps(honest).encode()), **kwargs) == honest
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_relayed_body(_response(json.dumps(nested(at + 1)).encode()), **kwargs)
    assert caught.value.reason == TOO_DEEP
    _assert_carries_nothing(caught.value)


@pytest.mark.parametrize(("body", "reason"), UNPARSEABLE.values(), ids=UNPARSEABLE.keys())
def test_a_relayed_body_the_decoder_refuses_keeps_its_reason(body, reason):
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_relayed_body(_response(body))
    assert caught.value.reason == reason
    _assert_carries_nothing(caught.value)


def test_a_relayed_body_takes_any_json_type_unless_told_which():
    for value in PARSED.values():
        assert read_relayed_body(_response(json.dumps(value).encode())) == value
    with pytest.raises(UpstreamBodyUnusable) as caught:
        read_relayed_body(_response(b"[]"), expect=dict)
    assert caught.value.reason == WRONG_TYPE


@pytest.mark.parametrize(
    "value,expected",
    [
        ("11111111-1111-1111-1111-111111111111", True),
        ("abcdef00-0000-4000-8000-00000000000a", True),
        ("ABCDEF00-0000-4000-8000-00000000000A", False),
        ("abcdef0000004000800000000000000a", False),
        ("11111111111111111111111111111111", False),
        ("{abcdef00-0000-4000-8000-00000000000a}", False),
        ("urn:uuid:abcdef00-0000-4000-8000-00000000000a", False),
        ("abcdef-000000-4000-8000-00000000000a", False),
        (" abcdef00-0000-4000-8000-00000000000a", False),
        ("abcdef00-0000-4000-8000-00000000000a\n", False),
        (int("1" * 32), False),
        ("not-a-uuid", False),
        ("", False),
        (None, False),
        (True, False),
        (["11111111-1111-1111-1111-111111111111"], False),
    ],
)
def test_an_id_field_is_a_uuid_string_in_the_canonical_form(value, expected):
    assert is_uuid_text(value) is expected
