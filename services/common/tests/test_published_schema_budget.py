"""A published schema is judged within a fixed budget of steps, its patterns matched by
RE2 (CFG-SCHEMA-5, CFG-SCHEMA-15).

`validate_device_config_with_schema` judges a config against a driver's published
schema with `_PublishedValidator`, which counts the library's work in steps
(`herd_common.device_config`, the comment above PUBLISHED_SCHEMA_STEP_BUDGET
says what a step is) and stops at PUBLISHED_SCHEMA_STEP_BUDGET. A config that needs
more makes the schema unusable for that config (`PublishedSchemaError`, fixed text),
and the registry judges it, as for any schema that cannot judge a config. The count
is deterministic, so these tests assert step counts, never times, except the one
coarse line at the end.

Patterns of a published schema are compiled with RE2 when the schema is read and
matched with RE2 when a config is judged; Python's `re` never matches one. A pattern
RE2 cannot compile, and patterns whose programs come to more than
PATTERN_INSTRUCTION_LIMIT instructions together, make the schema unusable for every
config.

The cleaning walk reads a schema by position: a keyword is cleaned where it is a
keyword (in the schemas the library can enter), never where it is a property name or
data.
"""

from __future__ import annotations

import importlib.util
import re
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from herd_common import device_config
from herd_common.device_config import (
    BUDGET_SPENT_TEXT,
    CONFIG_SCHEMAS,
    PATTERN_INSTRUCTION_LIMIT,
    PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
    PATTERNS_PAST_THE_LIMIT,
    PUBLISHED_SCHEMA_STEP_BUDGET,
    ConfigValidationError,
    PublishedSchemaError,
    _published_best_match,
    _published_judgment,
    _PublishedValidator,
    _sanitize_published_schema,
    _StepBudgetSpent,
    schema_error_text,
    validate_device_config_with_schema,
)

# Written into every schema the tests build: no message may carry it.
MARKER = "drv-marker-b7d3"

# The numbers as literals, not read from the module, so a change of one fails here.
BUDGET = 100_000
INSTRUCTIONS = 20_000

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _judge(schema: dict, config: dict[str, Any]) -> None:
    validate_device_config_with_schema("Management", config, schema=schema, role="r1")


def _steps(schema: dict, config: dict[str, Any]) -> int:
    """The steps a judgment of `config` against `schema` spends, with room to finish."""
    _, steps = _published_judgment(config, _sanitize_published_schema(schema), budget=10**9)
    return steps


def _assert_fixed(exc: pytest.ExceptionInfo, text: str) -> None:
    assert str(exc.value) == text
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert MARKER not in str(exc.value)


def test_the_budget_and_its_texts_are_the_documented_ones():
    assert PUBLISHED_SCHEMA_STEP_BUDGET == BUDGET
    assert PATTERN_INSTRUCTION_LIMIT == INSTRUCTIONS
    assert BUDGET_SPENT_TEXT == ("published schema could not judge the config within 100000 steps")
    assert PATTERN_OUTSIDE_SUPPORTED_SYNTAX == (
        "published schema uses a pattern outside the supported syntax"
    )
    assert PATTERNS_PAST_THE_LIMIT == (
        "published schema's patterns compile to more than 20000 instructions"
    )


# --- The budget, on both sides ----------------------------------------------------


def _enum_schema(items: int) -> dict:
    """A schema whose cost grows by exactly one step per `enum` item: an `enum` costs
    one step plus the weight of its value, and each integer item weighs one."""
    return {"title": MARKER, "properties": {"vlan": {"enum": [5] + [0] * (items - 1)}}}


def _scaled_schema(items: int) -> dict:
    """`_enum_schema`, plus a list whose every item costs the same: each is judged by
    an `enum` of 900 zeros, so a config's list `x` sets the cost in large strides and
    `vlan`'s `enum` sets it to the step, within the published schema's bounds."""
    schema = _enum_schema(items)
    schema["properties"]["x"] = {"items": {"enum": [0] * 900}}
    return schema


def _costing(steps: int) -> tuple[dict, dict]:
    """A schema and the config {"vlan": 5, "x": [0] * n} that it judges in `steps`."""
    base = _steps(_scaled_schema(1), {"vlan": 5, "x": []})
    stride = _steps(_scaled_schema(1), {"vlan": 5, "x": [0]}) - base
    assert _steps(_scaled_schema(1), {"vlan": 5, "x": [0, 0]}) == base + 2 * stride
    assert _steps(_scaled_schema(2), {"vlan": 5, "x": []}) == base + 1
    count, rest = divmod(steps - base, stride)
    return _scaled_schema(1 + rest), {"vlan": 5, "x": [0] * count}


def test_a_schema_that_costs_exactly_the_budget_judges_and_one_step_more_is_unusable():
    at_budget, config = _costing(BUDGET)
    past_budget, past_config = _costing(BUDGET + 1)
    assert _steps(at_budget, config) == BUDGET
    assert _steps(past_budget, past_config) == BUDGET + 1

    _judge(at_budget, config)
    # A refusal costs its error's steps on top, so the same schema refusing a config
    # is past the budget: that config falls back as well.
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(at_budget, {**config, "vlan": 6})
    _assert_fixed(exc, BUDGET_SPENT_TEXT)
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(past_budget, past_config)
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


