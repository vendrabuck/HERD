"""What a published schema may be: its structural bounds, and how reading it is
memoized (CFG-SCHEMA-16).

`validate_device_config_with_schema` reads a driver's published schema only when it is
within the structural bounds of `herd_common.device_config` (its JSON text, its
objects, its JSON values, its arrays, its strings, its integers and floats, its
patterns), checked
in one walk before the schema is cleaned, before any pattern is compiled by any engine,
and before the schema check. A schema past a bound is unusable for every config with
that bound's fixed text, and the caller falls back to the registry. What reading a
schema within the bounds comes to (the cleaned schema, or the fixed text of its
refusal) is memoized per process by the schema's JSON text, at most 64 texts.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import re2
from herd_common import device_config
from herd_common.device_config import (
    SCHEMA_ARRAY_TOO_LONG,
    SCHEMA_INTEGER_TOO_LARGE,
    SCHEMA_NUMBER_NOT_FINITE,
    SCHEMA_PATTERN_TOO_LONG,
    SCHEMA_STRING_TOO_LONG,
    SCHEMA_TOO_LARGE,
    SCHEMA_TOO_MANY_OBJECTS,
    SCHEMA_TOO_MANY_PATTERNS,
    SCHEMA_TOO_MANY_VALUES,
    ConfigValidationError,
    PublishedSchemaError,
    _sanitize_published_schema,
    published_schema_text,
    validate_device_config_with_schema,
)

# Written into every schema the tests build: no message may carry it.
MARKER = "drv-marker-41a9"

# The bounds as literals, not read from the module, so a change of one fails here.
MAX_BYTES = 65_536
MAX_OBJECTS = 200
MAX_VALUES = 2_000
MAX_ARRAY = 256
MAX_STRING = 1_024
MAX_INTEGER_BITS = 64
MAX_PATTERNS = 64
MAX_PATTERN = 256
MEMO_ENTRIES = 64


@pytest.fixture(autouse=True)
def _empty_read_memo():
    """Every test starts and ends with nothing read, so no case leans on another's."""
    device_config._READ_MEMO.clear()
    yield
    device_config._READ_MEMO.clear()


def _judge(schema: dict, config: dict[str, Any] | None = None) -> None:
    validate_device_config_with_schema(
        "Management", {"vlan": 1} if config is None else config, schema=schema, role="r1"
    )


def _assert_refused(schema: Any, text: str) -> None:
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    assert str(exc.value) == text
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert MARKER not in str(exc.value)
    assert published_schema_text(schema) == (None, text)


def test_the_bounds_and_their_texts_are_the_documented_ones():
    assert device_config.PUBLISHED_SCHEMA_MAX_BYTES == MAX_BYTES
    assert device_config.PUBLISHED_SCHEMA_MAX_OBJECTS == MAX_OBJECTS
    assert device_config.PUBLISHED_SCHEMA_MAX_VALUES == MAX_VALUES
    assert device_config.PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS == MAX_ARRAY
    assert device_config.PUBLISHED_SCHEMA_MAX_STRING_CHARS == MAX_STRING
    assert device_config.PUBLISHED_SCHEMA_MAX_INTEGER_BITS == MAX_INTEGER_BITS
    assert device_config.PUBLISHED_SCHEMA_MAX_PATTERNS == MAX_PATTERNS
    assert device_config.PUBLISHED_SCHEMA_MAX_PATTERN_CHARS == MAX_PATTERN
    assert device_config._READ_MEMO_ENTRIES == MEMO_ENTRIES
    assert SCHEMA_TOO_LARGE == "published schema is larger than 65536 bytes of JSON"
    assert SCHEMA_TOO_MANY_OBJECTS == "published schema holds more than 200 JSON objects"
    assert SCHEMA_TOO_MANY_VALUES == "published schema holds more than 2000 JSON values"
    assert SCHEMA_ARRAY_TOO_LONG == "published schema holds an array of more than 256 items"
    assert SCHEMA_STRING_TOO_LONG == ("published schema holds a string longer than 1024 characters")
    assert SCHEMA_INTEGER_TOO_LARGE == "published schema holds an integer of more than 64 bits"
    assert SCHEMA_NUMBER_NOT_FINITE == "published schema holds a number that is not finite"
    assert SCHEMA_TOO_MANY_PATTERNS == "published schema holds more than 64 patterns"
    assert SCHEMA_PATTERN_TOO_LONG == (
        "published schema holds a pattern longer than 256 characters"
    )


