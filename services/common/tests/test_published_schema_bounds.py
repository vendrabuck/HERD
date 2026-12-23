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
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import re2
from herd_common import device_config
from herd_common.device_config import (
    BUDGET_SPENT_TEXT,
    ERRORS_PAST_THE_CAP_TEXT,
    SCHEMA_ARRAY_TOO_LONG,
    SCHEMA_INTEGER_TOO_LARGE,
    SCHEMA_NUMBER_NOT_FINITE,
    SCHEMA_PATTERN_TOO_LONG,
    SCHEMA_STRING_TOO_LONG,
    SCHEMA_TOO_DEEP,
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
from herd_common.json_depth import nested_deeper_than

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
MAX_DEPTH = 64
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
    assert device_config.PUBLISHED_SCHEMA_MAX_DEPTH == MAX_DEPTH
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
    assert SCHEMA_TOO_DEEP == "published schema nests deeper than 64 levels"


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


# Every place an array other than an `enum` keyword's value sits: the keywords whose
# value is one (`type`, `required`, `examples`, the combinators, `prefixItems`), data,
# a key HERD does not know, and inside `dependencies` and `dependentRequired`.
def _array_at(where: str, items: list) -> dict:
    places = {
        "type": {"type": items},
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
    it, the schema reads); one of 257, in any of these places, is unusable before any
    other work.
    Under `allOf` and `prefixItems` the items are names, which are not schemas (each
    subschema there counts toward the object bound, so 256 of them are past it)."""
    items = [f"n{i}" for i in range(MAX_ARRAY + 1)]
    at_bound = _array_at(where, items[:MAX_ARRAY])
    assert published_schema_text(at_bound)[1] is None
    if where not in ("type", "all-of", "prefix-items"):  # names: not a valid schema there
        assert _sanitize_published_schema(at_bound) == at_bound
    _assert_refused(_array_at(where, items), SCHEMA_ARRAY_TOO_LONG)


def test_an_array_past_its_bound_is_refused_for_its_length_whatever_it_holds():
    """An `examples` list of 2,001 values is past the array bound and, with the schema
    around it, past the values bound too: the array's own bound is the one named."""
    schema = {"title": MARKER, "properties": {"vlan": {"examples": list(range(MAX_VALUES + 1))}}}
    _assert_refused(schema, SCHEMA_ARRAY_TOO_LONG)


def _values_in(value: Any) -> int:
    """The JSON values of `value`, itself included, counted the way CFG-SCHEMA-16
    states."""
    if isinstance(value, dict):
        return 1 + sum(_values_in(member) for member in value.values())
    if isinstance(value, list):
        return 1 + sum(_values_in(item) for item in value)
    return 1


# Every position where `enum` is a keyword of a schema the library can enter: the
# root, a property, a `$defs` member, a `patternProperties` member, a
# `dependentSchemas` member, the value of `items` and `not`, an item of `anyOf` and
# `prefixItems`. Each holds the list it is given; the rest of the schema is fixed.
ENUM_KEYWORD_PLACES: dict[str, Any] = {
    "root": lambda items: {"title": MARKER, "enum": items},
    "property": lambda items: {"title": MARKER, "properties": {"vlan": {"enum": items}}},
    "defs": lambda items: {
        "title": MARKER,
        "$defs": {"v": {"enum": items}},
        "properties": {"vlan": {"$ref": "#/$defs/v"}},
    },
    "pattern-properties": lambda items: {
        "title": MARKER,
        "patternProperties": {"^vl": {"enum": items}},
    },
    "dependent-schemas": lambda items: {
        "title": MARKER,
        "dependentSchemas": {"vlan": {"properties": {"vlan": {"enum": items}}}},
    },
    "items": lambda items: {"title": MARKER, "properties": {"x": {"items": {"enum": items}}}},
    "not": lambda items: {
        "title": MARKER,
        "properties": {"vlan": {"not": {"not": {"enum": items}}}},
    },
    "any-of": lambda items: {"title": MARKER, "properties": {"vlan": {"anyOf": [{"enum": items}]}}},
    "prefix-items": lambda items: {
        "title": MARKER,
        "properties": {"x": {"prefixItems": [{"enum": items}]}},
    },
}


def _largest_enum(build: Any) -> int:
    """The most items the `enum` `build` places may hold: the values bound less the
    schema's other values."""
    return MAX_VALUES - _values_in(build([]))


@pytest.mark.parametrize("where", list(ENUM_KEYWORD_PLACES))
def test_an_enum_keyword_holds_up_to_the_values_bound(where):
    """The value of an `enum` keyword is held by the values bound, not the array
    bound: one of 257 items and one of the most the values bound leaves read whole,
    and one item more is unusable with the values bound's text."""
    build = ENUM_KEYWORD_PLACES[where]
    largest = _largest_enum(build)
    assert largest > 1_900
    items = [f"v{i}" for i in range(largest + 1)]
    for count in (MAX_ARRAY + 1, largest):
        schema = build(items[:count])
        assert published_schema_text(schema)[1] is None
        assert _sanitize_published_schema(schema) == schema
    _assert_refused(build(items), SCHEMA_TOO_MANY_VALUES)


def test_an_enum_of_the_most_items_judges_its_config():
    """An `enum` of the most items the values bound leaves judges a config with the
    published schema: its last item is taken, a value outside it refused."""
    build = ENUM_KEYWORD_PLACES["property"]
    largest = _largest_enum(build)
    schema = build([*range(largest - 1), "last"])
    _judge(schema, {"vlan": "last"})
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {"vlan": "not-there"})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at vlan: "
        "must be one of the values the schema allows"
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda items: {"title": MARKER, "enum": [items]},
        lambda items: {"title": MARKER, "enum": ["a", {"nested": items}]},
        lambda items: {"title": MARKER, "properties": {"vlan": {"enum": [1, [items]]}}},
    ],
    ids=["a-list-item", "a-list-in-an-object-item", "a-list-two-levels-down"],
)
def test_an_array_inside_an_enum_value_keeps_the_array_bound(build):
    items = [f"n{i}" for i in range(MAX_ARRAY + 1)]
    schema = build(items[:MAX_ARRAY])
    assert published_schema_text(schema)[1] is None
    assert _sanitize_published_schema(schema) == schema
    _assert_refused(build(items), SCHEMA_ARRAY_TOO_LONG)