def test_the_judgment_stops_at_its_budget_on_both_sides():
    schema = _sanitize_published_schema(_enum_schema(50))
    error, steps = _published_judgment({"vlan": 5}, schema, budget=10**9)
    assert error is None
    assert _published_judgment({"vlan": 5}, schema, budget=steps) == (None, steps)
    with pytest.raises(_StepBudgetSpent):
        _published_judgment({"vlan": 5}, schema, budget=steps - 1)


def test_the_published_validator_refuses_to_run_outside_a_judgment():
    """Fail closed: no keyword runs uncounted, and no step is counted outside a
    judgment."""
    validator = None
    with pytest.raises(_StepBudgetSpent):
        validator = _PublishedValidator({"type": "object"})
        list(validator.iter_errors({}))
    with pytest.raises(_StepBudgetSpent):
        device_config._spend(1)


def test_a_schema_past_the_budget_for_one_config_still_judges_another():
    """The per-config rule: the costly part is reached only by a config holding the
    property that leads to it."""
    schema = _fan_out(14, under="vlan")
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {"hostname": 5})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at hostname: must be of type string"
    )
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 5})
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


# --- The fan-out family, by step count ---------------------------------------------


def _fan_out(levels: int, *, under: str = "vlan") -> dict:
    """`$defs` d0 to d<levels>, each `anyOf` two `$ref`s to the next, the last
    `{"type": "string"}`, reached from the property `under`."""
    defs: dict[str, Any] = {
        f"d{i}": {"anyOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
        for i in range(levels)
    }
    defs[f"d{levels}"] = {"type": "string"}
    return {
        "title": MARKER,
        "type": "object",
        "properties": {under: {"$ref": "#/$defs/d0"}, "hostname": {"type": "string"}},
        "$defs": defs,
    }


def _fan_out_steps(levels: int) -> int:
    """The count, derived from the rules, for the config {"vlan": 5}.

    The leaf costs 4: `type` 1, its error 1 plus the weight of 5 (1) plus the weight
    of `"string"` (1). A level costs 14 plus twice the level below: `anyOf` 1 plus its
    2 subschemas; each branch's `$ref` 1 (a reference under 64 characters), plus the
    error that comes up through it 1; `anyOf`'s own error 1 plus the weight of 5 (1)
    plus the weight of its value (5: the list, its two objects, their two strings).
    So f(levels) = 18 * 2**levels - 14. The root adds 9: `type` 1 plus the config's 1
    entry, `properties` 1 plus its 2 names plus the config's 1 entry, the `$ref` 1,
    and the error passing that `$ref` and `properties`, 1 each.
    """
    return 18 * 2**levels - 5


@pytest.mark.parametrize("levels", [1, 2, 5, 10, 12])
def test_the_fan_out_family_costs_its_derived_step_count(levels):
    assert _steps(_fan_out(levels), {"vlan": 5}) == _fan_out_steps(levels)


def test_the_fan_out_family_judges_below_the_budget_and_is_unusable_above_it():
    assert _fan_out_steps(12) <= BUDGET < _fan_out_steps(13)
    with pytest.raises(ConfigValidationError) as refused:
        _judge(_fan_out(12), {"vlan": 5})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at vlan: "
        "must match at least one of the shapes the schema allows"
    )
    for levels in (13, 18, 22, 40):
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(_fan_out(levels), {"vlan": 5})
        _assert_fixed(exc, BUDGET_SPENT_TEXT)


# --- Patterns: RE2, never Python's re ---------------------------------------------


@pytest.fixture
def python_re_forbidden(monkeypatch):
    """Python's `re` raises if anything calls it to match or compile a pattern by
    text while the test runs (the library's own pattern keywords call `re.search`)."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("Python's re was asked to match a published pattern")

    # Not `compile`: the schema check compiles each pattern it sees with Python's
    # `re` to test that it is a valid regex (it never matches with it).
    for name in ("search", "match", "fullmatch", "findall", "finditer", "sub"):
        monkeypatch.setattr(re, name, _forbidden)


NESTED_QUANTIFIER = "^(a+)+$"


def _pattern_schema(pattern: str) -> dict:
    return {"title": MARKER, "properties": {"hostname": {"type": "string", "pattern": pattern}}}


# The documented charge of one match, as literals: 1 step, plus 1 per 512 units, a
# match being (1 + the text's UTF-8 bytes) times the program's instructions units.
def _match_steps(text_bytes: int, program: int) -> int:
    return 1 + ((1 + text_bytes) * program) // 512


# A refusal by `pattern` also costs its error: 1, plus the weight of the string (1, plus
# 1 per 64 characters), plus the weight of the pattern (1, plus 1 per 64 characters).
def _pattern_error_steps(text: str, pattern: str) -> int:
    return 1 + (1 + len(text) // 64) + (1 + len(pattern) // 64)


MATCH_PATTERNS = [NESTED_QUANTIFIER, "^[a-z]{1,200}$", "^(?:ab|cd|ef){1,50}x$"]


@pytest.mark.parametrize("pattern", MATCH_PATTERNS)
@pytest.mark.parametrize("length", [0, 26, 40, 1000, 100_000])
def test_a_match_costs_steps_linear_in_the_text_and_the_program(pattern, length):
    """A text the pattern refuses, against the empty text (refused too): the steps
    differ by the documented charge of the two matches and of the two errors, whatever
    the program's size, which is read from RE2, never pinned."""
    program = device_config._published_pattern(pattern).programsize
    schema = _pattern_schema(pattern)
    text = "!" + "a" * length
    base = _steps(schema, {"hostname": ""})
    assert _steps(schema, {"hostname": text}) == (
        base
        - _match_steps(0, program)
        - _pattern_error_steps("", pattern)
        + _match_steps(len(text), program)
        + _pattern_error_steps(text, pattern)
    )
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {"hostname": text})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at hostname: must match the schema's pattern"
    )


