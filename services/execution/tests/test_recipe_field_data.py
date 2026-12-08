"""A recipe's create_instance `field_data` is judged once, by
`recipe_result.field_data_problem`, against what the device create can send (issue
#1835, DYN-RESULT-5).

Every value reaches the rule the way a real one does: the driver child writes its
answer with `json.dumps(result, default=str)` (`_runner.py`) and the parent reads it
with `json.loads` (`driver_sandbox.execute_driver_method`), so a NaN or a lone
surrogate arrives as a Python `nan` or a surrogate code point.

The rule must agree with the encoder in both directions: every value it refuses for
its content (a non-object and a nesting deeper than FIELD_DATA_MAX_DEPTH aside, which
inventory's request model refuses with 422) is one httpx cannot encode, and every
value it accepts is one httpx encodes and inventory's request model takes (a NUL, any
integer, nesting up to the bound). The depth bound is inventory's own,
`herd_common.json_depth.JSON_OBJECT_MAX_DEPTH` (INV-COL-7, issue #1842).
"""

import json
import math

import httpx
import pytest
from app.services.recipe_result import (
    FIELD_DATA_MAX_DEPTH,
    REPORT_MAX_DEPTH,
    field_data_problem,
    json_type_name,
)
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than
from pydantic import BaseModel

SURROGATE = "\ud800"
# A low surrogate: what `surrogateescape` makes of a byte that is not UTF-8 (0xFF here),
# the case docs/DRIVERS.md names.
LOW_SURROGATE = "\udcff"
NAN = float("nan")


def _created(field_data, *, present=True) -> dict:
    """The sandbox result of a create_instance that returned `field_data`, after the
    child's JSON answer was read back by the parent."""
    output = {"success": True, "instance_ref": "vm-1"}
    if present:
        output["field_data"] = field_data
    answer = json.loads(json.dumps(output, default=str))
    return {"success": True, "output": answer, "error": None, "duration_ms": 1}


def _deep(depth: int) -> dict:
    """A field_data `depth` + 1 levels deep: the object, then `depth` nested arrays."""
    value: object = 1
    for _ in range(depth):
        value = [value]
    return {"d": value}


def _deep_objects(depth: int) -> dict:
    """A field_data `depth` levels deep made of objects only."""
    value: dict = {}
    for _ in range(depth - 1):
        value = {"k": value}
    return value


_NOT_FINITE = "is a number that is not finite (NaN or Infinity)"
_SURROGATE_TEXT = "holds a surrogate code point"

# (id, field_data, the problem named), every value httpx cannot encode.
UNENCODABLE = [
    (
        "surrogate-in-value",
        {"name": "a" + SURROGATE + "b"},
        f'field_data["name"] {_SURROGATE_TEXT}',
    ),
    (
        "surrogate-in-key",
        {"k" + SURROGATE: "v"},
        f'the key field_data["k\\ud800"] {_SURROGATE_TEXT}',
    ),
    (
        "surrogate-nested-in-a-list",
        {"a": [1, ["x" + SURROGATE]]},
        f'field_data["a"][1][0] {_SURROGATE_TEXT}',
    ),
    (
        "surrogate-key-nested-in-an-object",
        {"a": {"b" + SURROGATE: 1}},
        f'the key field_data["a"]["b\\ud800"] {_SURROGATE_TEXT}',
    ),
    (
        "low-surrogate-in-value",
        {"name": "a" + LOW_SURROGATE + "b"},
        f'field_data["name"] {_SURROGATE_TEXT}',
    ),
    (
        "low-surrogate-in-key",
        {"k" + LOW_SURROGATE: "v"},
        f'the key field_data["k\\udcff"] {_SURROGATE_TEXT}',
    ),
    ("nan", {"load": NAN}, f'field_data["load"] {_NOT_FINITE}'),
    ("infinity", {"load": float("inf")}, f'field_data["load"] {_NOT_FINITE}'),
    ("negative-infinity", {"load": float("-inf")}, f'field_data["load"] {_NOT_FINITE}'),
    ("nan-nested", {"a": [{"b": NAN}]}, f'field_data["a"][0]["b"] {_NOT_FINITE}'),
    ("infinity-in-a-list", {"a": [1, 2, float("inf")]}, f'field_data["a"][2] {_NOT_FINITE}'),
]

# (id, field_data, the problem named), every value that encodes but is not an object.
NOT_AN_OBJECT = [
    ("array", [1, 2], "field_data is an array, not an object"),
    ("string", "abc", "field_data is a string, not an object"),
    ("number", 7, "field_data is a number, not an object"),
    ("true", True, "field_data is a boolean, not an object"),
    ("nan-itself", NAN, "field_data is a number, not an object"),
]