# An `enum` key where it is data, not a keyword of a schema the library can enter by
# position: a property NAMED `enum`, a key of a `const`, `default`, or `examples`
# value, of an `enum` item, of an object under a key HERD does not know, and of a
# `dependencies` member, which the judgment never enters.
ENUM_DATA_PLACES: dict[str, Any] = {
    "property-named-enum": lambda items: {"title": MARKER, "properties": {"enum": items}},
    "const": lambda items: {"title": MARKER, "properties": {"vlan": {"const": {"enum": items}}}},
    "default": lambda items: {"title": MARKER, "default": {"enum": items}},
    "examples": lambda items: {"title": MARKER, "examples": [{"enum": items}]},
    "enum-item": lambda items: {"title": MARKER, "enum": [{"enum": items}]},
    "unknown-key": lambda items: {"title": MARKER, "x-defs": {"v": {"enum": items}}},
    "dependencies": lambda items: {"title": MARKER, "dependencies": {"vlan": {"enum": items}}},
}


@pytest.mark.parametrize("where", list(ENUM_DATA_PLACES))
def test_an_enum_key_that_is_data_keeps_the_array_bound(where):
    build = ENUM_DATA_PLACES[where]
    items = [f"n{i}" for i in range(MAX_ARRAY + 1)]
    assert published_schema_text(build(items[:MAX_ARRAY]))[1] is None
    _assert_refused(build(items), SCHEMA_ARRAY_TOO_LONG)