def test_the_match_charge_grows_with_the_program_on_the_same_text():
    """Two patterns of different program sizes over the same 10,000-byte text: each
    costs its own documented charge, so the larger program costs more."""
    text = "!" + "a" * 9_999
    small, large = "^a+$", "^[a-z]{1,200}$"
    sizes = [device_config._published_pattern(p).programsize for p in (small, large)]
    assert sizes[0] < sizes[1]
    costs = []
    for pattern, program in zip((small, large), sizes, strict=True):
        cost = _steps(_pattern_schema(pattern), {"hostname": text})
        base = _steps(_pattern_schema(pattern), {"hostname": ""})
        assert cost - base == (
            _match_steps(len(text), program)
            - _match_steps(0, program)
            + _pattern_error_steps(text, pattern)
            - _pattern_error_steps("", pattern)
        )
        costs.append(cost - base)
    assert costs[0] < costs[1]


def test_a_match_is_charged_by_the_texts_utf8_bytes():
    """`é` is two bytes in UTF-8: a text of 5,000 of them is charged as 10,000 bytes,
    and its error's weight counts its 5,000 characters."""
    pattern = "^[a-z]{1,200}$"
    program = device_config._published_pattern(pattern).programsize
    schema = _pattern_schema(pattern)
    text = "\u00e9" * 5_000
    assert len(text.encode("utf-8")) == 10_000
    base = _steps(schema, {"hostname": ""})
    assert _steps(schema, {"hostname": text}) == (
        base
        - _match_steps(0, program)
        - _pattern_error_steps("", pattern)
        + _match_steps(10_000, program)
        + _pattern_error_steps(text, pattern)
    )
    assert _match_steps(10_000, program) > _match_steps(5_000, program)


def test_an_empty_text_pays_for_the_program():
    pattern = "^[a-z]{0,500}$"
    program = device_config._published_pattern(pattern).programsize
    assert program >= 512
    schema = _pattern_schema(pattern)
    without = _steps(
        {"title": MARKER, "properties": {"hostname": {"type": "string"}}}, {"hostname": ""}
    )
    # `type` 1; `pattern` 1, its match on the empty text; the text matches, no error.
    assert _steps(schema, {"hostname": ""}) - without == 1 + _match_steps(0, program)
    assert _match_steps(0, program) >= 2


@pytest.mark.parametrize(
    ("capturing", "plain"),
    [("^" + "()" * 120 + "a$", "^" + "(?:)" * 120 + "a$"), ("^((((a))))$", "^(?:(?:(?:(?:a))))$")],
    ids=["empty-groups", "nested-groups"],
)
def test_capture_groups_add_nothing_to_a_program(capturing, plain):
    """RE2 is asked only whether a pattern matches: a capturing group compiles to what
    the same group without capture does."""
    size = device_config._published_pattern(capturing).programsize
    assert size == device_config._published_pattern(plain).programsize


def test_a_nested_quantifier_judges_long_texts_both_ways():
    schema = _pattern_schema(NESTED_QUANTIFIER)
    for length in (26, 40, 1000, 100_000):
        _judge(schema, {"hostname": "a" * length})
        with pytest.raises(ConfigValidationError):
            _judge(schema, {"hostname": "a" * length + "!"})


def test_every_pattern_keyword_matches_with_re2_and_never_with_python_re(python_re_forbidden):
    """`pattern`, `patternProperties`, `additionalProperties` beside
    `patternProperties`, and `unevaluatedProperties` over `patternProperties`: each
    judges with Python's `re` unusable, and each answers RE2's verdict, which differs
    from `re`'s on a trailing newline (RE2's `$` matches only at the end)."""
    schema = {
        "title": MARKER,
        "properties": {
            "hostname": {"type": "string", "pattern": "^abc$"},
            "ports": {
                "type": "object",
                "patternProperties": {"^ge$": {"type": "integer"}},
                "additionalProperties": False,
            },
            "names": {
                "type": "object",
                "patternProperties": {"^x$": True},
                "unevaluatedProperties": False,
            },
        },
    }
    cases = [
        ({"hostname": "abc"}, None),
        ({"hostname": "abc\n"}, "at hostname: must match the schema's pattern"),
        ({"ports": {"ge": 1}}, None),
        ({"ports": {"ge\n": 1}}, "at ports: does not allow the field 'ge\\n'"),
        ({"names": {"x": 1}}, None),
        ({"names": {"x\n": 1}}, "at names: has a field the schema does not allow"),
    ]
    for config, rule in cases:
        if rule is None:
            _judge(schema, config)
            continue
        with pytest.raises(ConfigValidationError) as refused:
            _judge(schema, config)
        assert str(refused.value) == f"device 'r1': config failed schema validation {rule}"


