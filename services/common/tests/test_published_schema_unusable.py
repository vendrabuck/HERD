"""A published schema the schema library cannot judge with is an unusable published
schema (CFG-SCHEMA-5, issue #1923).

`validate_device_config_with_schema` either judges a config against a driver's
published schema or raises `PublishedSchemaError`, which both callers (inventory's
config-version writes and execution's `configure`) read as "fall back to the
registry". Before issue #1923 a cyclic `$ref` made the library raise
`RecursionError`, a `$ref` it could not follow raised the library's own error
classes, and a `pattern` whose repetition count is past the regex engine's limit made
the schema check raise `OverflowError`; none is a `PublishedSchemaError`, so inventory
answered 500 and every execution `configure` on that driver ended `FAILED` with
`execution failed: <ClassName>`.

The one exception kept: for a config nested deeper than the 63-level bound every route
holds a config to (`JSON_OBJECT_MAX_DEPTH`), a `RecursionError` while judging it is
raised as it was, whatever caused it (its own depth can, against a healthy schema).
Only a retry, which hands back arguments stored before that bound, can bring such a
config here.

Every message is fixed text: nothing the driver wrote (a `$ref`, a pattern, a title)
reaches it, and no error carries a cause or a context, so a logged traceback cannot
print the library's own message, which quotes the schema.
"""

from __future__ import annotations

import re
import urllib.request
from typing import Any

import pytest
from herd_common import device_config
from herd_common.device_config import (
    PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
    ConfigValidationError,
    PublishedSchemaError,
    validate_device_config_with_schema,
)

# Written into every hostile schema: no message may carry it.
MARKER = "drv-marker-5c1e"

# The bound as a number, not read from the module, so a change of it fails here.
BOUND = 63

COULD_NOT_JUDGE = "published schema could not judge the config ({})"

# The parenthesised part is a bare class name: an identifier, no spaces, so neither
# the library's message nor anything the schema holds can be in it.
_CLASS_NAME = r"[A-Za-z_][A-Za-z0-9_]*"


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


def _assert_fixed_with_a_class_name(exc: pytest.ExceptionInfo, template: str) -> None:
    """The fixed text with only a bare class name in its parentheses. Which class the
    library raises for a given shape is the library's choice, so it is not pinned;
    that the text names a class and nothing else is."""
    text = str(exc.value)
    prefix, suffix = template.split("{}")
    pattern = re.escape(prefix) + f"({_CLASS_NAME})" + re.escape(suffix)
    assert re.fullmatch(pattern, text), text
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert MARKER not in text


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
    """A long chain is not refused for being long: 190 hops, as long as a chain within
    the published schema's 200 objects gets, still judge, both ways."""
    schema = _chain(190)
    _judge(schema, {"hostname": "r1"})
    schema["$defs"]["d190"] = {"type": "object", "additionalProperties": False}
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


