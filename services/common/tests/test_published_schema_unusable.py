"""A published schema the schema library cannot judge with is an unusable published
schema (CFG-SCHEMA-5, issue #1923).

`validate_device_config_with_schema` either judges a config against a driver's
published schema or raises `PublishedSchemaError`, which both callers (inventory's
config-version writes and execution's `configure`) read as "fall back to the
registry". Before issue #1923 a cyclic `$ref` made the library raise
`RecursionError`, and a `$ref` it could not follow raised the library's own error
classes; neither is a `PublishedSchemaError`, so inventory answered 500 and every
execution `configure` on that driver ended `FAILED` with `execution failed:
<ClassName>`.

The one exception kept: a config nested deeper than the 63-level bound every route
holds a config to (`JSON_OBJECT_MAX_DEPTH`) can itself take the library past the
interpreter's recursion limit, and that `RecursionError` is raised as it was. Only a
retry, which hands back arguments stored before that bound, can bring such a config
here.

Every message is fixed text: nothing the driver wrote (a `$ref`, a pattern, a title)
reaches it, and no error carries a cause or a context, so a logged traceback cannot
print the library's own message, which quotes the schema.
"""

from __future__ import annotations

import urllib.request
from typing import Any

import pytest
from herd_common.device_config import (
    ConfigValidationError,
    PublishedSchemaError,
    validate_device_config_with_schema,
)

# Written into every hostile schema: no message may carry it.
MARKER = "drv-marker-5c1e"

# The bound as a number, not read from the module, so a change of it fails here.
BOUND = 63

COULD_NOT_JUDGE = "published schema could not judge the config ({})"


def _titled(schema: dict) -> dict:
    return {"title": MARKER, **schema}


# The three shapes of the issue, each only two or three levels deep.
CYCLES = {
    "ref-to-root": {"$ref": "#"},
    "allof-ref-to-root": {"allOf": [{"$ref": "#"}]},
    "defs-a-to-b-to-a": {
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
        "$ref": "#/$defs/a",
    },
}


def _chain(hops: int) -> dict:
    """A $ref chain of `hops` hops through `$defs`, with no cycle, three levels deep."""
    defs = {f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(hops)}
    defs[f"d{hops}"] = {"type": "object"}
    return {"$defs": defs, "$ref": "#/$defs/d0"}


# Every other shape that keeps the library recursing on the same part of the config.
RECURSING = {
    "empty-ref": {"$ref": ""},
    "not-ref-to-root": {"not": {"$ref": "#"}},
    "anyof-ref-to-root": {"anyOf": [{"$ref": "#"}]},
    "oneof-ref-to-root": {"oneOf": [{"$ref": "#"}]},
    "if-ref-to-root": {"if": {"$ref": "#"}},
    "then-ref-to-root": {"if": {"type": "object"}, "then": {"$ref": "#"}},
    "else-ref-to-root": {"if": {"type": "string"}, "else": {"$ref": "#"}},
    "dependentschemas-ref-to-root": {"dependentSchemas": {"hostname": {"$ref": "#"}}},
    "cycle-below-a-property": {
        "properties": {"hostname": {"$ref": "#/$defs/s"}},
        "$defs": {"s": {"anyOf": [{"type": "object"}, {"$ref": "#/$defs/s"}]}},
    },
    "acyclic-chain-of-2000-hops": _chain(2000),
}


def _nested(levels: int) -> dict:
    """A config `levels` levels deep, itself level 1: {"a": {"a": ... {}}}."""
    config: dict = {}
    for _ in range(levels - 1):
        config = {"a": config}
    return config


def _judge(schema: dict, config: dict[str, Any] | None = None) -> None:
    validate_device_config_with_schema(
        "Management",
        {"hostname": "r1"} if config is None else config,
        schema=schema,
        role="r1",
    )


def _assert_fixed(exc: pytest.ExceptionInfo, text: str) -> None:
    assert str(exc.value) == text
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert MARKER not in str(exc.value)