def test_python_re_answers_those_cases_differently():
    """The reference: the library's own validator, on Python's `re`, takes what RE2
    refuses above, so the test above tells the engines apart."""
    validator = jsonschema.Draft202012Validator({"properties": {"hostname": {"pattern": "^abc$"}}})
    assert validator.is_valid({"hostname": "abc\n"})


def test_the_refusal_text_names_the_keys_re2_refuses_and_the_registry_keeps_re():
    """`_disallowed_keys` matches with the engine that judged: RE2 for a published
    schema (both keys refused), Python's `re` for the registry's (only `b`)."""
    schema = {"type": "object", "patternProperties": {"^a$": {}}, "additionalProperties": False}
    config = {"a\n": 1, "b": 2}
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, config)
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at the top level: "
        "does not allow the fields 'a\\n', 'b'"
    )
    error = jsonschema.exceptions.best_match(
        jsonschema.Draft202012Validator(schema).iter_errors(config)
    )
    assert schema_error_text(error, show_schema_values=True) == (
        "at the top level: does not allow the field 'b'"
    )


# Patterns Python's `re` compiles (so the schema check passes) that RE2 refuses.
OUTSIDE_THE_SYNTAX = {
    "backreference": r"(a)\1",
    "named-backreference": r"(?P<n>a)(?P=n)",
    "lookahead": "(?=a)a",
    "negative-lookahead": "(?!b)a",
    "lookbehind": "(?<=a)b",
    "negative-lookbehind": "(?<!a)b",
    "atomic-group": "(?>a)",
    "possessive": "a++",
    "end-before-newline": r"a\Z",
    "comment": "a(?#note)",
    "repetition-past-1000": "a{1001}",
}


@pytest.mark.parametrize("pattern", list(OUTSIDE_THE_SYNTAX.values()), ids=list(OUTSIDE_THE_SYNTAX))
@pytest.mark.parametrize("where", ["pattern", "pattern-property", "behind-a-ref"])
@pytest.mark.parametrize("config", [{"hostname": "a"}, {"vlan": 1}], ids=["reaches", "misses"])
def test_a_pattern_outside_the_supported_syntax_makes_the_schema_unusable(pattern, where, config):
    re.compile(pattern)  # Python's re takes it: the refusal is RE2's.
    if where == "pattern":
        schema = _pattern_schema(pattern)
    elif where == "pattern-property":
        schema = {"title": MARKER, "patternProperties": {pattern: {}}}
    else:
        # Under a key HERD does not know, which the schema check never reads: a
        # `$ref` makes it a schema the library can enter, so it is compiled too.
        schema = {
            "title": MARKER,
            "x-shared": {"type": "string", "pattern": pattern},
            "properties": {"hostname": {"$ref": "#/x-shared"}},
        }
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, config)
    _assert_fixed(exc, PATTERN_OUTSIDE_SUPPORTED_SYNTAX)
    assert pattern not in str(exc.value)


def test_a_pattern_whose_program_needs_more_than_a_mebibyte_is_outside_the_syntax():
    """Each program may use at most 1 MiB: `(?:\\pL){100}0` (a hundred Unicode letters)
    needs more, so RE2 does not compile it, and the schema is unusable for that reason,
    before its size is weighed against the instruction limit. The compiled-pattern
    cache keeps 64 programs."""
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_pattern_schema("(?:\\pL){100}0"), {"hostname": "a"})
    _assert_fixed(exc, PATTERN_OUTSIDE_SUPPORTED_SYNTAX)
    assert device_config._published_pattern.cache_info().maxsize == 64