# Every place a `true` or `false` is a subschema the schema check reads: the value of
# a keyword holding one subschema, an item of a keyword holding a list of them, and a
# member value of a keyword holding a map of them (`dependencies` included). Each
# builder holds BOOLEANS of them.
BOOLEANS = 50
BOOLEAN_SUBSCHEMA_PLACES = {
    "not": lambda: {"allOf": [{"not": True} for _ in range(BOOLEANS)]},
    "items": lambda: {"allOf": [{"items": False} for _ in range(BOOLEANS)]},
    "additional-properties": lambda: {
        "allOf": [{"additionalProperties": False} for _ in range(BOOLEANS)]
    },
    "any-of": lambda: {"anyOf": [True] * BOOLEANS},
    "prefix-items": lambda: {"prefixItems": [True] * BOOLEANS},
    "defs": lambda: {"$defs": {f"d{i}": True for i in range(BOOLEANS)}},
    "properties": lambda: {"properties": {f"p{i}": False for i in range(BOOLEANS)}},
    "pattern-properties": lambda: {"patternProperties": {f"^p{i}": True for i in range(BOOLEANS)}},
    "dependent-schemas": lambda: {"dependentSchemas": {f"p{i}": True for i in range(BOOLEANS)}},
    "dependencies": lambda: {"dependencies": {f"p{i}": True for i in range(BOOLEANS)}},
}