def test_a_judgment_at_the_recursion_limit_runs_no_collection_there(monkeypatch):
    """The suite's `_judgments_run_with_the_collector_off` fixture, on a judgment of
    `{"$ref": "#"}`, which walks to the interpreter's recursion limit. Deep in the walk
    a closed event loop is left waiting in a reference cycle and an object whose
    finalizer raises is dropped; then, one frame above the deepest frame the
    interpreter allows, the youngest generation's threshold is set to 1 and new objects
    the collector counts are made (instances of a plain class: an empty list can come
    from CPython's free list, which the count does not see), which runs a collection at
    that frame when the collector is on. The
    collector is off there and the loop is still waiting; the finalizer's ValueError
    reached `sys.unraisablehook` during the walk; and each judgment leaves the
    collector as it found it, on or off."""
    import asyncio
    import gc
    import sys
    import weakref

    class AtTheLimit(Exception):
        pass

    class RaisesWhenFinalized:
        def __del__(self):
            raise ValueError("raised on purpose")

    class Counted:
        pass

    seen_there: list[bool] = []
    waiting: list[weakref.ref] = []

    def frames():
        frame, count = sys._getframe(), 0
        while frame is not None:
            frame, count = frame.f_back, count + 1
        return count

    def one_frame_above_the_limit():
        try:
            one_frame_above_the_limit()
        except RecursionError:
            raise AtTheLimit from None
        except AtTheLimit:
            # Only builtins are called from here, and a builtin takes no frame.
            seen_there.append(gc.isenabled())
            thresholds = gc.get_threshold()
            gc.set_threshold(1)
            made: list[Counted] = []
            while len(made) < 8:
                made.append(Counted())
            gc.set_threshold(*thresholds)
            seen_there.append(waiting[0]() is not None)

    library_spend = device_config._spend

    def spend(steps: int):
        if not waiting and frames() > sys.getrecursionlimit() - 100:
            loop = asyncio.new_event_loop()
            loop.close()
            cycle = {"loop": loop}
            cycle["cycle"] = cycle
            waiting.append(weakref.ref(loop))
            del loop, cycle
            RaisesWhenFinalized()
            one_frame_above_the_limit()
        library_spend(steps)

    reported: list = []
    monkeypatch.setattr(device_config, "_spend", spend)
    monkeypatch.setattr(sys, "unraisablehook", reported.append)

    def judge():
        with pytest.raises(PublishedSchemaError) as exc:
            validate_device_config_with_schema(
                "Management", {"vlan": 10}, schema={"$ref": "#"}, role="r1"
            )
        assert str(exc.value) == "published schema could not judge the config (RecursionError)"

    assert gc.isenabled()
    judge()
    assert seen_there == [False, True]
    assert [(type(r.exc_value), str(r.exc_value)) for r in reported] == [
        (ValueError, "raised on purpose")
    ]
    assert gc.isenabled()
    gc.disable()
    try:
        judge()
        assert not gc.isenabled()
    finally:
        gc.enable()
    gc.collect()
    assert waiting[0]() is None
    assert len(reported) == 1


# A $ref the library cannot follow, or one that lands on something that is not a
# schema: the library raises its own classes, each read as an unusable schema. A class
# name is the only thing of the failure the message keeps.
UNFOLLOWABLE = {
    "missing-pointer": {"$ref": "#/$defs/missing"},
    "missing-pointer-below-a-property": {"properties": {"hostname": {"$ref": "#/$defs/missing"}}},
    "anchor-that-was-stripped": {"$defs": {"x": {"$anchor": "here"}}, "$ref": "#here"},
    "fragment-that-reads-like-a-url": {"$ref": "#http://example.invalid/"},
    "pointer-with-a-bad-escape": {"$ref": "#/a~2"},
    "pointer-into-a-list-by-name": {"allOf": [{}], "$ref": "#/allOf/x"},
    "pointer-to-a-list": {"required": ["hostname"], "$ref": "#/required"},
    "pointer-to-a-number": {"minimum": 1, "$ref": "#/minimum"},
    "pointer-to-a-string": {"$ref": "#/title"},
    "pointer-to-null": {"default": None, "$ref": "#/default"},
    "dependentschemas-to-a-number": {
        "minProperties": 0,
        "dependentSchemas": {"hostname": {"$ref": "#/minProperties"}},
    },
}


@pytest.mark.parametrize("schema", list(UNFOLLOWABLE.values()), ids=list(UNFOLLOWABLE))
def test_a_ref_the_library_cannot_follow_is_unusable(schema):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_titled(schema))
    _assert_fixed_with_a_class_name(exc, COULD_NOT_JUDGE)


def test_a_number_the_library_cannot_divide_is_an_unusable_schema():
    """`multipleOf` 0.1 against an integer too large for a float: the division fails
    inside the library, read as a schema that cannot judge this config."""
    schema = _titled({"properties": {"vlan": {"multipleOf": 0.1}}})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 10**400})
    _assert_fixed_with_a_class_name(exc, COULD_NOT_JUDGE)


def test_a_pointer_to_a_boolean_schema_is_followed():
    schema = {"$defs": {"no": False}, "properties": {"hostname": {"$ref": "#/$defs/no"}}}
    _judge(schema, {"vlan": 1})
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"hostname": "r1"})