def _patterns_of(instructions: list[int]) -> dict:
    """patternProperties names compiling to exactly `instructions` each (`c{n}` is n+4)."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    return {f"{letters[i]}{{{n - 4}}}": {} for i, n in enumerate(instructions)}


def test_patterns_up_to_the_instruction_limit_judge_and_one_more_is_unusable():
    at_limit = {"title": MARKER, "patternProperties": _patterns_of([1000] * 20)}
    assert (
        sum(
            device_config._published_pattern(name).programsize
            for name in at_limit["patternProperties"]
        )
        == INSTRUCTIONS
    )
    _judge(at_limit, {"vlan": 1})
    past_limit = {"title": MARKER, "patternProperties": _patterns_of([1000] * 20 + [5])}
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(past_limit, {"vlan": 1})
    _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)


def test_the_instruction_counts_the_limit_test_relies_on():
    for count in (5, 1000):
        assert device_config._published_pattern(f"z{{{count - 4}}}").programsize == count


def test_a_config_string_re2_cannot_read_makes_the_schema_unusable_for_that_config():
    """A lone surrogate has no UTF-8 form, so RE2 cannot match it; other configs
    still judge."""
    schema = _pattern_schema("^a$")
    _judge(schema, {"hostname": "a"})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"hostname": "\ud800"})
    _assert_fixed(exc, "published schema could not judge the config (UnicodeEncodeError)")


# --- The other costs ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "config"),
    [
        ({"properties": {"x": {"uniqueItems": True}}}, {"x": [{"a": i} for i in range(400)]}),
        ({"properties": {"x": {"items": {"allOf": [{}] * 190}}}}, {"x": [0] * 1000}),
        ({"properties": {"x": {"items": True, "contains": False}}}, {"x": [0] * 100_001}),
        ({"properties": {"x": {"items": {"const": ["A" * 1000] * 60}}}}, {"x": [0] * 1000}),
        ({"properties": {"x": {"type": "integer"}}}, {"x": "A" * 64 * BUDGET}),
        ({"properties": {"x": False}}, {"x": "A" * 64 * BUDGET}),
    ],
    ids=[
        "unique-items-pairs",
        "items-of-a-long-allof",
        "a-long-list",
        "a-long-const",
        "an-error-showing-a-long-value",
        "a-false-schema-showing-a-long-value",
    ],
)
def test_work_that_grows_with_a_value_is_counted(schema, config):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge({"title": MARKER, **schema}, config)
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


# Each case: a schema builder and a config builder over one text `t`, and the steps a
# text 640 characters longer adds. Every text is under 64 characters in the short case
# and 640 more in the long one, so the documented 1 step per 64 characters gives 10
# per counted place.
LONG = 640


def _ref_case(t: str) -> tuple[dict, dict]:
    return (
        {"$defs": {t: {"type": "integer"}}, "properties": {"vlan": {"$ref": f"#/$defs/{t}"}}},
        {"vlan": 1},
    )


def _ref_walk_case(keyword: str) -> Callable[[str], tuple[dict, dict]]:
    def build(t: str) -> tuple[dict, dict]:
        if keyword == "unevaluatedProperties":
            target, value = {"properties": {"a": {}}}, {"a": 1}
        else:
            target, value = {"prefixItems": [{}]}, [1]
        return (
            {"$defs": {t: target}, "properties": {"x": {"$ref": f"#/$defs/{t}", keyword: False}}},
            {"x": value},
        )

    return build


def _not_case(t: str) -> tuple[dict, dict]:
    # `not` refuses 1 (its subschema takes anything): its error weighs `not`'s value.
    return {"properties": {"vlan": {"not": {"title": t}}}}, {"vlan": 1}


def _key_case(t: str) -> tuple[dict, dict]:
    # `type` refuses the object: its error weighs the config value, keys included.
    return {"properties": {"x": {"type": "string"}}}, {"x": {t: 1}}


@pytest.mark.parametrize(
    ("build", "counted_places"),
    [
        (_ref_case, 1),
        (_ref_walk_case("unevaluatedProperties"), 2),
        (_ref_walk_case("unevaluatedItems"), 2),
        (_not_case, 1),
        (_key_case, 1),
    ],
    ids=[
        "ref-followed",
        "ref-in-the-properties-walk",
        "ref-in-the-items-walk",
        "error-weighs-the-keywords-value",
        "error-weighs-the-configs-keys",
    ],
)
def test_a_longer_text_costs_one_step_per_64_characters_where_it_is_counted(build, counted_places):
    short = _steps(*build("k"))
    long = _steps(*build("k" * (1 + LONG)))
    assert long - short == counted_places * LONG // 64


@pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
def test_an_integer_in_the_config_weighs_one_step_per_256_bits(sign):
    """`type` refuses the integer: its error weighs the value, 1 plus 1 per 256 bits, so
    2**1023 (1,024 bits) weighs 5 and 1 weighs 1."""
    schema = {"properties": {"vlan": {"type": "string"}}}
    small = _steps(schema, {"vlan": sign})
    assert _steps(schema, {"vlan": sign * 2**1023}) - small == 4
    assert _steps(schema, {"vlan": sign * (2**1023 - 1)}) - small == 3
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"vlan": sign * 10**4000})


# Ordinary patterns over the largest configs the registry's own bounds allow: they are
# judged by the published schema, not sent to the registry.
ROUTE_PATTERN = "^(ip|ipv6) route .{1,200}$"


def _route_schema() -> dict:
    return {
        "title": MARKER,
        "type": "object",
        "properties": {
            "commands": {
                "type": "array",
                "maxItems": 100,
                "items": {"type": "string", "maxLength": 512, "pattern": ROUTE_PATTERN},
            }
        },
        "additionalProperties": False,
    }


def test_an_ordinary_line_pattern_judges_100_lines_of_199_characters():
    lines = ["ip route " + "a" * 190] * 100
    assert {len(line) for line in lines} == {199}
    assert _steps(_route_schema(), {"commands": lines}) < BUDGET
    _judge(_route_schema(), {"commands": lines})
    with pytest.raises(ConfigValidationError) as refused:
        _judge(_route_schema(), {"commands": [*lines[:99], "ip rout " + "a" * 190]})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at commands[99]: "
        "must match the schema's pattern"
    )


@pytest.mark.parametrize(("field", "length"), [("description", 500), ("hostname", 128)])
def test_a_counted_repetition_judges_a_field_at_the_registrys_length(field, length):
    schema = {
        "title": MARKER,
        "properties": {field: {"type": "string", "maxLength": length, "pattern": "^.{1,500}$"}},
    }
    assert _steps(schema, {field: "d" * length}) < BUDGET
    _judge(schema, {field: "d" * length})
    with pytest.raises(ConfigValidationError):
        _judge(schema, {field: "d" * (length - 1) + "\n"})


def _doubling_walk(keyword: str, levels: int) -> dict:
    """Each level reaches the next twice in the `unevaluated*` walk: through its
    `$ref` and through `then` (its `if` is `true`)."""
    defs: dict[str, Any] = {
        f"u{i}": {"if": True, "then": {"$ref": f"#/$defs/u{i + 1}"}, "$ref": f"#/$defs/u{i + 1}"}
        for i in range(levels)
    }
    defs[f"u{levels}"] = {}
    return {
        "title": MARKER,
        "$defs": defs,
        "properties": {"x": {"$ref": "#/$defs/u0", keyword: False}},
    }


@pytest.mark.parametrize(
    ("evaluating", "keyword", "value"),
    [
        ({"properties": {"a": {}}}, "unevaluatedProperties", {"a": 1}),
        ({"prefixItems": [{}]}, "unevaluatedItems", [1]),
    ],
    ids=["properties", "items"],
)
def test_each_schema_the_unevaluated_walks_visit_costs_steps(evaluating, keyword, value):
    """Adding `<keyword>: false` to a schema whose other keyword already evaluates
    the config's one member costs exactly 4 steps: the keyword 2 (1, plus the
    config's 1 entry), and the walk's one visit 2 (1, plus the config's 1 entry)."""
    without = _steps({"properties": {"x": evaluating}}, {"x": value})
    with_keyword = _steps({"properties": {"x": {**evaluating, keyword: False}}}, {"x": value})
    assert with_keyword - without == 4


@pytest.mark.parametrize(
    ("keyword", "value"), [("unevaluatedProperties", {"a": 1}), ("unevaluatedItems", [1])]
)
def test_the_unevaluated_walks_are_counted(keyword, value):
    small = _steps(_doubling_walk(keyword, 4), {"x": value})
    larger = _steps(_doubling_walk(keyword, 5), {"x": value})
    assert larger > 2 * small - 10
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_doubling_walk(keyword, 30), {"x": value})
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