def _dicts_in(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + sum(_dicts_in(member) for member in value.values())
    if isinstance(value, list):
        return sum(_dicts_in(item) for item in value)
    return 0


def _objects_and_booleans(where: str, total: int) -> dict:
    """A schema whose objects and `true`/`false` subschemas come to `total`: BOOLEANS
    of them placed by `where`, and empty objects under a key HERD does not know for
    the rest."""
    schema = {"title": MARKER, "properties": {"vlan": BOOLEAN_SUBSCHEMA_PLACES[where]()}}
    schema["x-objects"] = []
    schema["x-objects"] = [{} for _ in range(total - _dicts_in(schema) - BOOLEANS)]
    return schema


@pytest.mark.parametrize("where", list(BOOLEAN_SUBSCHEMA_PLACES))
def test_a_boolean_subschema_counts_as_an_object(where):
    """A `true` or `false` where a subschema sits counts toward the object bound as
    an object does: 200 read, 201 are unusable with the object bound's text."""
    at_bound = _objects_and_booleans(where, MAX_OBJECTS)
    assert published_schema_text(at_bound)[1] is None
    _sanitize_published_schema(at_bound)
    _assert_refused(_objects_and_booleans(where, MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS)


def test_a_boolean_that_is_data_is_not_a_subschema():
    """`true` and `false` as data (a `const`, an `enum` item, a `default`, an
    `examples` item, an `x-` key's value) count as values only: with 197 objects
    besides, a schema holding 200 of them reads."""
    schema = {
        "title": MARKER,
        "properties": {
            "vlan": {
                "const": True,
                "default": False,
                "enum": [True, False] * 49,
                "examples": [True] * 98,
                "x-flag": True,
            }
        },
        "x-objects": [{} for _ in range(MAX_OBJECTS - 3)],
    }
    assert published_schema_text(schema)[1] is None
    _sanitize_published_schema(schema)


# Every keyword holding a map of subschemas, as the schema check reads them. A list is
# a member value the meta-schema takes only under `dependencies` (as an array of
# strings); under the others it refuses one.
SUBSCHEMA_MAPS = ["$defs", "definitions", "dependentSchemas", "patternProperties"]
SUBSCHEMA_MAPS += ["properties", "dependencies"]
NOT_A_VALID_SCHEMA = "published schema is not a valid JSON Schema (draft 2020-12)"


def _lists_booleans_and_objects(where: str, total: int) -> dict:
    """A schema whose objects, `true`/`false` subschemas, and lists sitting where a
    member of a subschema map sits come to `total`: under `where`, 30 lists, 15
    booleans, and 15 empty objects (60 names, inside the pattern bound when they are
    `patternProperties` keys); empty objects under a key HERD does not know for the
    rest."""
    members: dict[str, Any] = {}
    for i in range(60):
        name = f"^m{i}$" if where == "patternProperties" else f"m{i}"
        members[name] = ["vlan"] if i < 30 else (i % 2 == 0) if i < 45 else {}
    schema = {"title": MARKER, "properties": {"vlan": {where: members}}}
    schema["x-objects"] = []
    schema["x-objects"] = [{} for _ in range(total - _objects_and_boolean_subschemas(schema))]
    assert _objects_and_boolean_subschemas(schema) == total
    return schema


@pytest.mark.parametrize("where", SUBSCHEMA_MAPS)
def test_a_list_where_a_subschema_map_member_sits_counts_as_an_object(where):
    """A list where a member of a subschema map sits counts toward the object bound
    as an object does, with the objects and booleans: 200 are within the bound and 201
    are unusable with the object bound's text. Within the bound the read answers as
    before: a schema holding lists of strings under `dependencies` reads, and one
    holding a list under another map is not a valid schema."""
    at_bound = _lists_booleans_and_objects(where, MAX_OBJECTS)
    assert published_schema_text(at_bound)[1] is None
    if where == "dependencies":
        _sanitize_published_schema(at_bound)
    else:
        with pytest.raises(PublishedSchemaError) as exc:
            _sanitize_published_schema(at_bound)
        assert str(exc.value) == NOT_A_VALID_SCHEMA
    _assert_refused(_lists_booleans_and_objects(where, MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS)


def test_a_list_anywhere_else_counts_as_values_only():
    """A list that does not sit where a subschema sits (`required`, `type`, an `enum`,
    an `examples`, `allOf` itself, a member of `dependentRequired`, a `const` value, a
    list under a key HERD does not know) counts as values only: with 200 objects
    besides, a schema holding 40 of them reads."""
    schema = {
        "title": MARKER,
        "properties": {
            "vlan": {
                "type": ["integer", "null"],
                "enum": [1, 2],
                "examples": [1],
                "const": [1],
                "allOf": [{"type": "integer"}],
                "dependentRequired": {f"d{i}": ["vlan"] for i in range(32)},
                "x-list": [1],
            }
        },
        "required": ["vlan"],
    }
    schema["x-objects"] = []
    schema["x-objects"] = [{} for _ in range(MAX_OBJECTS - _dicts_in(schema))]
    assert _dicts_in(schema) == MAX_OBJECTS
    assert published_schema_text(schema)[1] is None
    _sanitize_published_schema(schema)


def test_lists_under_dependencies_below_deep_nesting_count_toward_the_object_bound():
    """61 levels of `not` over a `dependencies` of 1,937 empty lists: within every other
    bound, and past the object bound counted as CFG-SCHEMA-16 states, so it is unusable
    with that bound's text before any other work."""
    schema: dict[str, Any] = {"dependencies": {f"{i:x}": [] for i in range(1937)}}
    for _ in range(61):
        schema = {"not": schema}
    assert not nested_deeper_than(schema, MAX_DEPTH)
    assert len(json.dumps(schema)) <= MAX_BYTES
    _assert_refused(schema, SCHEMA_TOO_MANY_OBJECTS)


# --- The object count reads positions, not key names ----------------------------------

# Built from the module's own tables, so a keyword added to one is covered here.
VALUE_KEYWORDS = sorted(device_config._SUBSCHEMA_VALUE_KEYWORDS)
LIST_KEYWORDS = sorted(device_config._SUBSCHEMA_LIST_KEYWORDS)
MAP_KEYWORDS = sorted(device_config._CHECKED_SUBSCHEMA_MAP_KEYWORDS)
SUBSCHEMA_KEYWORDS = VALUE_KEYWORDS + LIST_KEYWORDS + MAP_KEYWORDS


def _under(keyword: str, *values: Any) -> dict:
    """An object holding `values` where `keyword` holds subschemas (one of them, for a
    keyword whose value is one subschema)."""
    if keyword in VALUE_KEYWORDS:
        (value,) = values
        return {keyword: value}
    if keyword in LIST_KEYWORDS:
        return {keyword: list(values)}
    return {keyword: {f"m{i}": value for i, value in enumerate(values)}}


# Every place whose value is data to the schema check, whatever its keys are named.
DATA_PLACES: dict[str, Callable[[Any], dict]] = {
    "const": lambda data: {"const": data},
    "default": lambda data: {"default": data},
    "examples-item": lambda data: {"examples": [data]},
    "enum-item": lambda data: {"enum": [data]},
    "x-key": lambda data: {"x-data": data},
    "unknown-key": lambda data: {"noSuchKeyword": data},
}


def _filled(schema: dict, counted: int, total: int) -> dict:
    """`schema`, which counts `counted` toward the object bound, with empty objects under
    a key HERD does not know until it counts `total`."""
    return {**schema, "x-objects": [{} for _ in range(total - counted)]}


def _assert_counts(schema: dict, counted: int) -> None:
    """The walk counts `schema` as exactly `counted`: filled to 200 it is within the
    bounds, and filled to 201 it is past the object bound."""
    assert published_schema_text(_filled(schema, counted, MAX_OBJECTS))[1] is None
    past = published_schema_text(_filled(schema, counted, MAX_OBJECTS + 1))
    assert past == (None, SCHEMA_TOO_MANY_OBJECTS)


@pytest.mark.parametrize("keyword", SUBSCHEMA_KEYWORDS)
@pytest.mark.parametrize("where", list(DATA_PLACES))
def test_data_under_a_subschema_keywords_name_counts_as_values_only(where, keyword):
    """Inside data a key named after a subschema keyword is a key like any other: the
    booleans and lists under it add nothing, so a schema of exactly 200 objects holding
    them reads whole, and one object more is unusable."""
    rows = [[True], [False], [["vlan"]]]
    if keyword not in VALUE_KEYWORDS:
        rows = [[True, False, ["vlan"], []]]
    data = {"held": [_under(keyword, *row) for row in rows]}
    schema = {"title": MARKER, "properties": {"vlan": DATA_PLACES[where](data)}}
    _assert_counts(schema, _dicts_in(schema))
    at_bound = _filled(schema, _dicts_in(schema), MAX_OBJECTS)
    assert _sanitize_published_schema(at_bound) == at_bound


@pytest.mark.parametrize("holder", [None, *SUBSCHEMA_KEYWORDS])
@pytest.mark.parametrize("value", [True, False, [], ["vlan"]], ids=["true", "false", "[]", "[s]"])
def test_a_boolean_or_a_list_counts_at_every_place_the_check_reads(holder, value):
    """At every place a subschema sits, in the root and in a subschema at every such
    place, one `true`, `false`, or list takes a schema of 200 to 201."""
    for keyword in SUBSCHEMA_KEYWORDS:
        inner = _under(keyword, value)
        schema = {"title": MARKER, **(inner if holder is None else _under(holder, inner))}
        _assert_counts(schema, _dicts_in(schema) + 1)


def test_the_places_that_count_are_the_ones_the_schema_check_enters():
    """The count and the library agree on what is read as a schema: an object that is
    not a valid schema is refused by the check at every place above, and taken where it
    is data."""
    invalid = {"type": "no-such-type"}
    for keyword in SUBSCHEMA_KEYWORDS:
        inner = _under(keyword, invalid)
        for schema in (inner, *(_under(holder, inner) for holder in SUBSCHEMA_KEYWORDS)):
            answer = device_config._read_published_uncached(json.dumps(schema))
            assert answer == (None, NOT_A_VALID_SCHEMA), schema
        for place in DATA_PLACES.values():
            text = json.dumps(place(inner))
            assert device_config._read_published_uncached(text) == (text, None)


@pytest.mark.parametrize("keyword", LIST_KEYWORDS)
def test_a_tuple_of_subschemas_counts_as_the_list_its_json_text_holds(keyword):
    """`json.dumps` writes a tuple as a list, so the check reads its items as schemas."""
    _assert_counts({"title": MARKER, keyword: (True, False, ("vlan",), {})}, 5)


def _generated(draw: random.Random, depth: int) -> Any:
    """A small JSON value whose objects hold subschema keywords and keys that hold data,
    a keyword's value being mostly, not always, of the kind the keyword takes."""
    kinds = ["bool", "bool", "scalar", "list"] + ["object"] * 6
    kind = draw.choice(kinds) if depth else draw.choice(["bool", "scalar", "empty"])
    if kind == "bool":
        return draw.random() < 0.5
    if kind == "scalar":
        return draw.choice([0, 7, "vlan", None])
    if kind == "empty":
        return draw.choice([[], {}])
    if kind == "list":
        return [_generated(draw, depth - 1) for _ in range(draw.randint(0, 3))]
    data_keys = ["const", "default", "examples", "enum", "x-data", "noSuchKeyword"]
    data_keys += ["dependentRequired", "required", "title"]
    out: dict[str, Any] = {}
    for _ in range(draw.randint(0, 3)):
        key = draw.choice(data_keys if draw.random() < 0.3 else SUBSCHEMA_KEYWORDS)
        members = [_generated(draw, depth - 1) for _ in range(draw.randint(1, 3))]
        if key in data_keys or key in VALUE_KEYWORDS or draw.random() < 0.1:
            out[key] = members[0]
        else:
            out.update(_under(key, *members))
    return out


def test_the_count_equals_a_plain_recursion_over_generated_schemas():
    """2,000 generated schemas, seeds 0 to 1999, one each: the walk's count is the plain
    recursion's, on both sides of the bound. The generator draws its keywords from the
    module's tables, so a keyword missing from a table is not seen here: the tables are
    pinned independently in `test_published_schema_budget.py`, by
    `test_the_places_the_check_reads_are_the_meta_schemas_own` (every table) and
    `test_the_subschema_keywords_are_the_ones_referencing_walks` (all but
    `dependencies`)."""
    added = data_only = 0
    for seed in range(2000):
        draw = random.Random(seed)
        schema = {"title": MARKER}
        for _ in range(3):
            member = _generated(draw, 4)
            schema.update(member if isinstance(member, dict) else {})
        counted = _objects_and_boolean_subschemas(schema)
        assert counted <= MAX_OBJECTS, seed
        for total, problem in ((MAX_OBJECTS, None), (MAX_OBJECTS + 1, SCHEMA_TOO_MANY_OBJECTS)):
            answer = published_schema_text(_filled(schema, counted, total))[1]
            assert answer == problem, (seed, total, schema)
        added += counted > _dicts_in(schema)
        data_only += _objects_and_boolean_subschemas({"const": schema}) < counted + 1
    # The generator is not vacuous: most schemas hold a boolean or a list that counts,
    # and the same schemas as data count their objects alone.
    assert added > 1000
    assert data_only == added


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ({k: [True] * MAX_ARRAY for k in ("allOf", "anyOf", "prefixItems")}, BUDGET_SPENT_TEXT),
        ({"not": {"anyOf": [False] * MAX_ARRAY}}, ERRORS_PAST_THE_CAP_TEXT),
    ],
    ids=["true", "false"],
)
def test_booleans_a_ref_makes_subschemas_are_held_by_the_judgments_bounds(data, problem):
    """A `$ref` that lands on data makes it a schema for the judgment, not for the
    check, so the booleans in it do not count toward the object bound. The judgment
    counts its steps and its errors there as anywhere: a schema of a few objects with
    more than 200 such booleans judges a small config, and cannot judge one that costs
    more than the step budget or the cap on errors."""
    schema = {
        "title": MARKER,
        "x-data": data,
        "additionalProperties": {"$ref": "#/x-data"},
    }
    _assert_counts(schema, _dicts_in(schema))
    _judge(schema, {"vlan": 1})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {f"k{i}": 1 for i in range(1000)})
    assert str(exc.value) == problem