@pytest.mark.parametrize("schema", list(CYCLES.values()), ids=list(CYCLES))
def test_a_cyclic_published_schema_is_unusable(schema):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_titled(schema))
    _assert_fixed(exc, "published schema could not judge the config (RecursionError)")


@pytest.mark.parametrize("schema", list(RECURSING.values()), ids=list(RECURSING))
def test_every_other_schema_that_recurses_without_the_config_is_unusable(schema):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_titled(schema))
    _assert_fixed(exc, "published schema could not judge the config (RecursionError)")


def test_an_acyclic_chain_the_library_can_follow_is_judged():
    """A long chain is not refused for being long: 300 hops still judge, both ways."""
    schema = _chain(300)
    _judge(schema, {"hostname": "r1"})
    schema["$defs"]["d300"] = {"type": "object", "additionalProperties": False}
    with pytest.raises(ConfigValidationError) as exc:
        _judge(schema, {"hostname": "r1"})
    assert str(exc.value) == (
        "device 'r1': config failed schema validation at the top level: "
        "does not allow the field 'hostname'"
    )


SELF_REFERENCE = {
    "type": "object",
    "properties": {"a": {"$ref": "#"}},
    "additionalProperties": False,
}


def test_a_self_reference_under_properties_still_judges_both_ways():
    _judge(SELF_REFERENCE, {"a": {"a": {"a": {}}}})
    with pytest.raises(ConfigValidationError) as exc:
        _judge(SELF_REFERENCE, {"a": {"a": {"b": 1}}})
    assert str(exc.value) == (
        "device 'r1': config failed schema validation at a.a: does not allow the field 'b'"
    )


def test_a_self_reference_judges_a_config_at_the_bound():
    _judge(SELF_REFERENCE, _nested(BOUND))


def test_a_config_past_the_bound_keeps_its_recursion_error_against_a_healthy_schema():
    """The recursion is the config's, not the schema's: it is raised as it was, never
    turned into a fallback to the registry."""
    with pytest.raises(RecursionError):
        _judge(SELF_REFERENCE, _nested(2000))


def test_the_bound_decides_whose_recursion_it_is_on_both_sides():
    """A cyclic schema recurses on any config: at the bound that is the schema's fault,
    one level past it the config is past every route's bound and keeps today's
    RecursionError."""
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(CYCLES["ref-to-root"], _nested(BOUND))
    _assert_fixed(exc, "published schema could not judge the config (RecursionError)")
    with pytest.raises(RecursionError):
        _judge(CYCLES["ref-to-root"], _nested(BOUND + 1))


# A $ref the library cannot follow, or one that lands on something that is not a
# schema: the library raises its own classes, each read as an unusable schema. The
# class name is the only thing of the failure the message keeps.
UNFOLLOWABLE = {
    "missing-pointer": ({"$ref": "#/$defs/missing"}, "_WrappedReferencingError"),
    "missing-pointer-below-a-property": (
        {"properties": {"hostname": {"$ref": "#/$defs/missing"}}},
        "_WrappedReferencingError",
    ),
    "anchor-that-was-stripped": (
        {"$defs": {"x": {"$anchor": "here"}}, "$ref": "#here"},
        "_WrappedReferencingError",
    ),
    "fragment-that-reads-like-a-url": (
        {"$ref": "#http://example.invalid/"},
        "_WrappedReferencingError",
    ),
    "pointer-with-a-bad-escape": ({"$ref": "#/a~2"}, "_WrappedReferencingError"),
    "pointer-into-a-list-by-name": ({"allOf": [{}], "$ref": "#/allOf/x"}, "ValueError"),
    "pointer-to-a-list": ({"required": ["hostname"], "$ref": "#/required"}, "AttributeError"),
    "pointer-to-a-number": ({"minimum": 1, "$ref": "#/minimum"}, "TypeError"),
    "pointer-to-a-string": ({"$ref": "#/title"}, "AttributeError"),
    "pointer-to-null": ({"default": None, "$ref": "#/default"}, "TypeError"),
    "dependentschemas-to-a-number": (
        {"minProperties": 0, "dependentSchemas": {"hostname": {"$ref": "#/minProperties"}}},
        "TypeError",
    ),
}