# The counted copies of the library's `unevaluated*` walks answer what the library's
# own walks answer (patterns here mean the same in RE2 and Python's `re`).
UNEVALUATED_CASES = [
    (
        {"properties": {"a": {}}, "unevaluatedProperties": False},
        [{"a": 1}, {"a": 1, "b": 2}],
    ),
    (
        {
            "allOf": [{"properties": {"a": {}}}],
            "anyOf": [{"properties": {"b": {}}}, {"required": ["zzz"]}],
            "oneOf": [{"properties": {"c": {"type": "integer"}}}],
            "unevaluatedProperties": False,
        },
        [{"a": 1, "b": 2, "c": 3}, {"a": 1, "d": 4}, {"c": "x"}],
    ),
    (
        {
            "if": {"properties": {"kind": {"const": "x"}}, "required": ["kind"]},
            "then": {"properties": {"kind": {}, "x": {}}},
            "else": {"properties": {"kind": {}, "y": {}}},
            "unevaluatedProperties": False,
        },
        [{"kind": "x", "x": 1}, {"kind": "x", "y": 1}, {"kind": "z", "y": 1}],
    ),
    (
        {
            "$defs": {"base": {"properties": {"a": {}}}},
            "$ref": "#/properties/x/$defs/base",
            "dependentSchemas": {"a": {"properties": {"b": {}}}},
            "patternProperties": {"^p[0-9]+$": {"type": "integer"}},
            "additionalProperties": {"type": "string"},
            "unevaluatedProperties": False,
        },
        [{"a": 1, "b": 2, "p1": 3, "q": "s"}, {"b": 2}, {"p1": "x"}, {"q": 5}],
    ),
    (
        {"prefixItems": [{"type": "integer"}], "unevaluatedItems": False},
        [[1], [1, 2], []],
    ),
    (
        {
            "allOf": [{"prefixItems": [{}, {}]}],
            "contains": {"type": "string"},
            "unevaluatedItems": {"type": "integer"},
        },
        [[1, 2, "s", 3], [1, 2, "s", "t"], [None]],
    ),
    (
        {
            "$defs": {"two": {"prefixItems": [{}, {}]}},
            "if": {"$ref": "#/properties/x/$defs/two"},
            "then": {"items": {"type": "integer"}},
            "unevaluatedItems": False,
        },
        [[1, 2, 3], ["a", "b", "c"]],
    ),
]


def _library_verdict(schema: dict, config: Any) -> str | None:
    error = jsonschema.exceptions.best_match(
        jsonschema.Draft202012Validator(schema).iter_errors(config)
    )
    return None if error is None else schema_error_text(error, show_schema_values=False)


def _published_verdict(schema: dict, config: Any) -> str | None:
    error = _published_best_match(config, _sanitize_published_schema(schema))
    return None if error is None else schema_error_text(error, show_schema_values=False)


@pytest.mark.parametrize(
    ("schema", "configs"), UNEVALUATED_CASES, ids=[str(i) for i in range(len(UNEVALUATED_CASES))]
)
def test_the_counted_unevaluated_walks_answer_as_the_library_does(schema, configs):
    for config in configs:
        wrapped = {"properties": {"x": schema}}
        assert _published_verdict(wrapped, {"x": config}) == _library_verdict(
            wrapped, {"x": config}
        ), config


# --- Ordinary schemas judge exactly as before -------------------------------------