@pytest.mark.parametrize("target", [True, False, [], [{}]], ids=["true", "false", "[]", "[{}]"])
def test_a_ref_to_a_boolean_or_a_list_in_data(target):
    """A `$ref` to `true` takes every config, one to `false` refuses it, and one to a
    list leaves the schema unable to judge the config; none of them counts."""
    schema = {"title": MARKER, "x-data": target, "$ref": "#/x-data"}
    _assert_counts(schema, _dicts_in(schema))
    if target is True:
        _judge(schema)
        return
    with pytest.raises(ConfigValidationError if target is False else PublishedSchemaError) as exc:
        _judge(schema)
    if target is not False:
        text = "published schema could not judge the config (AttributeError)"
        assert str(exc.value) == text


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


def _objects_and_boolean_subschemas(value: Any, read_as_schema: bool = True) -> int:
    """The objects of `value`, and the `true`, `false`, and lists in it the schema check
    reads as schemas, counted the way CFG-SCHEMA-16 states: a plain recursion with its
    own copy of the keywords, against which the walk's count is held."""
    one = {"not", "items", "additionalProperties", "contains", "if", "then", "else"}
    one |= {"propertyNames", "unevaluatedItems", "unevaluatedProperties", "contentSchema"}
    listed = {"allOf", "anyOf", "oneOf", "prefixItems"}
    mapped = {"$defs", "definitions", "dependentSchemas", "patternProperties", "properties"}
    mapped |= {"dependencies"}
    count = _objects_and_boolean_subschemas
    if isinstance(value, list):
        return read_as_schema + sum(count(item, False) for item in value)
    if isinstance(value, bool):
        return int(read_as_schema)
    if not isinstance(value, dict):
        return 0
    total = 1
    for key, member in value.items():
        if read_as_schema and key in one:
            total += count(member, True)
        elif read_as_schema and key in listed and isinstance(member, list):
            total += sum(count(item, True) for item in member)
        elif read_as_schema and key in mapped and isinstance(member, dict):
            total += 1 + sum(count(each, True) for each in member.values())
        else:
            total += count(member, False)
    return total