@pytest.mark.parametrize(
    ("schema", "class_name"), list(UNFOLLOWABLE.values()), ids=list(UNFOLLOWABLE)
)
def test_a_ref_the_library_cannot_follow_is_unusable(schema, class_name):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_titled(schema))
    _assert_fixed(exc, COULD_NOT_JUDGE.format(class_name))


def test_a_number_the_library_cannot_divide_is_an_unusable_schema():
    """`multipleOf` 0.1 against an integer too large for a float: the library's own
    OverflowError, read as a schema that cannot judge this config."""
    schema = _titled({"properties": {"vlan": {"multipleOf": 0.1}}})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 10**400})
    _assert_fixed(exc, COULD_NOT_JUDGE.format("OverflowError"))


def test_a_pointer_to_a_boolean_schema_is_followed():
    schema = {"$defs": {"no": False}, "properties": {"hostname": {"$ref": "#/$defs/no"}}}
    _judge(schema, {"vlan": 1})
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"hostname": "r1"})


def test_a_schema_too_deep_to_read_is_unusable():
    """Cleaning walks the schema recursively; a schema nested past the interpreter's
    limit cannot be cleaned, which is the schema's fault whatever the config."""
    schema: dict = {"title": MARKER}
    for _ in range(5000):
        schema = {"not": schema}
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, "published schema could not be read (RecursionError)")


REMOTE_REFS = [
    "http://169.254.169.254/latest/meta-data/",
    "https://example.invalid/schema.json",
    "file:///etc/hostname",
    "//example.invalid/schema.json",
    "schema.json",
    "urn:example:schema",
]


@pytest.mark.parametrize("ref", REMOTE_REFS)
def test_a_remote_ref_is_refused_with_fixed_text_and_nothing_is_fetched(ref, monkeypatch):
    fetched: list = []

    def _no_fetch(*args, **kwargs):
        fetched.append(args)
        raise AssertionError("a published schema must never cause a fetch")

    monkeypatch.setattr(urllib.request, "urlopen", _no_fetch)
    schema = _titled({"properties": {"hostname": {"$ref": ref}}})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, "published schema uses a non-local $ref; remote references are forbidden")
    assert ref not in str(exc.value)
    assert fetched == []


@pytest.mark.parametrize("schema", list(CYCLES.values()), ids=list(CYCLES))
def test_judging_a_local_ref_fetches_nothing(schema, monkeypatch):
    fetched: list = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    with pytest.raises(PublishedSchemaError):
        _judge(schema)
    assert fetched == []


@pytest.mark.parametrize(
    "schema",
    [
        {"properties": {"hostname": {"type": "string", "pattern": f"({MARKER}"}}},
        {"patternProperties": {f"({MARKER}": {}}},
        {"type": f"{MARKER}"},
    ],
    ids=["invalid-pattern", "invalid-pattern-property", "unknown-type"],
)
def test_an_invalid_schema_is_refused_with_fixed_text(schema):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, "published schema is not a valid JSON Schema (draft 2020-12)")


def test_an_unknown_dialect_is_stripped_and_the_schema_judges():
    schema = {"$schema": "https://example.invalid/unknown-dialect", "type": "object"}
    _judge(schema)
    schema["additionalProperties"] = False
    with pytest.raises(ConfigValidationError):
        _judge(schema)


@pytest.mark.parametrize("schema", [[MARKER], True, MARKER, 5], ids=["list", "true", "str", "int"])
def test_a_schema_that_is_not_an_object_is_refused_with_fixed_text(schema):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, "published schema is not a JSON object")