# (id, field_data), every value the rule accepts: each encodes, and inventory's
# request model takes it (a NUL is stored by its `json` column, which only refuses a
# number that is not finite; it bounds no integer and no depth).
ACCEPTED = [
    ("ordinary-object", {"mgmt_ip": "192.0.2.10", "n": 3, "ok": True, "none": None}),
    ("nul-in-value", {"name": "a\x00b"}),
    ("nul-in-key", {"a\x00": 1}),
    ("non-ascii", {"name": "café \U0001f600"}),
    ("integer-past-64-bits", {"n": 2**63}),
    ("integer-of-4300-digits", {"n": 10**4299}),
    ("largest-finite-float", {"n": 1.7976931348623157e308}),
    ("nested-to-the-bound", _deep(62)),
    ("objects-nested-to-the-bound", _deep_objects(63)),
    ("empty-object", {}),
]

# Falsy values were always sent as an empty object, and still are.
FALSY = [None, [], "", 0, False]


@pytest.mark.parametrize(
    ("field_data", "problem"),
    [case[1:] for case in UNENCODABLE + NOT_AN_OBJECT],
    ids=[case[0] for case in UNENCODABLE + NOT_AN_OBJECT],
)
def test_a_field_data_the_device_create_cannot_carry_is_named_by_path_or_type(field_data, problem):
    assert field_data_problem(_created(field_data)) == problem


@pytest.mark.parametrize(
    "field_data", [case[1] for case in ACCEPTED], ids=[case[0] for case in ACCEPTED]
)
def test_a_field_data_the_device_create_can_carry_is_accepted(field_data):
    assert field_data_problem(_created(field_data)) is None


@pytest.mark.parametrize("field_data", FALSY, ids=repr)
def test_a_falsy_field_data_is_accepted_as_an_empty_object(field_data):
    assert field_data_problem(_created(field_data)) is None


def test_a_missing_field_data_or_output_is_no_problem_here():
    """A create with no field_data key, or no object at all, is judged by the other
    rules (DYN-RESULT-1, DYN-RESULT-2), not this one."""
    assert field_data_problem(_created(None, present=False)) is None
    for output in (None, [1], "x"):
        assert field_data_problem({"success": True, "output": output}) is None


def _body(field_data) -> dict:
    return {"template_id": "t", "reservation_id": "r", "field_data": field_data, "request_id": "q"}


@pytest.mark.parametrize(
    "field_data", [case[1] for case in UNENCODABLE], ids=[case[0] for case in UNENCODABLE]
)
def test_every_refused_value_is_one_the_request_cannot_encode(field_data):
    """The rule is never looser than the encoder: what it refuses for its content,
    httpx refuses too (UnicodeEncodeError for a surrogate, ValueError otherwise)."""
    value = _created(field_data)["output"]["field_data"]
    with pytest.raises((UnicodeEncodeError, ValueError)):
        httpx.Request("POST", "http://inventory/devices/internal", json=_body(value))


@pytest.mark.parametrize(
    "field_data", [case[1] for case in ACCEPTED], ids=[case[0] for case in ACCEPTED]
)
def test_every_accepted_value_encodes_and_reads_back_unchanged(field_data):
    """The rule is never stricter than the encoder: what it accepts, httpx encodes,
    and the body reads back as the same value."""
    value = _created(field_data)["output"]["field_data"]
    request = httpx.Request("POST", "http://inventory/devices/internal", json=_body(value))
    assert json.loads(request.content)["field_data"] == value


def test_the_first_problem_in_document_order_is_named():
    cases = [
        ({"a": NAN, "b" + SURROGATE: 1}, f'field_data["a"] {_NOT_FINITE}'),
        ({"b" + SURROGATE: NAN}, f'the key field_data["b\\ud800"] {_SURROGATE_TEXT}'),
        ({"x": [1, {"y": SURROGATE}], "z": NAN}, f'field_data["x"][1]["y"] {_SURROGATE_TEXT}'),
        ({"x": [1, {"y": 2}], "z": NAN}, f'field_data["z"] {_NOT_FINITE}'),
    ]
    for field_data, problem in cases:
        assert field_data_problem(_created(field_data)) == problem


def test_the_problem_never_quotes_a_value():
    """A refused string's own text never appears; a key appears only as its JSON
    text, so its NUL and surrogate are escapes and the problem is always sendable."""
    secretish = "do-not-quote-me" + SURROGATE
    problem = field_data_problem(_created({"k\x00": [{"v": secretish}]}))
    assert problem == f'field_data["k\\u0000"][0]["v"] {_SURROGATE_TEXT}'
    assert "do-not-quote-me" not in problem
    problem.encode("utf-8")


# The bound, FIELD_DATA_MAX_DEPTH, written out, so a change to it fails here.
_TOO_DEEP = "is nested deeper than 63 levels"