def _frr_published_schema() -> dict:
    path = _REPO_ROOT / "drivers" / "frr_mgmt" / "driver.py"
    spec = importlib.util.spec_from_file_location("frr_mgmt_budget_source", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Driver.config_schema()


def _driver_schemas() -> dict[str, dict]:
    """Every schema a driver under `drivers/` publishes; a new one fails here until it
    is named."""
    publishing = sorted(
        p.parent.name
        for p in (_REPO_ROOT / "drivers").glob("*/driver.py")
        if "def config_schema" in p.read_text()
    )
    assert publishing == ["frr_mgmt"]
    return {"frr_mgmt": _frr_published_schema()}


ORDINARY_SCHEMAS = {
    **_driver_schemas(),
    "mock-schema-mgmt": {
        "type": "object",
        "properties": {
            "vlan": {"type": "integer", "minimum": 1, "maximum": 4094},
            "hostname": {"type": "string", "maxLength": 128},
        },
        "additionalProperties": False,
    },
    **{f"registry-{name}": schema for name, schema in CONFIG_SCHEMAS.items()},
}

ORDINARY_CONFIGS = [
    {"commands": ["ip route 192.0.2.0/24 blackhole"]},
    {"commands": ["x" * 512] * 100},
    {"commands": ["x" * 513] * 100},
    {"commands": ["x"] * 101},
    {"commands": []},
    {"command": ""},
    {"command": "x", "bogus": 1},
    {"vlan": 10, "hostname": "r1"},
    {"vlan": 0},
    {"vlan": "10"},
    {"hostname": "h" * 129},
    {"vlan_assignments": {f"ge-0/0/{i}": 10 for i in range(200)}},
    {"vlan_assignments": {"ge-0/0/1": 5000}},
    {
        "interfaces": [{"name": f"eth{i}", "zone": "trust", "kind": "physical"} for i in range(50)],
        "routes": [{"destination": "0.0.0.0/0", "interface": "eth0"}] * 50,
    },
    {"interfaces": [{"name": "eth0", "zone": "lan"}]},
    {"routes": [{"destination": "0.0.0.0/0"}]},
]


@pytest.mark.parametrize("name", list(ORDINARY_SCHEMAS))
def test_ordinary_schemas_judge_exactly_as_the_library_does(name):
    schema = ORDINARY_SCHEMAS[name]
    for config in ORDINARY_CONFIGS:
        assert _published_verdict(schema, config) == _library_verdict(schema, config), config
        assert _steps(schema, config) < BUDGET // 20


# --- Cleaning by position -----------------------------------------------------------


@pytest.mark.parametrize("name", ["$id", "$ref", "$schema", "$anchor", "$dynamicRef"])
def test_a_property_named_like_a_keyword_is_kept_and_judged(name):
    schema = {
        "title": MARKER,
        "type": "object",
        "properties": {name: {"type": "string"}},
        "required": [name],
        "additionalProperties": False,
    }
    cleaned = _sanitize_published_schema(schema)
    assert cleaned == schema
    _judge(schema, {name: "x"})
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {name: 5})
    assert str(refused.value) == (
        f"device 'r1': config failed schema validation at [{name!r}]: must be of type string"
    )


@pytest.mark.parametrize("keyword", ["const", "default", "examples", "enum"])
def test_keywords_inside_data_are_kept_as_data(keyword):
    data = {"$id": "https://example.invalid/", "$ref": "https://example.invalid/x.json"}
    value = [data] if keyword in ("examples", "enum") else data
    schema = {"title": MARKER, "properties": {"meta": {keyword: value}}}
    assert _sanitize_published_schema(schema) == schema
    _judge(schema, {"meta": dict(data)})
    if keyword in ("const", "enum"):
        with pytest.raises(ConfigValidationError):
            _judge(schema, {"meta": {"$id": "other"}})


# Every keyword that holds a subschema, a list of them, or an object of them: a remote
# `$ref` there is refused, a `$id` there is dropped.
def _placed(keyword: str, subschema: dict) -> dict:
    if keyword in device_config._SUBSCHEMA_LIST_KEYWORDS:
        return {keyword: [subschema]}
    if keyword in device_config._SUBSCHEMA_MAP_KEYWORDS:
        return {keyword: {"n": subschema}}
    return {keyword: subschema}


SUBSCHEMA_KEYWORDS = sorted(
    device_config._SUBSCHEMA_VALUE_KEYWORDS
    | device_config._SUBSCHEMA_LIST_KEYWORDS
    | device_config._SUBSCHEMA_MAP_KEYWORDS
)


def test_the_subschema_keywords_are_the_ones_referencing_walks():
    """The cleaner's sets are the `referencing` library's draft 2020-12 subresource
    keywords, both ways: every keyword the library evaluates, and every other
    keyword of the draft, holds a subschema the library reports as a subresource in
    one of the three placements exactly when the cleaner's sets name it there."""
    import referencing.jsonschema

    candidates = set(jsonschema.Draft202012Validator.VALIDATORS) | {
        "$defs",
        "definitions",
        "dependencies",
        "contentSchema",
        "then",
        "else",
        "default",
        "examples",
        "title",
        "x-unknown",
    }
    for keyword in sorted(candidates):
        marker = {"title": "marker"}
        placements = {
            "value": {keyword: marker},
            "list": {keyword: [marker]},
            "map": {keyword: {"n": marker}},
        }
        reported = set()
        for placement, schema in placements.items():
            try:
                found = list(referencing.jsonschema.DRAFT202012.subresources_of(schema))
            except (AttributeError, TypeError):
                continue  # the library cannot walk that placement at all
            if any(each is marker for each in found):
                reported.add(placement)
        expected = set()
        if keyword in device_config._SUBSCHEMA_VALUE_KEYWORDS:
            expected.add("value")
        if keyword in device_config._SUBSCHEMA_LIST_KEYWORDS:
            expected.add("list")
        if keyword in device_config._SUBSCHEMA_MAP_KEYWORDS:
            expected.add("map")
        assert reported == expected, keyword