def test_the_real_schemas_are_far_inside_every_bound():
    """The registry's schemas and the FRR driver's (read from its source in the budget
    tests) are inside every bound with room; this pins the room the spec states for the
    registry's largest, and the array bound's room: more than eight times the longest
    array of any of them (an `enum` is held by the values bound instead)."""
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
    assert longest * 8 < MAX_ARRAY
    # Objects and `false` subschemas together: 6 for the FRR driver's, 27 at most for
    # the registry's (Layer 3).
    counted = [_objects_and_boolean_subschemas(schema) for schema in schemas]
    assert counted == [6, 7, 8, 27]
    assert max(counted) * 7 < MAX_OBJECTS


def _nested(levels: int, kind: str) -> dict:
    """A schema whose objects and arrays nest exactly `levels` levels, the schema
    itself level 1: a chain of `if` subschemas, of objects under a key HERD does not
    know, or of arrays inside an `examples` value."""
    if kind == "subschemas":
        node: Any = {}
        for _ in range(levels - 1):
            node = {"if": node}
        return {"title": MARKER, **node} if levels > 1 else {"title": MARKER}
    if kind == "objects":
        node = {}
        for _ in range(levels - 2):
            node = {"a": node}
        return {"title": MARKER, "x-deep": node}
    node = []
    for _ in range(levels - 3):
        node = [node]
    return {"title": MARKER, "examples": [node]}