def test_the_depth_bound_is_measured_from_the_field_data_object():
    """Both sides of the bound (issue #1835 review): a field_data 63 levels deep, of
    arrays or of objects, is accepted; one level more is refused, naming the first
    container past the bound by its path, cut to its first and last eight segments."""
    assert field_data_problem(_created(_deep(62))) is None
    assert field_data_problem(_created(_deep_objects(63))) is None
    # The container at level 64 is field_data["d"] followed by 62 indexes.
    assert field_data_problem(_created(_deep(63))) == (
        'field_data["d"]' + "[0]" * 7 + "..." + "[0]" * 8 + f" {_TOO_DEEP}"
    )
    assert field_data_problem(_created(_deep_objects(64))) == (
        "field_data" + '["k"]' * 8 + "..." + '["k"]' * 8 + f" {_TOO_DEEP}"
    )
    # An empty container past the bound is past it too: its depth is the container's.
    shallow_then_empty = _deep(62)
    inner = shallow_then_empty["d"]
    for _ in range(61):
        inner = inner[0]
    inner[0] = {}  # in place of the 1 at the bottom, so at level 64
    assert field_data_problem(_created(shallow_then_empty)) == (
        'field_data["d"]' + "[0]" * 7 + "..." + "[0]" * 8 + f" {_TOO_DEEP}"
    )


def test_the_depth_bound_is_the_one_inventory_refuses_past():
    """The consumer's bound is inventory's request bound itself (issue #1842), so a
    field_data the consumer sends is never refused by inventory for its depth and one
    it refuses would be; the report's bound stays one level deeper."""
    assert FIELD_DATA_MAX_DEPTH == JSON_OBJECT_MAX_DEPTH == 63
    assert REPORT_MAX_DEPTH == JSON_OBJECT_MAX_DEPTH + 1


def test_a_depth_problem_is_named_in_document_order():
    deep = _deep(63)["d"]
    assert field_data_problem(_created({"a": NAN, "b": deep})) == f'field_data["a"] {_NOT_FINITE}'
    assert field_data_problem(_created({"b": deep, "a": NAN})).endswith(_TOO_DEEP)


class _DictField(BaseModel):
    """A response model field typed `dict`, as inventory's device response carries
    field_data and the validation report carries an output."""

    value: dict


def test_the_depth_bound_is_under_what_a_dict_field_can_serialize():
    """The bound's margin, measured: pydantic-core serializes a `dict` field holding a
    value 255 levels deep and refuses one 256 deep. FIELD_DATA_MAX_DEPTH (63) and
    REPORT_MAX_DEPTH (64) are a quarter of that or less, and a field_data at the bound
    serializes."""
    _DictField(value=_deep(254)).model_dump_json()
    with pytest.raises(ValueError, match="Maximum serialization depth exceeded"):
        _DictField(value=_deep(255)).model_dump_json()
    _DictField(value=_deep(62)).model_dump_json()


def test_a_value_as_deep_as_the_decoder_allows_is_judged_without_recursion():
    """Iterative: a value about as deep as the JSON decoder itself reads, here (the
    depth is measured, in steps of 100, not assumed), is refused by its depth without
    meeting the recursion limit, and `nested_deeper_than` walks it to its leaf."""
    depth = 0
    while True:
        try:
            json.loads("[" * (depth + 100) + "1" + "]" * (depth + 100))
        except RecursionError:
            break
        depth += 100
    depth -= 10  # room for the two objects around the array
    output = json.loads('{"field_data": {"d": ' + "[" * depth + "NaN" + "]" * depth + "}}")
    assert math.isnan(_leaf(output["field_data"]["d"]))
    problem = field_data_problem({"success": True, "output": output})
    assert problem == 'field_data["d"]' + "[0]" * 7 + "..." + "[0]" * 8 + f" {_TOO_DEEP}"
    assert nested_deeper_than(output, depth + 2) is False
    assert nested_deeper_than(output, depth + 1) is True


def _leaf(value):
    while isinstance(value, list):
        value = value[0]
    return value


def test_the_problem_text_is_bounded_whatever_the_keys_hold():
    """Issue #1835 review: a 1 MB key made a 1,000,057 character problem, logged twice.
    Each key is named by the JSON text of its first 64 characters and `...`, and a path
    keeps eight segments at each end."""
    long_key = "k" * 1_000_000
    problem = field_data_problem(_created({long_key: NAN}))
    assert problem == f'field_data["{"k" * 64}"...] {_NOT_FINITE}'
    # The longest text a key can make: 64 NULs, each a six-character escape.
    nul_key = "\x00" * 100
    nul_segment = '["' + "\\u0000" * 64 + '"...]'
    value: object = NAN
    for _ in range(30):
        value = {nul_key: value}
    problem = field_data_problem(_created(value))
    assert problem == ("field_data" + nul_segment * 8 + "..." + nul_segment * 8 + f" {_NOT_FINITE}")
    assert len(problem) < 6_500
    # A surrogate past a key's first 64 characters still refuses it, by the cut path.
    problem = field_data_problem(_created({"k" * 64 + LOW_SURROGATE: 1}))
    assert problem == f'the key field_data["{"k" * 64}"...] {_SURROGATE_TEXT}'


@pytest.mark.parametrize(
    ("value", "name"),
    [
        ({}, "an object"),
        ([], "an array"),
        ("", "a string"),
        (0, "a number"),
        (1.5, "a number"),
        (True, "a boolean"),
        (False, "a boolean"),
        (None, "null"),
    ],
)
def test_json_type_name_names_every_json_type(value, name):
    assert json_type_name(value) == name