@pytest.mark.parametrize("keyword", SUBSCHEMA_KEYWORDS)
def test_a_remote_ref_in_every_subschema_position_is_refused(keyword, monkeypatch):
    fetched: list = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    schema = {"title": MARKER, **_placed(keyword, {"$ref": "https://example.invalid/s.json"})}
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 1})
    _assert_fixed(exc, "published schema uses a non-local $ref; remote references are forbidden")
    assert fetched == []


@pytest.mark.parametrize("keyword", SUBSCHEMA_KEYWORDS)
def test_a_base_uri_keyword_in_every_subschema_position_is_dropped(keyword):
    subschema = {"$id": "https://example.invalid/", "$schema": "x", "type": "string"}
    cleaned = _sanitize_published_schema({"title": MARKER, **_placed(keyword, subschema)})
    assert cleaned == {"title": MARKER, **_placed(keyword, {"type": "string"})}


def test_a_ref_target_outside_the_subschema_positions_is_cleaned_as_a_schema(monkeypatch):
    """A `$ref` makes the value it lands on a schema, wherever that sits: under a key
    HERD does not know, or inside a `const`."""
    fetched: list = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    for container in ("x-shared", "const"):
        remote = {
            "title": MARKER,
            "properties": {
                "keep": {container: {"$ref": "https://example.invalid/s.json"}},
                "hostname": {"$ref": f"#/properties/keep/{container}"},
            },
        }
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(remote, {"vlan": 1})
        _assert_fixed(
            exc, "published schema uses a non-local $ref; remote references are forbidden"
        )
    assert fetched == []

    # A dialect switch and a base URI there are dropped, so the target is judged as
    # draft 2020-12 by the counted validator, with RE2.
    target = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "https://example.invalid/",
        "type": "string",
        "pattern": "^abc$",
    }
    schema = {
        "title": MARKER,
        "x-shared": target,
        "properties": {"hostname": {"$ref": "#/x-shared"}},
    }
    cleaned = _sanitize_published_schema(schema)
    assert cleaned["x-shared"] == {"type": "string", "pattern": "^abc$"}
    assert schema["x-shared"] == target  # the input is not changed
    _judge(schema, {"hostname": "abc"})
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"hostname": "abc\n"})


@pytest.mark.parametrize(
    ("ref", "lands"),
    [
        ("#", "root"),
        ("", "root"),
        ("#/$defs/a~1b", "slash"),
        ("#/$defs/a~0b", "tilde"),
        ("#/$defs/a~01b", "tilde-one"),
        ("#/$defs/a%25b", "percent"),
        ("#/allOf/0", "first"),
        ("#/allOf/-1", "first"),
        ("#/$defs/missing", None),
        ("#/allOf/7", None),
        ("#/allOf/x", None),
        ("#anchor", None),
    ],
)
def test_a_pointer_is_read_the_way_the_referencing_library_reads_it(ref, lands):
    import referencing
    import referencing.jsonschema

    document = {
        "$defs": {
            "a/b": {"title": "slash"},
            "a~b": {"title": "tilde"},
            "a~1b": {"title": "tilde-one"},
            "a%b": {"title": "percent"},
        },
        "allOf": [{"title": "first"}],
    }
    found = device_config._pointer_target(document, ref)
    resolver = referencing.Registry().resolver_with_root(
        referencing.jsonschema.DRAFT202012.create_resource(document)
    )
    try:
        theirs = resolver.lookup(ref).contents
    except (referencing.exceptions.Unresolvable, ValueError):
        theirs = device_config._NOWHERE
    assert found is theirs
    if lands is None:
        assert found is device_config._NOWHERE
    elif lands == "root":
        assert found is document
    else:
        assert found["title"] == lands


def test_judging_retrieves_nothing_even_for_a_ref_cleaning_never_saw(monkeypatch):
    """The judging registry retrieves nothing: a remote `$ref` handed to it directly,
    past the cleaning, makes the schema unusable and opens no connection."""
    fetched: list = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    schema = {"properties": {"hostname": {"$ref": "https://example.invalid/s.json"}}}
    with pytest.raises(PublishedSchemaError) as exc:
        _published_best_match({"hostname": "r1"}, schema)
    assert re.fullmatch(
        r"published schema could not judge the config \([A-Za-z_][A-Za-z0-9_]*\)", str(exc.value)
    )
    assert fetched == []


# --- One coarse line against the clock ---------------------------------------------


def test_the_costliest_shapes_measured_finish_judging_within_two_seconds():
    """The only test here that reads a clock (CPU time of this process, as `_cost.py`
    measures): the fan-out at 22 levels and the nested quantifier on 40 characters,
    each judged in under two seconds. It holds pinned to one core."""
    shapes = [
        (_fan_out(22), {"vlan": 5}),
        (_pattern_schema(NESTED_QUANTIFIER), {"hostname": "a" * 40 + "!"}),
    ]
    for schema, config in shapes:
        started = time.process_time()
        with pytest.raises((PublishedSchemaError, ConfigValidationError)):
            _judge(schema, config)
        assert time.process_time() - started < 2.0