# Patterns RE2 compiles and Python's `re` does not: a repetition count too large to
# hold, which RE2 reads as literal text (Python's `re` raises OverflowError for it), and
# a Unicode class, which Python's `re` refuses. No published pattern is compiled by
# Python's `re` (CFG-SCHEMA-5, CFG-SCHEMA-15), so each is read, as a `pattern`, as a
# `patternProperties` key, and under `dependencies`, a place only the schema check
# reads in a draft 2020-12 schema, and judged with RE2's meaning where the config
# reaches it.
RE2_ONLY = {
    "count-past-the-engines-limit": ("a{4294967296}", "a{4294967296}", "a"),
    "unicode-class": ("^\\p{Greek}+$", "\u03b1\u03b2", "ab"),
}


def _placed_pattern(where: str, pattern: str) -> dict:
    if where == "pattern":
        return {"properties": {"hostname": {"type": "string", "pattern": pattern}}}
    if where == "pattern-property":
        return {"patternProperties": {pattern: {"type": "integer"}}, "additionalProperties": False}
    return {"dependencies": {"hostname": {"pattern": pattern}}}


@pytest.mark.parametrize(
    ("pattern", "taken", "refused"), list(RE2_ONLY.values()), ids=list(RE2_ONLY)
)
@pytest.mark.parametrize("where", ["pattern", "pattern-property", "under-dependencies"])
def test_a_pattern_only_python_re_refuses_is_read_and_judged_with_re2(
    pattern, taken, refused, where
):
    with pytest.raises(re.error if "p{" in pattern else OverflowError):
        re.compile(pattern)
    schema = _titled(_placed_pattern(where, pattern))
    if where == "pattern":
        _judge(schema, {"hostname": taken})
        with pytest.raises(ConfigValidationError):
            _judge(schema, {"hostname": refused})
    elif where == "pattern-property":
        _judge(schema, {taken: 1})
        with pytest.raises(ConfigValidationError):
            _judge(schema, {refused: 1})
    else:
        # Never entered by the judgment: the schema reads and judges any config.
        _judge(schema, {"hostname": refused})


def test_the_fallback_is_decided_per_config():
    """The library runs only what a config reaches: a broken `$ref` under a property the
    config does not hold is never followed, so the schema judges that config (its own
    pattern refuses it), and the same config plus that property makes it unusable for
    that config alone."""
    schema = _titled(
        {
            "properties": {
                "hostname": {"type": "string", "pattern": "^[a-z]+$"},
                "description": {"$ref": "#/$defs/missing"},
            }
        }
    )
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {"hostname": "R1"})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at hostname: must match the schema's pattern"
    )
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"hostname": "R1", "description": "edge"})
    _assert_fixed_with_a_class_name(exc, COULD_NOT_JUDGE)


def test_a_schema_too_deep_to_read_is_unusable(monkeypatch):
    """A schema nested past the nesting bound is the schema's fault whatever the
    config: arrays under a key HERD does not know, nested 1,990 levels within the
    published schema's 2,000 JSON values, are refused by the bound before the cleaning
    (which walks the schema recursively) runs."""
    deep: list = []
    for _ in range(1990):
        deep = [deep]
    schema: dict = {"title": MARKER, "x-deep": deep}

    def _forbidden(*args, **kwargs):
        raise AssertionError("the cleaning ran")

    monkeypatch.setattr(device_config, "_clean_published_schema", _forbidden)
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, "published schema nests deeper than 64 levels")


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


INVALID_SCHEMA = "published schema is not a valid JSON Schema (draft 2020-12)"


# A pattern the judgment can use is compiled by RE2 before the schema check, and the
# check tests every pattern it reads with RE2, so an invalid one is refused as outside
# the supported syntax there and under `dependencies`, which only the check reads.
@pytest.mark.parametrize(
    ("schema", "text"),
    [
        (
            {"properties": {"hostname": {"type": "string", "pattern": f"({MARKER}"}}},
            PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
        ),
        ({"patternProperties": {f"({MARKER}": {}}}, PATTERN_OUTSIDE_SUPPORTED_SYNTAX),
        (
            {"dependencies": {"hostname": {"pattern": f"({MARKER}"}}},
            PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
        ),
        ({"type": f"{MARKER}"}, INVALID_SCHEMA),
    ],
    ids=[
        "invalid-pattern",
        "invalid-pattern-property",
        "invalid-pattern-under-dependencies",
        "unknown-type",
    ],
)
def test_an_invalid_schema_is_refused_with_fixed_text(schema, text):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema)
    _assert_fixed(exc, text)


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