@pytest.mark.parametrize("kind", ["subschemas", "objects", "arrays"])
def test_a_schema_nested_to_the_bound_reads_and_one_level_more_is_unusable(kind):
    """Objects and arrays both count as levels, wherever they sit, the schema itself
    level 1, as execution's capture counts them (CFG-SCHEMA-14); a string or a number
    inside the deepest level adds none."""
    assert not nested_deeper_than(_nested(MAX_DEPTH, kind), MAX_DEPTH)
    assert nested_deeper_than(_nested(MAX_DEPTH + 1, kind), MAX_DEPTH)
    _judge(_nested(MAX_DEPTH, kind))
    _assert_refused(_nested(MAX_DEPTH + 1, kind), SCHEMA_TOO_DEEP)


def test_the_nesting_bound_counts_containers_only():
    """A value at level 65 that is a string, a number, a boolean, or null is inside the
    bound; an empty object or array there is past it."""
    for leaf in ("a", 1, 1.5, True, None):
        schema = _nested(MAX_DEPTH, "objects")
        node = schema["x-deep"]
        while node:
            node = node["a"]
        node["a"] = leaf
        _judge(schema)
    for leaf in ({}, []):
        schema = _nested(MAX_DEPTH, "objects")
        node = schema["x-deep"]
        while node:
            node = node["a"]
        node["a"] = leaf
        _assert_refused(schema, SCHEMA_TOO_DEEP)