# --- Each bound, on both sides ------------------------------------------------------


def _sized(total: int) -> dict:
    """A schema whose JSON text (as `json.dumps` writes it) is exactly `total` bytes,
    from strings of at most 1,000 characters under a key HERD does not know."""
    schema: dict = {"title": MARKER, "x-filler": []}
    while len(json.dumps(schema)) + 1004 < total:
        schema["x-filler"].append("a" * 1000)
    schema["x-filler"].append("")
    schema["x-filler"][-1] = "a" * (total - len(json.dumps(schema)))
    assert len(json.dumps(schema)) == total
    return schema


def test_a_schema_of_the_largest_size_reads_and_one_byte_more_is_unusable():
    _judge(_sized(MAX_BYTES))
    _assert_refused(_sized(MAX_BYTES + 1), SCHEMA_TOO_LARGE)


def test_the_size_counts_the_json_text_with_its_escapes():
    """A non-ASCII character is written `\\uXXXX`, six bytes: 10,923 of them fill
    65,538 bytes of string, past the bound, though they are only 10,923 characters."""
    schema = {"x-filler": ["é" * 1000] * 10 + ["é" * 923]}
    assert len(json.dumps(schema)) > MAX_BYTES
    _assert_refused(schema, SCHEMA_TOO_LARGE)


def _with_objects(count: int) -> dict:
    """`count` JSON objects in all: the schema itself and `count - 1` empty ones."""
    return {"title": MARKER, "x-objects": [{} for _ in range(count - 1)]}


def test_the_most_objects_read_and_one_more_is_unusable():
    _judge(_with_objects(MAX_OBJECTS))
    _assert_refused(_with_objects(MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS)


def test_every_object_counts_wherever_it_sits():
    """Objects inside data (`const`, `enum`) count too: a `$ref` can make any of them a
    schema."""
    schema = {
        "title": MARKER,
        "properties": {
            "vlan": {"const": {"a": {}}},
            "hostname": {"enum": [{} for _ in range(MAX_OBJECTS - 5)]},
        },
    }
    # The schema, `properties`, its two members, `const`'s object and its member, and
    # the enum's objects.
    assert 1 + 1 + 2 + 2 + (MAX_OBJECTS - 5) == MAX_OBJECTS + 1
    _assert_refused(schema, SCHEMA_TOO_MANY_OBJECTS)


def _with_values(count: int) -> dict:
    """`count` JSON values in all: the schema, its two members, and the object's
    members (an object, since no array may hold that many)."""
    return {"title": MARKER, "x-values": {f"v{i}": 0 for i in range(count - 3)}}


def test_the_most_values_read_and_one_more_is_unusable():
    _judge(_with_values(MAX_VALUES))
    _assert_refused(_with_values(MAX_VALUES + 1), SCHEMA_TOO_MANY_VALUES)


class _UnreadableList(list):
    """A list whose items cannot be read: the walk must refuse it by its length."""

    def __iter__(self):
        raise AssertionError("the walk read the items of a list past the bound")


class _UnreadableDict(dict):
    def items(self):
        raise AssertionError("the walk read the members of an object past the bound")


def test_the_walk_stops_at_a_container_past_the_bound_without_reading_it():
    _assert_refused(
        {"title": MARKER, "x-values": _UnreadableList([0] * (MAX_ARRAY + 1))},
        SCHEMA_ARRAY_TOO_LONG,
    )
    members = _UnreadableDict({f"k{i}": 0 for i in range(MAX_VALUES)})
    _assert_refused({"title": MARKER, "x-values": members}, SCHEMA_TOO_MANY_VALUES)


# Every place an array sits: the keywords whose value is one (`type`, `enum`,
# `required`, `examples`, the combinators, `prefixItems`), data, a key HERD does not
# know, and inside `dependencies` and `dependentRequired`.
def _array_at(where: str, items: list) -> dict:
    places = {
        "type": {"type": items},
        "enum": {"enum": items},
        "required": {"required": items},
        "examples": {"examples": items},
        "all-of": {"allOf": items},
        "prefix-items": {"prefixItems": items},
        "const-data": {"const": {"nested": [items]}},
        "unknown-key": {"x-list": items},
        "dependencies": {"dependencies": {"hostname": items}},
        "dependent-required": {"dependentRequired": {"hostname": items}},
    }
    return {"title": MARKER, "properties": {"vlan": places[where]}}


ARRAY_PLACES = [
    "type",
    "enum",
    "required",
    "examples",
    "all-of",
    "prefix-items",
    "const-data",
    "unknown-key",
    "dependencies",
    "dependent-required",
]


@pytest.mark.parametrize("where", ARRAY_PLACES)
def test_the_longest_array_reads_and_one_item_more_is_unusable(where):
    """An array of 256 items is within the bounds (and, where the meta-schema takes
    it, the schema reads); one of 257, anywhere, is unusable before any other work."""

    def items(count: int) -> list:
        if where in ("all-of", "prefix-items"):
            return [True] * count
        return [f"n{i}" for i in range(count)]

    at_bound = _array_at(where, items(MAX_ARRAY))
    assert published_schema_text(at_bound)[1] is None
    if where != "type":  # 256 distinct names are not type names: not a valid schema
        assert _sanitize_published_schema(at_bound) == at_bound
    _assert_refused(_array_at(where, items(MAX_ARRAY + 1)), SCHEMA_ARRAY_TOO_LONG)


@pytest.mark.parametrize("where", ["value", "key", "pattern-key-data"])
def test_the_longest_string_reads_and_one_character_more_is_unusable(where):
    def schema(length: int) -> dict:
        text = "s" * length
        if where == "value":
            return {"title": MARKER, "description": text}
        if where == "key":
            return {"title": MARKER, "properties": {text: {"type": "string"}}}
        return {"title": MARKER, "examples": [{text: 1}]}

    _judge(schema(MAX_STRING))
    _assert_refused(schema(MAX_STRING + 1), SCHEMA_STRING_TOO_LONG)


@pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
def test_the_largest_integer_reads_and_one_bit_more_is_unusable(sign):
    largest = sign * (2**MAX_INTEGER_BITS - 1)
    _judge({"title": MARKER, "properties": {"vlan": {"not": {"const": largest}}}})
    _assert_refused(
        {"title": MARKER, "properties": {"vlan": {"maximum": sign * 2**MAX_INTEGER_BITS}}},
        SCHEMA_INTEGER_TOO_LARGE,
    )
    _assert_refused({"title": MARKER, "default": [sign * 10**4000]}, SCHEMA_INTEGER_TOO_LARGE)


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_a_number_that_is_not_finite_is_unusable(value):
    _judge({"title": MARKER, "properties": {"vlan": {"maximum": 1.0e308}}})
    _assert_refused(
        {"title": MARKER, "properties": {"vlan": {"maximum": value}}}, SCHEMA_NUMBER_NOT_FINITE
    )


def _with_patterns(count: int) -> dict:
    """`count` patterns: half `pattern` values, half `patternProperties` keys, and one
    inside data, which counts as well."""
    values = count // 2
    properties = {f"p{i}": {"type": "string", "pattern": f"^v{i}$"} for i in range(values - 1)}
    return {
        "title": MARKER,
        "properties": properties,
        "patternProperties": {f"^k{i}$": {} for i in range(count - values)},
        "examples": [{"pattern": "^in-data$"}],
    }


def test_the_most_patterns_read_and_one_more_is_unusable():
    _judge(_with_patterns(MAX_PATTERNS))
    _assert_refused(_with_patterns(MAX_PATTERNS + 1), SCHEMA_TOO_MANY_PATTERNS)


@pytest.mark.parametrize("where", ["pattern", "pattern-property", "under-dependencies"])
def test_the_longest_pattern_reads_and_one_character_more_is_unusable(where):
    def schema(length: int) -> dict:
        pattern = "a" * length
        if where == "pattern":
            return {"title": MARKER, "properties": {"hostname": {"pattern": pattern}}}
        if where == "pattern-property":
            return {"title": MARKER, "patternProperties": {pattern: {}}}
        return {"title": MARKER, "dependencies": {"hostname": {"pattern": pattern}}}

    _judge(schema(MAX_PATTERN))
    _assert_refused(schema(MAX_PATTERN + 1), SCHEMA_PATTERN_TOO_LONG)


def _longest_array(value: Any) -> int:
    if isinstance(value, dict):
        return max((_longest_array(member) for member in value.values()), default=0)
    if isinstance(value, list):
        return max([len(value), *(_longest_array(item) for item in value)])
    return 0


def test_the_real_schemas_are_far_inside_every_bound():
    """The registry's schemas and the FRR driver's (read from its source in the budget
    tests) are inside every bound with room; this pins the room the spec states for the
    registry's largest, and the array bound's room: more than eight times the longest
    array of any of them, and of a 30-value `enum` a vendor schema needs."""
    text, problem = published_schema_text(device_config.CONFIG_SCHEMAS["Layer 3 Switch"])
    assert problem is None
    assert len(text) * 50 < MAX_BYTES
    path = Path(__file__).resolve().parents[3] / "drivers" / "frr_mgmt" / "driver.py"
    spec = importlib.util.spec_from_file_location("frr_mgmt_bounds_source", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    schemas = [module.Driver.config_schema(), *device_config.CONFIG_SCHEMAS.values()]
    longest = max(_longest_array(schema) for schema in schemas)
    assert longest == 3
    assert max(longest, 30) * 8 < MAX_ARRAY


# --- Bounds first, before any other work ----------------------------------------------


@pytest.fixture
def nothing_else_runs(monkeypatch):
    """The cleaning, RE2's compile, and the schema check raise if anything calls
    them."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("work was done on a schema past a bound")

    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", _forbidden)
    monkeypatch.setattr(re2, "compile", _forbidden)
    monkeypatch.setattr(device_config, "_clean_published_schema", _forbidden)


@pytest.mark.parametrize(
    ("schema", "text"),
    [
        (_sized(MAX_BYTES + 1), SCHEMA_TOO_LARGE),
        (_with_objects(MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS),
        (_with_values(MAX_VALUES + 1), SCHEMA_TOO_MANY_VALUES),
        (_array_at("type", [True] * (MAX_ARRAY + 1)), SCHEMA_ARRAY_TOO_LONG),
        (
            {"properties": {"hostname": {"pattern": "(" * (MAX_PATTERN + 1)}}},
            SCHEMA_PATTERN_TOO_LONG,
        ),
        (_with_patterns(MAX_PATTERNS + 1), SCHEMA_TOO_MANY_PATTERNS),
    ],
    ids=["size", "objects", "values", "array", "pattern-length", "patterns"],
)
def test_a_schema_past_a_bound_is_refused_before_any_other_work(nothing_else_runs, schema, text):
    _assert_refused(schema, text)


@pytest.mark.parametrize(
    ("schema", "text"),
    [
        (_with_objects(MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS),
        (_with_values(MAX_VALUES + 1), SCHEMA_TOO_MANY_VALUES),
        (_array_at("enum", [0] * (MAX_ARRAY + 1)), SCHEMA_ARRAY_TOO_LONG),
        ({"title": "a" * (MAX_STRING + 1)}, SCHEMA_STRING_TOO_LONG),
        ({"x-big": 2**MAX_INTEGER_BITS}, SCHEMA_INTEGER_TOO_LARGE),
        (_with_patterns(MAX_PATTERNS + 1), SCHEMA_TOO_MANY_PATTERNS),
        ({"x-big": "a" * 900, "x-more": ["a" * 900] * 80}, SCHEMA_TOO_LARGE),
    ],
    ids=[
        "objects",
        "values",
        "array",
        "string",
        "integer",
        "patterns",
        "size-past-the-lower-bound",
    ],
)
def test_the_json_text_is_written_only_for_a_schema_the_walk_passed(monkeypatch, schema, text):
    """The walk runs first: a schema it refuses is never written as JSON text, and one
    it passes is written once."""
    written: list[Any] = []
    real = json.dumps

    def _recording(value: Any, *args: Any, **kwargs: Any) -> str:
        written.append(value)
        return real(value, *args, **kwargs)

    monkeypatch.setattr(device_config.json, "dumps", _recording)
    assert published_schema_text(schema) == (None, text)
    assert written == []
    passing = {"title": MARKER}
    assert published_schema_text(passing) == (real(passing), None)
    assert written == [passing]


# --- Reading is memoized by the schema's JSON text ----------------------------------


@pytest.fixture
def checks(monkeypatch):
    """Counts the schema checks run, the costly step of a read."""
    calls: list[int] = []
    real = jsonschema.Draft202012Validator.check_schema

    def _counting(schema, **kwargs):
        calls.append(1)
        return real(schema, **kwargs)

    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", _counting)
    return calls


def _limited(length: int) -> dict:
    return {"title": MARKER, "properties": {"hostname": {"type": "string", "maxLength": length}}}


def test_a_schema_text_is_read_once(checks):
    _judge(_limited(3), {"hostname": "abc"})
    _judge(_limited(3), {"hostname": "abc"})  # an equal schema, another object
    assert len(checks) == 1
    with pytest.raises(ConfigValidationError):
        _judge(_limited(3), {"hostname": "abcd"})
    assert len(checks) == 1


def test_texts_of_the_same_length_are_read_apart(checks):
    """Two schemas whose texts are as long as each other each judge by their own."""
    assert len(json.dumps(_limited(3))) == len(json.dumps(_limited(4)))
    _judge(_limited(4), {"hostname": "abcd"})
    with pytest.raises(ConfigValidationError):
        _judge(_limited(3), {"hostname": "abcd"})
    _judge(_limited(4), {"hostname": "abcd"})
    assert len(checks) == 2


def test_a_refusal_is_read_once(checks):
    invalid = {"title": MARKER, "type": "no-such-type"}
    for _ in range(3):
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(invalid)
        assert str(exc.value) == "published schema is not a valid JSON Schema (draft 2020-12)"
        assert exc.value.__context__ is None
    assert len(checks) == 1


def test_the_memo_holds_the_most_recent_texts(checks):
    for length in range(MEMO_ENTRIES + 1):
        _judge(_limited(length + 10))
    assert len(device_config._READ_MEMO) == MEMO_ENTRIES
    assert len(checks) == MEMO_ENTRIES + 1
    _judge(_limited(MEMO_ENTRIES + 10))  # the most recent: still read
    assert len(checks) == MEMO_ENTRIES + 1
    _judge(_limited(10))  # the oldest: read again
    assert len(checks) == MEMO_ENTRIES + 2
    assert len(device_config._READ_MEMO) == MEMO_ENTRIES


def test_each_read_returns_a_schema_of_its_own():
    first = _sanitize_published_schema(_limited(3))
    first["properties"]["hostname"]["maxLength"] = 99
    assert _sanitize_published_schema(_limited(3)) == _limited(3)


# --- The schema library the copied walks were read against --------------------------


def test_the_installed_jsonschema_is_the_minor_the_copied_walks_follow():
    """`_evaluated_property_keys` and `_evaluated_item_indexes` copy jsonschema 4.26's
    private walks; `services/common/pyproject.toml` holds the library below 4.27. A
    different minor must be read against those copies before this is changed."""
    version = importlib.metadata.version("jsonschema")
    major, minor = (int(part) for part in version.split(".")[:2])
    assert (major, minor) == (4, 26), version