# --- Bounds first, before any other work ----------------------------------------------


@pytest.fixture
def nothing_else_runs(monkeypatch):
    """The cleaning, RE2's compile, and the schema check raise if anything calls
    them."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("work was done on a schema past a bound")

    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", _forbidden)
    monkeypatch.setattr(re2, "compile", _forbidden)
    monkeypatch.setattr(device_config, "_RE2_PATTERN_CLASS", _forbidden)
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
        (_nested(MAX_DEPTH + 1, "subschemas"), SCHEMA_TOO_DEEP),
    ],
    ids=["size", "objects", "values", "array", "pattern-length", "patterns", "depth"],
)
def test_a_schema_past_a_bound_is_refused_before_any_other_work(nothing_else_runs, schema, text):
    _assert_refused(schema, text)


@pytest.mark.parametrize(
    ("schema", "text"),
    [
        (_with_objects(MAX_OBJECTS + 1), SCHEMA_TOO_MANY_OBJECTS),
        (_with_values(MAX_VALUES + 1), SCHEMA_TOO_MANY_VALUES),
        (_array_at("examples", [0] * (MAX_ARRAY + 1)), SCHEMA_ARRAY_TOO_LONG),
        ({"title": "a" * (MAX_STRING + 1)}, SCHEMA_STRING_TOO_LONG),
        ({"x-big": 2**MAX_INTEGER_BITS}, SCHEMA_INTEGER_TOO_LARGE),
        (_with_patterns(MAX_PATTERNS + 1), SCHEMA_TOO_MANY_PATTERNS),
        ({"x-big": "a" * 900, "x-more": ["a" * 900] * 80}, SCHEMA_TOO_LARGE),
        (_nested(MAX_DEPTH + 1, "arrays"), SCHEMA_TOO_DEEP),
    ],
    ids=[
        "objects",
        "values",
        "array",
        "string",
        "integer",
        "patterns",
        "size-past-the-lower-bound",
        "depth",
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
    """Counts the schema checks run."""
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


def test_the_installed_google_re2_is_the_minor_herd_reads_its_pattern_class_from():
    """`herd_common.device_config` compiles with google-re2's `_Regexp`, outside its
    public API; `services/common/pyproject.toml` holds the library below 1.2. A new
    minor must be checked for that class before this is changed."""
    version = importlib.metadata.version("google-re2")
    major, minor = (int(part) for part in version.split(".")[:2])
    assert (major, minor) == (1, 1), version


def test_a_google_re2_without_its_pattern_class_fails_at_import(monkeypatch):
    """The pattern class is read when `herd_common.device_config` is imported, so a
    google-re2 without it fails there, not as a schema outside the supported syntax.
    A copy of the module is executed under another name; the module in use is left as
    it is."""
    monkeypatch.delattr(re2, "_Regexp")
    spec = importlib.util.spec_from_file_location(
        "device_config_import_check", device_config.__file__
    )
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(AttributeError, match="_Regexp"):
        spec.loader.exec_module(module)


def test_the_installed_jsonschema_is_the_minor_the_copied_walks_follow():
    """`_evaluated_property_keys` and `_evaluated_item_indexes` copy jsonschema 4.26's
    private walks; `services/common/pyproject.toml` holds the library below 4.27. A
    different minor must be read against those copies before this is changed."""
    version = importlib.metadata.version("jsonschema")
    major, minor = (int(part) for part in version.split(".")[:2])
    assert (major, minor) == (4, 26), version
