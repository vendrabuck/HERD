"""A published schema is judged within a fixed budget of steps, its patterns matched by
RE2 (CFG-SCHEMA-5, CFG-SCHEMA-15).

`validate_device_config_with_schema` judges a config against a driver's published
schema with `_PublishedValidator`, which counts the library's work in steps
(`herd_common.device_config`, the comment above PUBLISHED_SCHEMA_STEP_BUDGET
says what a step is) and stops at PUBLISHED_SCHEMA_STEP_BUDGET. A config that needs
more makes the schema unusable for that config (`PublishedSchemaError`, fixed text),
and the registry judges it, as for any schema that cannot judge a config. The count
is deterministic, so these tests assert step counts, never times. Every test here
that judges or reads a schema reads a processor-time clock that stands still (the
suite's `_schema_clocks_stand_still` fixture), so a judgment ends at a counted bound
on any host; a test of a ceiling drives a clock of its own.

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

import gc
import importlib.util
import itertools
import json
import re
import sys
import threading
import time
import tracemalloc
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import jsonschema
import jsonschema._utils
import pytest
from herd_common import device_config
from herd_common.device_config import (
    BUDGET_SPENT_TEXT,
    CONFIG_SCHEMAS,
    CPU_CEILING_TEXT,
    ERRORS_PAST_THE_CAP_TEXT,
    MATCH_PAST_THE_CAP_TEXT,
    PATTERN_INSTRUCTION_LIMIT,
    PATTERN_MATCH_STEP_CAP,
    PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
    PATTERNS_PAST_THE_LIMIT,
    PUBLISHED_SCHEMA_CPU_SECONDS,
    PUBLISHED_SCHEMA_MAX_ERRORS,
    PUBLISHED_SCHEMA_READ_CPU_SECONDS,
    PUBLISHED_SCHEMA_STEP_BUDGET,
    READ_CEILING_TEXT,
    ConfigValidationError,
    PublishedSchemaError,
    _CpuCeilingPassed,
    _published_best_match,
    _published_judgment,
    _PublishedValidator,
    _sanitize_published_schema,
    _StepBudgetSpent,
    schema_error_text,
    validate_device_config_with_schema,
)

from tests import _cost

# Written into every schema the tests build: no message may carry it.
MARKER = "drv-marker-b7d3"

# The numbers as literals, not read from the module, so a change of one fails here.
BUDGET = 400_000
INSTRUCTIONS = 20_000
CPU_SECONDS = 2.0
READ_CPU_SECONDS = 1.0
CLOCK_CHECK_STEPS = 256
MATCH_CAP = 32_768
MAX_ERRORS = 16_384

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


@pytest.mark.real_schema_clocks
def test_the_budget_and_its_texts_are_the_documented_ones():
    assert PUBLISHED_SCHEMA_STEP_BUDGET == BUDGET
    assert PATTERN_INSTRUCTION_LIMIT == INSTRUCTIONS
    assert BUDGET_SPENT_TEXT == ("published schema could not judge the config within 400000 steps")
    assert PATTERN_OUTSIDE_SUPPORTED_SYNTAX == (
        "published schema uses a pattern outside the supported syntax"
    )
    assert PATTERNS_PAST_THE_LIMIT == (
        "published schema's patterns compile to more than 20000 instructions"
    )
    assert PUBLISHED_SCHEMA_CPU_SECONDS == CPU_SECONDS
    assert CPU_CEILING_TEXT == (
        "published schema could not judge the config within 2000 milliseconds of processor time"
    )
    assert PATTERN_MATCH_STEP_CAP == MATCH_CAP
    assert MATCH_PAST_THE_CAP_TEXT == (
        "published schema could not judge the config within 32768 steps for one pattern match"
    )
    assert PUBLISHED_SCHEMA_MAX_ERRORS == MAX_ERRORS
    assert ERRORS_PAST_THE_CAP_TEXT == (
        "published schema could not judge the config within 16384 errors"
    )
    assert PUBLISHED_SCHEMA_READ_CPU_SECONDS == READ_CPU_SECONDS
    assert READ_CEILING_TEXT == (
        "published schema could not be read within 1000 milliseconds of processor time"
    )
    texts = {
        BUDGET_SPENT_TEXT,
        CPU_CEILING_TEXT,
        MATCH_PAST_THE_CAP_TEXT,
        ERRORS_PAST_THE_CAP_TEXT,
        READ_CEILING_TEXT,
        PATTERNS_PAST_THE_LIMIT,
        PATTERN_OUTSIDE_SUPPORTED_SYNTAX,
    }
    assert len(texts) == 7
    assert device_config._CLOCK_CHECK_STEPS == CLOCK_CHECK_STEPS
    # The thread's processor time: a busy host adds nothing to it.
    assert device_config._cpu_clock is time.thread_time
    assert device_config._read_cpu_clock is time.thread_time


# --- The budget, on both sides ----------------------------------------------------


def _enum_schema(items: int) -> dict:
    """A schema whose cost grows by exactly one step per `enum` item: an `enum` costs
    one step plus the weight of its value, and each integer item weighs one."""
    return {"title": MARKER, "properties": {"vlan": {"enum": [5] + [0] * (items - 1)}}}


def _scaled_schema(items: int) -> dict:
    """`_enum_schema`, plus a list whose every item costs the same: each is judged by
    an `enum` of 200 zeros, so a config's list `x` sets the cost in strides and
    `vlan`'s `enum` sets it to the step, within the published schema's bounds."""
    schema = _enum_schema(items)
    schema["properties"]["x"] = {"items": {"enum": [0] * 200}}
    return schema


def _costing(steps: int) -> tuple[dict, dict]:
    """A schema and the config {"vlan": 5, "x": [0] * n} that it judges in `steps`."""
    base = _steps(_scaled_schema(1), {"vlan": 5, "x": []})
    stride = _steps(_scaled_schema(1), {"vlan": 5, "x": [0]}) - base
    assert _steps(_scaled_schema(1), {"vlan": 5, "x": [0, 0]}) == base + 2 * stride
    assert _steps(_scaled_schema(2), {"vlan": 5, "x": []}) == base + 1
    count, rest = divmod(steps - base, stride)
    assert 1 + rest <= stride  # the `enum` holds at most one stride of items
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
    """The per-config rule: a schema that cannot judge one config within the budget
    judges another config that costs less."""
    schema, config = _costing(BUDGET + 1)
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, {"vlan": 6})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at vlan: "
        "must be one of the values the schema allows"
    )
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, config)
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


# --- The processor-time ceiling ------------------------------------------------------


class _Clock:
    """A processor-time clock the test drives: each read returns the next tick, and
    records the steps the judgment had spent when it was read."""

    def __init__(self, tick: float, start: float = 0.0) -> None:
        self.tick = tick
        self.start = start
        self.reads = 0
        self.spent_at_reads: list[int] = []

    def __call__(self) -> float:
        judgment = device_config._JUDGMENT.get()
        self.spent_at_reads.append(0 if judgment is None else judgment.spent)
        value = self.start + self.reads * self.tick
        self.reads += 1
        return value


def _checks(steps_schema: dict, config: dict[str, Any], tick: float) -> _Clock:
    clock = _Clock(tick)
    _published_judgment(config, _sanitize_published_schema(steps_schema), budget=10**9, clock=clock)
    return clock


def test_the_clock_is_read_every_256_steps():
    """The deadline is read when the judgment begins, then the clock at the first
    charge that brings the steps to 256 past the last read: no charge of the fan-out
    family is larger than 7 steps, so each read comes 256 to 262 steps after the one
    before, and the judgment never runs 263 steps without one."""
    schema, config = _fan_out(8), {"vlan": 5}
    total = _steps(schema, config)
    clock = _checks(schema, config, 0.0)
    marks = clock.spent_at_reads
    assert marks[0] == 0
    gaps = [later - earlier for earlier, later in zip(marks, marks[1:], strict=False)]
    assert gaps
    assert all(CLOCK_CHECK_STEPS <= gap < CLOCK_CHECK_STEPS + 7 for gap in gaps), gaps
    assert total - marks[-1] < CLOCK_CHECK_STEPS + 7
    assert len(marks) - 1 >= total // (CLOCK_CHECK_STEPS + 7)


@pytest.mark.parametrize("start", [0.0, 2.0**30], ids=["clock-at-zero", "clock-far-along"])
def test_a_judgment_judges_until_the_clock_passes_the_ceiling_and_stops_after(start):
    """The same judgment reads its clock the same number of times whatever the clock
    says. With a ceiling equal to the last reading's distance from the first it judges
    (the clock must pass the ceiling, not reach it); with a ceiling one tick lower it
    stops with _CpuCeilingPassed. The ceiling counts from the judgment's first
    reading, so a thread clock already far along changes nothing. The tick and the
    start are powers of two, so every reading is exact."""
    tick = 2.0**-10
    schema = _sanitize_published_schema(_fan_out(8))
    reads = _checks(_fan_out(8), {"vlan": 5}, tick).reads
    assert reads > 2
    last = (reads - 1) * tick
    clock = _Clock(tick, start)
    _published_judgment({"vlan": 5}, schema, budget=10**9, cpu_seconds=last, clock=clock)
    assert clock.reads == reads
    with pytest.raises(_CpuCeilingPassed):
        _published_judgment(
            {"vlan": 5},
            schema,
            budget=10**9,
            cpu_seconds=last - tick,
            clock=_Clock(tick, start),
        )


def test_a_judgment_past_the_ceiling_is_unusable_and_one_under_it_judges(monkeypatch):
    """Through `validate_device_config_with_schema`, with the module's clock replaced:
    a clock that never advances judges; one that jumps two seconds at each read
    makes the schema unusable for the config with the ceiling's own fixed text,
    which differs from the budget's."""
    schema = _fan_out(8)
    monkeypatch.setattr(device_config, "_cpu_clock", _Clock(0.0))
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"vlan": 5})
    _judge(schema, {"vlan": "a"})
    monkeypatch.setattr(device_config, "_cpu_clock", _Clock(2.0))
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 5})
    _assert_fixed(exc, CPU_CEILING_TEXT)
    assert CPU_CEILING_TEXT != BUDGET_SPENT_TEXT


def test_a_judgment_shorter_than_one_check_never_reads_the_clock_again():
    """Fewer than 256 steps: the clock is read once, for the deadline."""
    clock = _checks({"properties": {"vlan": {"type": "integer"}}}, {"vlan": 5}, 5.0)
    assert clock.reads == 1


FIRST_USE_SCHEMA = {
    "title": MARKER,
    "properties": {f"p{i}": {"items": {"pattern": f"^first-use-{i}$"}} for i in range(5)},
}


def test_the_clock_is_read_after_each_patterns_first_use_in_a_judgment(compiles):
    """A judgment compiles a pattern again when the compiled-pattern cache has dropped
    it, and reads its clock after each pattern's first use: five patterns, each used
    twice, in a judgment of fewer than 256 steps, read it five times after the
    deadline, and compile each pattern once."""
    config = {f"p{i}": [f"first-use-{i}"] * 2 for i in range(5)}
    assert _steps(FIRST_USE_SCHEMA, config) < CLOCK_CHECK_STEPS
    device_config._published_pattern.cache_clear()
    compiles.clear()
    clock = _checks(FIRST_USE_SCHEMA, config, 0.0)
    assert clock.reads == 1 + 5
    assert sorted(compiles) == [f"^first-use-{i}$" for i in range(5)]


def test_a_judgment_stops_at_the_reading_after_a_compile_past_the_ceiling(compiles):
    """With the clock a second later at each reading and a ceiling of 2.5 seconds, the
    third pattern's first use reads it past the ceiling: the judgment stops there and
    the last two patterns are never compiled."""
    config = {f"p{i}": [f"first-use-{i}"] for i in range(5)}
    schema = _sanitize_published_schema(FIRST_USE_SCHEMA)
    device_config._published_pattern.cache_clear()
    compiles.clear()
    with pytest.raises(_CpuCeilingPassed):
        _published_judgment(config, schema, budget=10**9, cpu_seconds=2.5, clock=_Clock(1.0))
    assert compiles == [f"^first-use-{i}$" for i in range(3)]


# --- The cap on errors ------------------------------------------------------------


# Each shape makes a known number of errors per item of the config's list `x`: `not`
# makes one, entering `false` makes one for each key `propertyNames` judges, and
# `contains` makes one for an item its subschema refuses (inside `is_valid`, then
# dropped) and one for `minContains` or `maxContains`, so two per inner list.
ERROR_SHAPES = {
    "a-keyword": ({"items": {"not": {}}}, lambda n: [0] * n, 1),
    "a-false-subschema": (
        {"items": {"propertyNames": False}},
        lambda n: [{f"k{i}": 0 for i in range(n)}],
        1,
    ),
    "min-contains": (
        {"items": {"contains": {"const": 1}, "minContains": 2}},
        lambda n: [[1, 0]] * n,
        2,
    ),
    "max-contains": (
        {"items": {"contains": {"const": 0}, "maxContains": 0}},
        lambda n: [[1, 0]] * n,
        2,
    ),
}


@pytest.mark.parametrize("shape", list(ERROR_SHAPES))
def test_a_judgment_making_the_most_errors_judges_and_one_more_is_unusable(shape):
    """Every error a judgment makes counts, those it drops at once included: at
    PUBLISHED_SCHEMA_MAX_ERRORS the config is judged (and refused), one error more
    makes the schema unusable for it with the cap's own fixed text."""
    items, config, per_item = ERROR_SHAPES[shape]
    schema = {"title": MARKER, "properties": {"x": items}}
    at_cap = MAX_ERRORS // per_item
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"x": config(at_cap)})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"x": config(at_cap + 1)})
    _assert_fixed(exc, ERRORS_PAST_THE_CAP_TEXT)


def test_the_cap_on_errors_ends_a_judgment_inside_its_budget():
    """The judgment stops at the error past the cap however many steps it has left."""
    schema = _sanitize_published_schema({"properties": {"x": {"items": {"not": {}}}}})
    _, steps = _published_judgment({"x": [0] * MAX_ERRORS}, schema, budget=10**9)
    assert steps * 2 < BUDGET
    with pytest.raises(device_config._ErrorsPastTheCap):
        _published_judgment({"x": [0] * (MAX_ERRORS + 1)}, schema, budget=10**9)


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
    of `"string"` (1). A level costs 22 plus twice the level below: `anyOf` 1 plus its
    2 subschemas; each branch 6: entering it 1, its `$ref` 3 (1, plus its 2 pointer
    segments, `$defs` and the name, in a reference under 64 characters), entering the
    level the `$ref` lands on 1, and the error that comes up through the `$ref` 1;
    `anyOf`'s own error 1 plus the weight of 5 (1) plus the weight of its value (5: the
    list, its two objects, their two strings). So f(levels) = 26 * 2**levels - 22.
    The root adds 14: entering the root 1, `type` 1 plus the config's 1 entry,
    `properties` 1 plus its 2 names plus the config's 1 entry, entering `vlan`'s
    subschema 1, the `$ref` 3, entering `d0` 1, and the error passing that `$ref` and
    `properties`, 1 each.
    """
    return 26 * 2**levels - 8


@pytest.mark.parametrize("levels", [1, 2, 5, 10, 13])
def test_the_fan_out_family_costs_its_derived_step_count(levels):
    assert _steps(_fan_out(levels), {"vlan": 5}) == _fan_out_steps(levels)


def _fan_out_errors(levels: int) -> int:
    """The errors the fan-out family makes for {"vlan": 5}: one at each of its
    2**levels leaves (`type`) and one at each of its 2**levels - 1 `anyOf`s."""
    return 2 ** (levels + 1) - 1


def test_the_fan_out_family_judges_below_the_budget_and_is_unusable_above_it():
    """At 13 levels the family is inside both the budget and the cap on errors; from
    14 it is past both, and the cap on errors ends the judgment first."""
    assert _fan_out_steps(13) <= BUDGET < _fan_out_steps(14)
    assert _fan_out_errors(13) <= MAX_ERRORS < _fan_out_errors(14)
    with pytest.raises(ConfigValidationError) as refused:
        _judge(_fan_out(13), {"vlan": 5})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at vlan: "
        "must match at least one of the shapes the schema allows"
    )
    for levels in (14, 18, 22, 40):
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(_fan_out(levels), {"vlan": 5})
        _assert_fixed(exc, ERRORS_PAST_THE_CAP_TEXT)


# --- Patterns: RE2, never Python's re ---------------------------------------------


@pytest.fixture
def python_re_forbidden(monkeypatch):
    """Python's `re` raises if anything calls it to match or compile a pattern by
    text while the test runs (the library's own pattern keywords call `re.search`)."""

    def _forbidden(*args, **kwargs):
        raise AssertionError("Python's re was asked to match a published pattern")

    # Not `compile`, which other code calls for its own patterns:
    # `test_no_published_pattern_is_compiled_by_python_re` covers compiling.
    for name in ("search", "match", "fullmatch", "findall", "finditer", "sub"):
        monkeypatch.setattr(re, name, _forbidden)


REPEATED_GROUP = "^(a+)+$"


def _pattern_schema(pattern: str) -> dict:
    return {"title": MARKER, "properties": {"hostname": {"type": "string", "pattern": pattern}}}


# The documented charge of one match, as literals: 4 steps, plus 1 per 256 units, a
# match being (1 + the text's UTF-8 bytes) times the program's instructions units.
def _match_steps(text_bytes: int, program: int) -> int:
    return 4 + ((1 + text_bytes) * program) // 256


# A refusal by `pattern` also costs its error: 1, plus the weight of the string (1, plus
# 1 per 64 characters), plus the weight of the pattern (1, plus 1 per 64 characters).
def _pattern_error_steps(text: str, pattern: str) -> int:
    return 1 + (1 + len(text) // 64) + (1 + len(pattern) // 64)


MATCH_PATTERNS = [REPEATED_GROUP, "^[a-z]{1,200}$", "^(?:ab|cd|ef){1,50}x$"]


@pytest.mark.parametrize("pattern", MATCH_PATTERNS)
@pytest.mark.parametrize("length", [0, 26, 40, 1000, 20_000])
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


def test_a_match_costs_at_least_four_steps():
    """A match of a short key against a small program is priced 4 steps: its units,
    (1 + 4) times a program of at most 51 instructions, come to less than 256. Each
    key of the config costs `patternProperties` 1 step for its entry and 4 for its
    match, and the descent into `true` nothing."""
    pattern = "a*"
    assert device_config._published_pattern(pattern).programsize * 5 < 256
    schema = {"patternProperties": {pattern: True}}
    one = _steps(schema, {"abcd": 0})
    assert _steps(schema, {"abcd": 0, "efgh": 0}) - one == 1 + 4
    assert _steps(schema, {f"k{i:03d}": 0 for i in range(100)}) - one == 99 * (1 + 4)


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


def _text_priced_at(steps: int, program: int) -> int:
    """The longest text length whose match is priced at most `steps` steps."""
    return ((steps - 4) * 256 + 255) // program - 1


def test_a_match_priced_at_the_cap_runs_and_one_priced_above_it_ends_the_judgment():
    """A match is priced (1 + bytes) * program // 256 + 4 steps; one at
    PATTERN_MATCH_STEP_CAP runs, one a step over it makes the schema unusable for
    that config with its own fixed text."""
    pattern = "^a+$"
    program = device_config._published_pattern(pattern).programsize
    schema = _pattern_schema(pattern)
    at_cap = _text_priced_at(MATCH_CAP, program)
    assert _match_steps(at_cap, program) == MATCH_CAP
    assert _match_steps(at_cap + 256 // program, program) == MATCH_CAP + 1
    _judge(schema, {"hostname": "a" * at_cap})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"hostname": "a" * (at_cap + 256 // program)})
    _assert_fixed(exc, MATCH_PAST_THE_CAP_TEXT)
    assert MATCH_PAST_THE_CAP_TEXT not in (BUDGET_SPENT_TEXT, CPU_CEILING_TEXT)


class _StubProgram:
    """A compiled pattern whose `search` records that it ran."""

    def __init__(self, programsize: int) -> None:
        self.programsize = programsize
        self.searched: list[str] = []

    def search(self, text: str) -> None:
        self.searched.append(text)


@pytest.mark.parametrize(
    ("programsize", "budget", "stops"),
    [(10**6, 1_000, _StepBudgetSpent), (10**8, 10**9, device_config._MatchPastTheCap)],
    ids=["past-the-budget", "past-the-cap"],
)
def test_a_match_is_charged_before_it_runs(monkeypatch, programsize, budget, stops):
    """A match whose price takes the judgment past its budget, or is over the cap,
    ends the judgment before RE2 runs: `search` is never called."""
    schema = _sanitize_published_schema(_pattern_schema("^stub$"))
    stub = _StubProgram(programsize)
    monkeypatch.setattr(device_config, "_published_pattern", lambda pattern: stub)
    with pytest.raises(stops):
        _published_judgment({"hostname": "a"}, schema, budget=budget)
    assert stub.searched == []


def test_realistic_patterns_stay_far_under_the_cap():
    """A command-line pattern over its longest line, and address patterns over their
    fields, cost a small share of PATTERN_MATCH_STEP_CAP."""
    cases = [
        (r"^(?:no )?(?:interface|ip|router|neighbor|vlan) [ -~]{0,480}$", 512),
        (
            r"^(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])(\.(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}$",
            15,
        ),
        (r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$", 17),
        (r"^[A-Za-z0-9.-]{1,253}$", 253),
    ]
    for pattern, length in cases:
        program = device_config._published_pattern(pattern).programsize
        assert _match_steps(length, program) * 8 < MATCH_CAP, pattern


def test_a_repeated_group_judges_long_texts_both_ways():
    schema = _pattern_schema(REPEATED_GROUP)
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


def test_no_published_pattern_is_compiled_by_python_re(monkeypatch):
    """Reading and judging a schema compiles none of its patterns with Python's `re`:
    not a `pattern`, not a `patternProperties` name, and not a pattern under
    `dependencies`, which only the schema check reads (its `regex` format is RE2's)."""
    compiled: list[Any] = []
    real = re.compile

    def _recording(pattern: Any, flags: int = 0) -> Any:
        compiled.append(pattern)
        return real(pattern, flags)

    monkeypatch.setattr(re, "compile", _recording)
    patterns = ["^[a-z]{1,8}$ ", "^ge-[0-9]+ $", "^dependency $"]
    schema = {
        "title": MARKER,
        "properties": {"hostname": {"type": "string", "pattern": patterns[0]}},
        "patternProperties": {patterns[1]: {"type": "integer"}},
        "dependencies": {"hostname": {"pattern": patterns[2]}},
    }
    device_config._READ_MEMO.clear()
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"hostname": "abc", "ge-1 ": "x"})
    assert not set(compiled) & set(patterns)


def test_every_pattern_a_key_matches_applies_and_any_one_covers_it():
    """Two `patternProperties` names that both match a key each judge its value, and
    a key either one matches is not an additional field."""
    schema = {
        "title": MARKER,
        "type": "object",
        "patternProperties": {"^a": {"type": "integer"}, "b$": {"minimum": 5}},
        "additionalProperties": False,
    }
    _judge(schema, {"ab": 7, "xb": 9, "ax": 1})
    cases = {
        "ab": (3, "at ab: must be at least 5"),
        "ax": ("x", "at ax: must be of type integer"),
        "xc": (1, "at the top level: does not allow the field 'xc'"),
    }
    for key, (value, rule) in cases.items():
        with pytest.raises(ConfigValidationError) as refused:
            _judge(schema, {"ab": 7, key: value})
        assert str(refused.value) == f"device 'r1': config failed schema validation {rule}"
    assert _published_verdict(schema, {"ab": 3}) == _library_verdict(schema, {"ab": 3})
    assert _published_verdict(schema, {"xb": 9}) == _library_verdict(schema, {"xb": 9}) is None


def test_the_refusal_text_names_the_keys_re2_refuses_and_the_registry_keeps_re():
    """The refused fields are found with the engine of the path: RE2 for a published
    schema (both keys refused; from the judgment's own error, or matched again for an
    error the published validator did not make), Python's `re` for the registry's
    (only `b`)."""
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
    # The same error, which the published validator did not make, read as a published
    # schema's: its fields are matched again with RE2.
    assert schema_error_text(error, show_schema_values=False) == (
        "at the top level: does not allow the fields 'a\\n', 'b'"
    )


def test_the_refusal_text_names_the_refused_fields_without_matching_again(monkeypatch):
    """The judgment's own matches decide which fields `additionalProperties: false`
    refused, and the refusal text names those, in the config's order: it matches no
    pattern after the judgment (a search would fail this test)."""
    schema = {
        "title": MARKER,
        "type": "object",
        "patternProperties": {"^a": {}, "^b": {}},
        "additionalProperties": False,
    }
    config = {"z": 1, "a1": 2, "y": 3, "b1": 4, "x": 5}
    sanitized = _sanitize_published_schema(schema)
    reference = _library_verdict(schema, config)
    matched: list[tuple[str, str]] = []
    real = device_config._counted_match

    def _counting(pattern: str, text: str) -> bool:
        matched.append((pattern, text))
        return real(pattern, text)

    def _forbidden(*args: Any) -> bool:
        raise AssertionError("the refusal text matched a pattern")

    monkeypatch.setattr(device_config, "_counted_match", _counting)
    monkeypatch.setattr(device_config, "_published_search", _forbidden)
    error, _ = _published_judgment(config, sanitized, budget=10**9)
    during = len(matched)
    assert schema_error_text(error, show_schema_values=False) == (
        "at the top level: does not allow the fields 'z', 'y', 'x'"
    )
    assert len(matched) == during
    with pytest.raises(ConfigValidationError) as refused:
        _judge(schema, config)
    assert str(refused.value).endswith("does not allow the fields 'z', 'y', 'x'")
    assert reference == "at the top level: does not allow the fields 'z', 'y', 'x'"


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
@pytest.mark.parametrize(
    "where", ["pattern", "pattern-property", "behind-a-ref", "under-dependencies"]
)
@pytest.mark.parametrize("config", [{"hostname": "a"}, {"vlan": 1}], ids=["reaches", "misses"])
def test_a_pattern_outside_the_supported_syntax_makes_the_schema_unusable(pattern, where, config):
    re.compile(pattern)  # Python's re takes it: the refusal is RE2's.
    if where == "pattern":
        schema = _pattern_schema(pattern)
    elif where == "pattern-property":
        schema = {"title": MARKER, "patternProperties": {pattern: {}}}
    elif where == "under-dependencies":
        # A place only the schema check reads, never the judgment: the check tests
        # each pattern it reads with RE2.
        schema = {"title": MARKER, "dependencies": {"hostname": {"pattern": pattern}}}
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
    before its size is weighed against the instruction limit."""
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_pattern_schema("(?:\\pL){100}0"), {"hostname": "a"})
    _assert_fixed(exc, PATTERN_OUTSIDE_SUPPORTED_SYNTAX)


@pytest.fixture
def compiles(monkeypatch):
    """The patterns RE2 compiles for HERD while the test runs, in order."""
    compiled: list[str] = []
    real = device_config._RE2_PATTERN_CLASS

    def _recording(pattern: str, options: Any) -> Any:
        compiled.append(pattern)
        return real(pattern, options)

    monkeypatch.setattr(device_config, "_RE2_PATTERN_CLASS", _recording)
    device_config._published_pattern.cache_clear()
    yield compiled
    device_config._published_pattern.cache_clear()


def test_the_compiled_pattern_cache_keeps_the_64_most_recent_patterns():
    """After 65 distinct patterns, the 65th and the 2nd are the programs compiled
    first, and the 1st is a program compiled again."""
    device_config._published_pattern.cache_clear()
    patterns = [f"^cached-{i}$" for i in range(65)]
    programs = [device_config._published_pattern(pattern) for pattern in patterns]
    assert device_config._published_pattern(patterns[64]) is programs[64]
    assert device_config._published_pattern(patterns[1]) is programs[1]
    again = device_config._published_pattern(patterns[0])
    assert again is not programs[0]
    assert again.search("cached-0") is not None
    device_config._published_pattern.cache_clear()


def test_no_other_cache_holds_a_published_pattern():
    """Reading and judging a schema leave the RE2 module's own compile cache as it
    was: the compiled-pattern cache above is the only one."""
    re2_cache = device_config.re2._Regexp._make
    before = re2_cache.cache_info()
    schema = {
        "title": MARKER,
        "properties": {"hostname": {"pattern": "^own-cache-[a-z]+$"}},
        "patternProperties": {"^own-cache-key$": {}},
        "dependencies": {"hostname": {"pattern": "^own-cache-check$"}},
    }
    device_config._READ_MEMO.clear()
    _judge(schema, {"hostname": "own-cache-abc", "own-cache-key": 1})
    after = re2_cache.cache_info()
    assert (after.hits, after.misses, after.currsize) == (
        before.hits,
        before.misses,
        before.currsize,
    )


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


def _named_patterns(instructions: list[int], first: str) -> list[str]:
    """Distinct patterns compiling to exactly `instructions` each (`c{n}` is n + 4),
    each starting with its own two letters after `first`."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    return [f"{first}{letters[i]}{{{n - 5}}}" for i, n in enumerate(instructions)]


def _judged_and_checked(judged: list[str], checked: list[str]) -> dict:
    """`judged` as `patternProperties` names the judgment matches; `checked` as
    `pattern` values under `dependencies`, which only the schema check reads."""
    return {
        "title": MARKER,
        "patternProperties": {pattern: {} for pattern in judged},
        "dependencies": {f"d{i}": {"pattern": pattern} for i, pattern in enumerate(checked)},
    }


def test_one_instruction_count_covers_every_pattern_the_read_compiles():
    """The patterns the judgment matches and the patterns only the schema check reads
    come out of one count per read: 10 of each at 1,000 instructions read, and one
    more pattern of 5 instructions in either place makes the schema unusable. A
    pattern in both places is counted once."""
    judged = _named_patterns([1000] * 10, "j")
    checked = _named_patterns([1000] * 10, "c")
    assert [device_config._published_pattern(p).programsize for p in judged + checked] == (
        [1000] * 20
    )
    device_config._READ_MEMO.clear()
    _judge(_judged_and_checked(judged, checked), {"vlan": 1})
    _judge(_judged_and_checked(judged, judged + checked), {"vlan": 1})
    for more_judged, more_checked in (([], ["zz{1}"]), (["zz{1}"], [])):
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(_judged_and_checked(judged + more_judged, checked + more_checked), {"vlan": 1})
        _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)
    only_checked = _named_patterns([1000] * 20, "o") + ["zz{1}"]
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_judged_and_checked([], only_checked), {"vlan": 1})
    _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)


def test_one_instruction_count_covers_patterns_behind_a_ref_and_under_dependencies():
    """Three patterns of about 4,000 instructions under a key HERD does not know,
    reached by `$ref`s, and three more under `dependencies`, which only the schema
    check reads: either three read, all six pass the limit in one count."""
    patterns = [f".{{{500 + i}}}" for i in range(6)]
    sizes = [device_config._published_pattern(p).programsize for p in patterns]
    assert sum(sizes[:3]) <= INSTRUCTIONS < sum(sizes)
    assert sum(sizes[3:]) <= INSTRUCTIONS

    def schema(behind_refs: list[str], under_dependencies: list[str]) -> dict:
        return {
            "title": MARKER,
            "x-lib": {f"l{i}": {"pattern": p} for i, p in enumerate(behind_refs)},
            "properties": {f"p{i}": {"$ref": f"#/x-lib/l{i}"} for i in range(len(behind_refs))},
            "dependencies": {f"d{i}": {"pattern": p} for i, p in enumerate(under_dependencies)},
        }

    device_config._READ_MEMO.clear()
    _judge(schema(patterns[:3], []), {"vlan": 1})
    _judge(schema([], patterns[3:]), {"vlan": 1})
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema(patterns[:3], patterns[3:]), {"vlan": 1})
    _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)


def test_reading_a_pattern_re2_refuses_writes_nothing_to_stderr(capfd):
    """RE2 is built not to log: a pattern it refuses, which a driver wrote, never
    reaches the process's standard error (or its standard output)."""
    device_config._READ_MEMO.clear()
    device_config._published_pattern.cache_clear()
    capfd.readouterr()
    for pattern in ("(?<=" + MARKER + ")x", MARKER + "(", "[" + MARKER):
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(_pattern_schema(pattern), {"hostname": "a"})
        _assert_fixed(exc, PATTERN_OUTSIDE_SUPPORTED_SYNTAX)
    assert capfd.readouterr() == ("", "")


def test_the_read_compiles_nothing_past_the_count(compiles):
    """The schema check stops at the pattern that takes the count past the limit:
    with 23 patterns of 1,000 instructions, whatever order the check reads them in,
    the 21st compiled passes the limit and the other two are never compiled."""
    checked = _named_patterns([1000] * 23, "n")
    device_config._READ_MEMO.clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_judged_and_checked([], checked), {"vlan": 1})
    _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)
    assert len(compiles) == 21


# --- The read's processor-time ceiling ----------------------------------------------


class _ReadClock:
    """A read's processor-time clock the test drives: it stands still, and moves on
    by `cost` each time RE2 compiles a pattern for HERD and by whatever a step the
    test wraps adds. `compiled` lists the patterns compiled, in order. Every reading
    is a multiple of a power of two, so it is exact."""

    def __init__(self, cost: float) -> None:
        self.now = 0.0
        self.cost = cost
        self.compiled: list[str] = []
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.now


@pytest.fixture
def read_clock(monkeypatch):
    """Install a `_ReadClock` whose compiles cost `cost` seconds each, with no
    compiled program and no read in the caches."""

    def install(cost: float) -> _ReadClock:
        clock = _ReadClock(cost)
        real = device_config._RE2_PATTERN_CLASS

        def _compiling(pattern: str, options: Any) -> Any:
            clock.compiled.append(pattern)
            clock.now += clock.cost
            return real(pattern, options)

        monkeypatch.setattr(device_config, "_RE2_PATTERN_CLASS", _compiling)
        monkeypatch.setattr(device_config, "_read_cpu_clock", clock)
        device_config._published_pattern.cache_clear()
        device_config._READ_MEMO.clear()
        return clock

    yield install
    device_config._published_pattern.cache_clear()
    device_config._READ_MEMO.clear()


def _judged_patterns(count: int) -> dict:
    return {
        "title": MARKER,
        "properties": {f"p{i:02d}": {"pattern": f"^read-{i:02d}$"} for i in range(count)},
    }


def _checked_patterns(count: int) -> dict:
    return {
        "title": MARKER,
        "dependencies": {f"d{i:02d}": {"pattern": f"^read-{i:02d}$"} for i in range(count)},
    }


@pytest.mark.parametrize(
    "build", [_judged_patterns, _checked_patterns], ids=["judged", "only-checked"]
)
def test_a_read_past_its_ceiling_is_unusable_and_compiles_nothing_after(read_clock, build):
    """With each compile costing an eighth of the one-second ceiling, a schema of 8
    patterns reads (its last reading is the ceiling itself, which the clock must
    pass), and one of 20 is unusable with the read ceiling's fixed text: the 9th
    compile passes the ceiling and is the last, whether the judgment or only the
    schema check reads the patterns (the check reads them in no fixed order). The
    refusal is the read's answer for that text, as every read refusal is: read
    again, it compiles nothing."""
    clock = read_clock(READ_CPU_SECONDS / 8)
    _judge(build(8), {"vlan": 1})
    assert len(clock.compiled) == 8
    device_config._published_pattern.cache_clear()
    clock.compiled.clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(build(20), {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)
    assert len(set(clock.compiled)) == len(clock.compiled) == 9
    assert set(clock.compiled) <= {f"^read-{i:02d}$" for i in range(20)}
    device_config._published_pattern.cache_clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(build(20), {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)
    assert len(clock.compiled) == 9


def test_the_read_ceiling_counts_from_the_reads_start(read_clock):
    """A thread clock already far along changes nothing: the ceiling counts from the
    reading the read starts with."""
    clock = read_clock(READ_CPU_SECONDS / 8)
    clock.now = 2.0**30
    _judge(_judged_patterns(8), {"vlan": 1})
    device_config._published_pattern.cache_clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_judged_patterns(9), {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)


@pytest.mark.parametrize("step", ["cleaning", "check"])
def test_the_read_reads_its_clock_after_the_cleaning_and_after_the_schema_check(
    read_clock, monkeypatch, step
):
    """A step that brings the clock exactly to the ceiling reads on; one that takes
    it past refuses the schema with the read ceiling's text. Past the ceiling after
    the cleaning, nothing is compiled and the schema check never runs."""
    clock = read_clock(0.0)
    checks: list[Any] = []
    real_clean = device_config._clean_published_schema
    real_check = jsonschema.Draft202012Validator.check_schema
    spent = {"cleaning": 0.0, "check": 0.0}

    def _cleaning(schema: Any) -> Any:
        cleaned = real_clean(schema)
        clock.now += spent["cleaning"]
        return cleaned

    def _checking(schema: Any, format_checker: Any = None) -> None:
        checks.append(schema)
        real_check(schema, format_checker=format_checker)
        clock.now += spent["check"]

    monkeypatch.setattr(device_config, "_clean_published_schema", _cleaning)
    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", staticmethod(_checking))
    schema = _judged_patterns(3)
    spent[step] = READ_CPU_SECONDS
    _judge(schema, {"vlan": 1})
    assert len(checks) == 1
    device_config._READ_MEMO.clear()
    device_config._published_pattern.cache_clear()
    clock.now, clock.compiled, checks[:] = 0.0, [], []
    spent[step] = READ_CPU_SECONDS + 2.0**-10
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)
    if step == "cleaning":
        assert (clock.compiled, checks) == ([], [])
    else:
        assert len(clock.compiled) == 3
        assert len(checks) == 1


def test_a_read_refused_on_its_own_step_keeps_that_steps_text(read_clock):
    """A compile that takes the clock past the ceiling and fails on its own answers
    with its own text: a pattern RE2 refuses, and the 21st pattern of 1,000
    instructions, which passes the instruction limit as its compile passes the
    ceiling (each compile costing 25/512 of a second: 20 come to under the ceiling,
    21 to over it). The clock is read after a step that succeeds."""
    read_clock(READ_CPU_SECONDS * 2)
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_pattern_schema("(?<=a)b"), {"hostname": "a"})
    _assert_fixed(exc, PATTERN_OUTSIDE_SUPPORTED_SYNTAX)
    clock = read_clock(READ_CPU_SECONDS * 25 / 512)
    with pytest.raises(PublishedSchemaError) as exc:
        _judge({"title": MARKER, "patternProperties": _patterns_of([1000] * 21)}, {"vlan": 1})
    _assert_fixed(exc, PATTERNS_PAST_THE_LIMIT)
    assert len(clock.compiled) == 21
    assert clock.now > READ_CPU_SECONDS


def test_nothing_a_read_past_its_ceiling_makes_is_held_after_the_call(read_clock):
    """With the cycle collector off, a read the ceiling ends, inside the schema check
    or between compiles, leaves nothing for the collector to find."""
    read_clock(READ_CPU_SECONDS / 8)
    gc.collect()
    gc.disable()
    try:
        for build in (_judged_patterns, _checked_patterns):
            with pytest.raises(PublishedSchemaError) as exc:
                _judge(build(20), {"vlan": 1})
            _assert_fixed(exc, READ_CEILING_TEXT)
            del exc
        found = gc.collect()
    finally:
        gc.enable()
    assert found == 0


@pytest.fixture
def checks_run(monkeypatch):
    """The schemas the schema check is run on, in order."""
    runs: list[Any] = []
    real = jsonschema.Draft202012Validator.check_schema

    def _checking(schema: Any, format_checker: Any = None) -> None:
        runs.append(schema)
        real(schema, format_checker=format_checker)

    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", staticmethod(_checking))
    return runs


PATTERN_FREE = {"title": MARKER, "properties": {"vlan": {"type": "integer"}}}


def test_one_compile_past_the_ceiling_is_refused_before_the_schema_check(read_clock, checks_run):
    """The clock is read after the compile, also of a schema's only pattern: a compile
    that brings the clock to the ceiling reads on and the check runs; one that takes it
    past refuses the schema, and the check never runs. The read reads its clock at its
    start, after the cleaning, after the compile, and after the check, and at no other
    time."""
    clock = read_clock(READ_CPU_SECONDS)
    _judge(_judged_patterns(1), {"vlan": 1})
    assert (len(clock.compiled), len(checks_run), clock.reads) == (1, 1, 4)
    device_config._READ_MEMO.clear()
    device_config._published_pattern.cache_clear()
    clock = read_clock(READ_CPU_SECONDS + 2.0**-10)
    checks_run.clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_judged_patterns(1), {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)
    assert (len(clock.compiled), checks_run, clock.reads) == (1, [], 3)


@pytest.mark.parametrize("step", ["cleaning", "check"])
def test_a_pattern_free_schema_is_held_to_the_read_ceiling(read_clock, monkeypatch, step):
    """A schema with no pattern anywhere reads the clock after the cleaning and after
    the schema check too: a step that takes the clock past the ceiling refuses it (past
    it after the cleaning, the check never runs), one that brings it to the ceiling
    reads on."""
    clock = read_clock(0.0)
    real_clean = device_config._clean_published_schema
    real_check = jsonschema.Draft202012Validator.check_schema
    spent = {"cleaning": 0.0, "check": 0.0}
    checks: list[Any] = []

    def _cleaning(schema: Any) -> Any:
        cleaned = real_clean(schema)
        clock.now += spent["cleaning"]
        return cleaned

    def _checking(schema: Any, format_checker: Any = None) -> None:
        checks.append(schema)
        real_check(schema, format_checker=format_checker)
        clock.now += spent["check"]

    monkeypatch.setattr(device_config, "_clean_published_schema", _cleaning)
    monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", staticmethod(_checking))
    spent[step] = READ_CPU_SECONDS
    _judge(PATTERN_FREE, {"vlan": 1})
    assert len(checks) == 1
    device_config._READ_MEMO.clear()
    clock.now, checks[:] = 0.0, []
    spent[step] = READ_CPU_SECONDS + 2.0**-10
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(PATTERN_FREE, {"vlan": 1})
    _assert_fixed(exc, READ_CEILING_TEXT)
    assert clock.compiled == []
    assert len(checks) == (0 if step == "cleaning" else 1)


@pytest.mark.parametrize(
    ("raised", "text"),
    [
        (
            None,
            "published schema uses a non-local $ref; remote references are forbidden",
        ),
        (ValueError, "published schema could not be read (ValueError)"),
    ],
    ids=["its-own-refusal", "an-error"],
)
def test_a_cleaning_refusal_past_the_ceiling_keeps_its_own_text(
    read_clock, monkeypatch, checks_run, raised, text
):
    """A cleaning that fails on its own answers with its own text even when it has
    taken the clock past the ceiling: the ceiling is read only after a cleaning that
    succeeds."""
    clock = read_clock(0.0)
    real_clean = device_config._clean_published_schema

    def _cleaning(schema: Any) -> Any:
        clock.now += READ_CPU_SECONDS * 2
        if raised is not None:
            raise raised("x")
        return real_clean(schema)

    monkeypatch.setattr(device_config, "_clean_published_schema", _cleaning)
    schema = {"title": MARKER, "properties": {"vlan": {"$ref": "https://example.invalid/s"}}}
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"vlan": 1})
    _assert_fixed(exc, text)
    assert (clock.compiled, checks_run) == ([], [])


# --- Arrays the meta-schema requires to hold distinct strings ------------------------

NOT_VALID = "published schema is not a valid JSON Schema (draft 2020-12)"
_META = "https://json-schema.org/draft/2020-12/"


def _meta_document(uri: str) -> dict:
    return jsonschema.validators.SPECIFICATIONS.contents(_META + uri)


def _meta_resolved(node: Any, document: dict) -> Any:
    """`node` with a `$ref` into a draft 2020-12 meta-schema followed, once per hop."""
    while isinstance(node, dict) and "$ref" in node:
        target, _, pointer = node["$ref"].partition("#")
        if target:
            document = _meta_document(target)
        node = document
        for part in [p for p in pointer.split("/") if p]:
            node = node[part]
    return node


def _distinct_strings(node: Any, document: dict) -> bool:
    """Whether a meta-schema subschema requires an array of distinct strings, or one
    of its `anyOf` branches does."""
    node = _meta_resolved(node, document)
    if not isinstance(node, dict):
        return False
    if any(_distinct_strings(branch, document) for branch in node.get("anyOf", [])):
        return True
    items = _meta_resolved(node.get("items"), document)
    strings = isinstance(items, dict) and (
        items.get("type") == "string"
        or all(isinstance(value, str) for value in items.get("enum", [None]))
    )
    return node.get("uniqueItems") is True and strings


def _holds_meta(node: Any, document: dict) -> bool:
    """Whether a meta-schema subschema is the meta-schema itself (`$dynamicRef`
    `#meta`), or one of its `anyOf` branches is."""
    if not isinstance(node, dict):
        return False
    if node.get("$dynamicRef") == "#meta":
        return True
    return any(_holds_meta(branch, document) for branch in node.get("anyOf", []))


def _meta_places() -> dict[str, set[str]]:
    """From the draft 2020-12 meta-schemas the library ships: the keywords whose value,
    or each of whose member values, the check reads as an array of distinct strings or
    as a schema, and those whose items it reads as schemas."""
    places: dict[str, set[str]] = {
        "strings": set(),
        "member strings": set(),
        "schema": set(),
        "schema list": set(),
        "schema map": set(),
    }
    documents = [_meta_document("schema")] + [
        _meta_document(f"meta/{name}")
        for name in (
            "core",
            "applicator",
            "unevaluated",
            "validation",
            "meta-data",
            "format-annotation",
            "content",
        )
    ]
    for document in documents:
        for keyword, node in document["properties"].items():
            if not isinstance(node, dict):
                continue
            members = node.get("additionalProperties")
            if _distinct_strings(node, document):
                places["strings"].add(keyword)
            if _distinct_strings(members, document):
                places["member strings"].add(keyword)
            if _holds_meta(node, document):
                places["schema"].add(keyword)
            if _holds_meta(members, document):
                places["schema map"].add(keyword)
            resolved = _meta_resolved(node, document)
            if node.get("$ref") and _holds_meta(resolved.get("items"), document):
                places["schema list"].add(keyword)
    return places


def test_the_places_the_check_reads_are_the_meta_schemas_own():
    """The keywords `_schema_to_check` walks and replaces at are derived here from the
    meta-schemas the library ships: `uniqueItems` over strings at `type` and
    `required`, and at each member of `dependentRequired` and `dependencies`; and the
    subschema keywords the check enters."""
    places = _meta_places()
    assert places["strings"] == device_config._STRING_SET_KEYWORDS == {"type", "required"}
    assert places["member strings"] == device_config._STRING_SET_MAP_KEYWORDS
    assert places["member strings"] == {"dependentRequired", "dependencies"}
    assert places["schema"] == device_config._SUBSCHEMA_VALUE_KEYWORDS
    assert places["schema list"] == device_config._SUBSCHEMA_LIST_KEYWORDS
    assert places["schema map"] == device_config._CHECKED_SUBSCHEMA_MAP_KEYWORDS


def _at_each_place(value: Any) -> dict[str, dict]:
    """A schema holding `value` at each place the meta-schema requires distinct
    strings, in each kind of schema the check reads."""
    out: dict[str, dict] = {
        "type": {"type": value},
        "required": {"required": value},
        "dependentRequired": {"dependentRequired": {"a": ["b"], "k": value}},
        "dependencies-array": {"dependencies": {"k": value}},
        "dependencies-member-type": {"dependencies": {"k": {"type": value}}},
        "dependencies-member-dependentRequired": {
            "dependencies": {"k": {"dependentRequired": {"q": value}}}
        },
        "two-levels": {"properties": {"p": {"items": {"anyOf": [{}, {"required": value}]}}}},
    }
    for keyword in sorted(device_config._SUBSCHEMA_VALUE_KEYWORDS):
        out[f"{keyword}-type"] = {keyword: {"type": value}}
    for keyword in sorted(device_config._SUBSCHEMA_LIST_KEYWORDS):
        out[f"{keyword}-type"] = {keyword: [{}, {"type": value}]}
    for keyword in sorted(device_config._CHECKED_SUBSCHEMA_MAP_KEYWORDS):
        out[f"{keyword}-dependencies"] = {keyword: {"m": {"dependencies": {"z": value}}}}
    return {name: {"title": MARKER, **schema} for name, schema in out.items()}


@pytest.fixture
def compared(monkeypatch):
    """The arrays the library's `uniqueItems` compares, in order."""
    lists: list[Any] = []
    real = jsonschema._keywords.uniq

    def _recording(container: Any) -> Any:
        lists.append(container)
        return real(container)

    monkeypatch.setattr(jsonschema._keywords, "uniq", _recording)
    return lists


NOT_STRINGS = [
    [True, [1000], [1001]],
    ["string", None],
    [1, True],
    [[1], [1], {"a": 1}],
    [1.5, "integer"],
]


@pytest.mark.parametrize("place", sorted(_at_each_place([1])))
def test_the_check_never_compares_an_array_holding_a_non_string(compared, place):
    """At every place, an array holding an item that is not a string is refused as not
    a valid schema without the library comparing its items; an array of strings is
    compared (in sorted order), and judged as the library judges it."""
    for value in NOT_STRINGS:
        device_config._READ_MEMO.clear()
        with pytest.raises(PublishedSchemaError) as exc:
            _judge(_at_each_place(value)[place], {"vlan": 1})
        _assert_fixed(exc, NOT_VALID)
    assert all(array == [None] or all(isinstance(i, str) for i in array) for array in compared)
    device_config._READ_MEMO.clear()
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_at_each_place(["string", "string"])[place], {"vlan": 1})
    _assert_fixed(exc, NOT_VALID)
    assert ["string", "string"] in compared


def _check_places() -> list[tuple[str, dict]]:
    """Schemas aimed at the places the meta-schema requires distinct strings: strings,
    non-strings, mixed, nested, empty, duplicates, values that are not arrays, at each
    place, alone and with a pattern only the schema check reads (one RE2 refuses, in
    the same `dependencies` member, in an earlier one, or one RE2 takes), with an
    error before or after, and places the check does not read as a schema."""
    values = {
        "strings": ["string", "integer"],
        "duplicate-strings": ["string", "string"],
        "other-strings": ["a", "b"],
        "empty": [],
        "int": [1],
        "true": [True],
        "null-last": ["a", "b", None],
        "one-and-true": [1, True],
        "nested-duplicates": [[1], [1], True],
        "nested": [True] + [[1000 + i] for i in range(20)],
        "scalar": "string",
        "number": 5,
        "object": {"a": 1},
    }
    extras: dict[str, Callable[[dict], dict]] = {
        "alone": lambda s: s,
        "refused-pattern-in-a-later-member": lambda s: {
            **s,
            "dependencies": {**s.get("dependencies", {}), "zz": {"pattern": "(?=x)"}},
        },
        "refused-pattern-in-an-earlier-member": lambda s: {
            **s,
            "dependencies": {"aa": {"pattern": "(?<=x)"}, **s.get("dependencies", {})},
        },
        "taken-pattern": lambda s: {
            **s,
            "dependencies": {"aa": {"pattern": "^a$"}, **s.get("dependencies", {})},
        },
        "error-before": lambda s: {"minLength": -1, **s},
        "error-after": lambda s: {**s, "maxItems": "x"},
    }
    out = []
    for value_name, value in values.items():
        for place, schema in _at_each_place(value).items():
            for extra_name, extra in extras.items():
                if not isinstance(schema.get("dependencies", {}), dict):
                    continue
                out.append((f"{value_name}|{place}|{extra_name}", extra(schema)))
        for name, schema in {
            "const": {"const": {"type": value}},
            "unknown-key": {"x-k": {"required": value}},
            "property-names": {"properties": {"type": {}, "required": {}}},
            "items-list": {"items": [{"type": value}]},
        }.items():
            out.append((f"{value_name}|{name}", {"title": MARKER, **schema}))
    return out


def _the_check_on_the_schema_itself(text: str) -> tuple[str | None, str | None]:
    """What the read answers when the library's check reads the cleaned schema itself:
    the cleaning, the judged patterns compiled in sorted order through one count, then
    the check with HERD's formats, each refusal mapped to the read's text."""
    read = device_config._ReadPatterns(lambda: 0.0)
    try:
        cleaned, schemas = device_config._clean_published_schema(json.loads(text))
    except PublishedSchemaError as exc:
        return None, str(exc)
    patterns: set[str] = set()
    for node in schemas:
        if isinstance(node.get("pattern"), str):
            patterns.add(node["pattern"])
        if isinstance(node.get("patternProperties"), dict):
            patterns.update(name for name in node["patternProperties"] if isinstance(name, str))
    for pattern in sorted(patterns):
        refusal = read.add(pattern)
        if refusal is not None:
            return None, refusal
    try:
        jsonschema.Draft202012Validator.check_schema(
            cleaned, format_checker=device_config._schema_check_formats(read)
        )
    except device_config._PatternRefused as exc:
        return None, exc.text
    except jsonschema.exceptions.SchemaError:
        return None, NOT_VALID
    return json.dumps(cleaned), None


def test_the_check_answers_as_it_answers_the_schema_itself(monkeypatch):
    """The read answers every aimed schema exactly as the library's check on the
    cleaned schema itself does, verdict and text alike, a pattern the check refuses
    before or after the array included."""
    monkeypatch.setattr(device_config, "_read_cpu_clock", lambda: 0.0)
    differences = []
    outcomes = set()
    for name, schema in _check_places():
        text, problem = device_config.published_schema_text(schema)
        assert problem is None, name
        device_config._published_pattern.cache_clear()
        answer = device_config._read_published_uncached(text)
        device_config._published_pattern.cache_clear()
        itself = _the_check_on_the_schema_itself(text)
        outcomes.add(answer[1])
        if answer != itself:
            differences.append((name, answer[1], itself[1]))
    assert differences == []
    assert outcomes == {None, NOT_VALID, PATTERN_OUTSIDE_SUPPORTED_SYNTAX}


def test_the_cleaned_schema_keeps_its_own_arrays(monkeypatch):
    """The check reads a copy: the schema the read keeps is the cleaned one, never the
    copy, and the cleaned one is left as it was."""
    seen: list[Any] = []
    real = device_config._schema_to_check

    def _recording(cleaned: Any) -> Any:
        before = json.dumps(cleaned)
        checked = real(cleaned)
        seen.append((before, json.dumps(cleaned), checked is cleaned, checked))
        return checked

    monkeypatch.setattr(device_config, "_schema_to_check", _recording)
    schema = {"title": MARKER, "dependencies": {"k": [1, True]}, "required": ["a", "b"]}
    with pytest.raises(PublishedSchemaError):
        _judge(schema, {"vlan": 1})
    ((before, after, same, checked),) = seen
    assert before == after == json.dumps(schema)
    assert not same
    assert checked == {"title": MARKER, "dependencies": {"k": [None]}, "required": ["a", "b"]}
    seen.clear()
    device_config._READ_MEMO.clear()
    _judge({"title": MARKER, "required": ["vlan"], "type": ["object", "null"]}, {"vlan": 1})
    assert seen[0][2] is True


def test_nothing_a_refusal_of_the_copy_makes_is_held_after_the_call():
    """With the cycle collector off, a read refused for an array holding a non-string
    leaves nothing for the collector to find."""
    gc.collect()
    gc.disable()
    try:
        for value in NOT_STRINGS:
            device_config._READ_MEMO.clear()
            with pytest.raises(PublishedSchemaError) as exc:
                _judge({"title": MARKER, "dependencies": {"k": {"type": value}}}, {"vlan": 1})
            _assert_fixed(exc, NOT_VALID)
            del exc
        found = gc.collect()
    finally:
        gc.enable()
    assert found == 0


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
        ({"properties": {"x": {"uniqueItems": True}}}, {"x": [{"a": i} for i in range(500)]}),
        ({"properties": {"x": {"items": {"allOf": [{}] * 190}}}}, {"x": [0] * 2000}),
        ({"properties": {"x": {"items": True, "contains": {}}}}, {"x": [0] * 150_000}),
        ({"properties": {"x": {"items": {"const": ["A" * 1000] * 60}}}}, {"x": [0] * 1000}),
        ({"properties": {"x": {"type": "integer"}}}, {"x": "A" * 64 * BUDGET}),
        ({"properties": {"x": {"items": {}}}}, {"x": [0] * (BUDGET // 2)}),
    ],
    ids=[
        "unique-items-pairs",
        "items-of-a-long-allof",
        "a-long-list",
        "a-long-const",
        "an-error-showing-a-long-value",
        "entering-a-subschema-per-item",
    ],
)
def test_work_that_grows_with_a_value_is_counted(schema, config):
    with pytest.raises(PublishedSchemaError) as exc:
        _judge({"title": MARKER, **schema}, config)
    _assert_fixed(exc, BUDGET_SPENT_TEXT)


@pytest.mark.parametrize("count", [0, 1, 50])
def test_unique_items_costs_the_list_times_its_weight_only_when_true(count):
    """`uniqueItems: true` costs 1, plus the list's length times its weight;
    `uniqueItems: false` checks nothing and costs 1 plus the list's length, like any
    other keyword."""
    items = [{"a": i} for i in range(count)]
    weight = 1 + 2 * count

    def steps(unique: bool) -> int:
        return _steps({"properties": {"x": {"uniqueItems": unique}}}, {"x": items})

    def empty(unique: bool) -> int:
        return _steps({"properties": {"x": {"uniqueItems": unique}}}, {"x": []})

    assert steps(False) - empty(False) == count
    assert steps(True) - empty(True) == count * weight


UNIQUE_SCHEMA = {"properties": {"x": {"uniqueItems": True}}}
# Lists of 200 distinct items that sort, and twins of the same weight and steps that
# do not (a `None` among numbers, `[None]` among lists of numbers), whose items
# `uniqueItems` compares pair by pair: 200 * 199 / 2 = 19,900 comparisons.
UNIQUE_TWINS = {
    "items-of-weight-1": (list(range(200)), [None, *range(199)], 1),
    "items-of-weight-2": ([[i] for i in range(200)], [[None]] + [[i] for i in range(199)], 2),
}


@pytest.mark.parametrize("twins", list(UNIQUE_TWINS))
def test_unique_items_reads_the_clock_while_it_compares_items_that_do_not_sort(twins):
    """The two lists cost the same steps, so the charges read the clock the same
    number of times; comparing the list that does not sort reads it once more per
    4,096 units of comparison, a comparison being the weight of its later item."""
    sorts, unsorted, weight = UNIQUE_TWINS[twins]
    assert _steps(UNIQUE_SCHEMA, {"x": sorts}) == _steps(UNIQUE_SCHEMA, {"x": unsorted})
    by_charges = _checks(UNIQUE_SCHEMA, {"x": sorts}, 0.0).reads
    compared = _checks(UNIQUE_SCHEMA, {"x": unsorted}, 0.0).reads
    assert compared - by_charges == 19_900 * weight // 4096


def test_unique_items_stops_at_the_ceiling_while_it_compares():
    """With a ceiling the list that sorts stays inside, the twin that does not stops
    with _CpuCeilingPassed at the first reading its comparisons make."""
    sorts, unsorted, _ = UNIQUE_TWINS["items-of-weight-1"]
    schema = _sanitize_published_schema(UNIQUE_SCHEMA)
    reads = _checks(UNIQUE_SCHEMA, {"x": sorts}, 0.0).reads
    ceiling = reads - 0.5
    _published_judgment({"x": sorts}, schema, budget=10**9, cpu_seconds=ceiling, clock=_Clock(1.0))
    with pytest.raises(_CpuCeilingPassed):
        _published_judgment(
            {"x": unsorted}, schema, budget=10**9, cpu_seconds=ceiling, clock=_Clock(1.0)
        )


UNIQUE_CASES = [
    [],
    [1],
    [1, 1],
    [1, True],
    [0, False],
    [1.0, 1],
    [None, None],
    [None, 0],
    ["a", "a"],
    ["a", 1, "a"],
    [[1], [1]],
    [[1], [True]],
    [[0, False], [0, 0]],
    [{"a": 1}, {"a": 1}],
    [{"a": 1}, {"a": True}],
    [{"a": [1, 2]}, {"a": [1, 2]}],
    [{"a": 1}, [1], {"a": 1}],
    [{"a": {"b": None}}, {"a": {"b": 0}}],
    [True, False, None, "x", 0, 1],
    [[None], [0], [None]],
    # A boolean among numbers does not sort with them, so it is told apart from 1 and
    # 0 on the path that compares pair by pair, and the repeated item is found.
    [1, True, 1],
    [True, 1, True],
    [0, False, 0],
    [False, 0, False],
    [1.0, True, 1],
    # Lists that sort, whose repeated items are an adjacent pair after the first.
    [1, 2, 2],
    ["a", "b", "b"],
    [[1], [2], [2]],
]


@pytest.mark.parametrize("items", UNIQUE_CASES, ids=[str(i) for i in range(len(UNIQUE_CASES))])
def test_unique_items_answers_as_the_library_does(items):
    assert _published_verdict(UNIQUE_SCHEMA, {"x": items}) == _library_verdict(
        UNIQUE_SCHEMA, {"x": items}
    )
    assert _published_verdict(UNIQUE_SCHEMA, {"x": items}) == (
        None if jsonschema._utils.uniq(items) else "at x: must not repeat an item"
    )


# `uniqueItems` judges only a list, and only when true: each of these is taken.
UNIQUE_KEYWORD_CASES = {
    "a-string-with-a-repeated-character": (True, "aa"),
    "an-object": (True, {"a": 1, "b": 1}),
    "a-number": (True, 5),
    "null": (True, None),
    "false-over-repeated-numbers": (False, [1, 1]),
    "false-over-repeated-lists": (False, [[1], [1]]),
    "false-over-items-that-do-not-sort": (False, [None, 0, None]),
}


@pytest.mark.parametrize("case", list(UNIQUE_KEYWORD_CASES))
def test_unique_items_judges_only_a_list_and_only_when_true(case):
    unique, value = UNIQUE_KEYWORD_CASES[case]
    schema = {"properties": {"x": {"uniqueItems": unique}}}
    assert _library_verdict(schema, {"x": value}) is None
    assert _published_verdict(schema, {"x": value}) is None


def _comparison_readings(weights: list[int]) -> int:
    """The clock readings the documented rule gives a list that does not sort and
    repeats no item: each item is compared with every item before it, a comparison
    weighing the later item, and the clock is read every 4,096 units."""
    work = readings = 0
    for index, weight in enumerate(weights):
        for _ in range(index):
            work += weight
            if work >= 4096:
                work, readings = 0, readings + 1
    return readings


HEAVY = [0] * 999  # weighs 1,000; each one-item list weighs 2
UNIQUE_WEIGHED = {
    # (a list that sorts, its twin of the same weights that does not, their weights)
    "heavy-item-first": (
        [HEAVY] + [[i] for i in range(1, 101)],
        [HEAVY, [None]] + [[i] for i in range(2, 101)],
        [1000] + [2] * 100,
    ),
    "heavy-item-last": (
        [[i] for i in range(1, 101)] + [HEAVY],
        [[None]] + [[i] for i in range(1, 100)] + [HEAVY],
        [2] * 100 + [1000],
    ),
}


@pytest.mark.parametrize("case", list(UNIQUE_WEIGHED))
def test_a_comparison_weighs_the_later_item(case):
    """With one heavy item among light ones, weighing the later item of each
    comparison gives 2 readings when the heavy item comes first and 22 when it comes
    last; weighing the earlier item would give 24 and 2."""
    sorts, unsorted, weights = UNIQUE_WEIGHED[case]
    assert _steps(UNIQUE_SCHEMA, {"x": sorts}) == _steps(UNIQUE_SCHEMA, {"x": unsorted})
    expected = _comparison_readings(weights)
    assert expected == {"heavy-item-first": 2, "heavy-item-last": 22}[case]
    by_charges = _checks(UNIQUE_SCHEMA, {"x": sorts}, 0.0).reads
    compared = _checks(UNIQUE_SCHEMA, {"x": unsorted}, 0.0).reads
    assert compared - by_charges == expected


# 91 items that do not sort make 4,095 comparisons of weight 1; the 92nd, equal to
# the second, is compared once more with the first (the 4,096th unit) and then finds
# its twin. Its sorting twin answers the same with the same steps.
AT_4096_SORTS = [0, *range(1, 91), 1]
AT_4096_UNSORTED = [None, *range(1, 91), 1]


def test_unique_items_reads_the_clock_at_exactly_4096_units():
    assert _steps(UNIQUE_SCHEMA, {"x": AT_4096_SORTS}) == _steps(
        UNIQUE_SCHEMA, {"x": AT_4096_UNSORTED}
    )
    by_charges = _checks(UNIQUE_SCHEMA, {"x": AT_4096_SORTS}, 0.0).reads
    compared = _checks(UNIQUE_SCHEMA, {"x": AT_4096_UNSORTED}, 0.0).reads
    assert compared - by_charges == 1


def test_a_comparison_reading_must_pass_the_ceiling_not_reach_it():
    """Every reading after the deadline's at exactly the ceiling: the judgment
    judges (the list repeats an item); a hair past it, the comparisons' reading
    stops it."""
    schema = _sanitize_published_schema(UNIQUE_SCHEMA)

    def clock_at(later: float) -> Callable[[], float]:
        readings = iter([0.0])
        return lambda: next(readings, later)

    error, _ = _published_judgment(
        {"x": AT_4096_UNSORTED}, schema, budget=10**9, cpu_seconds=1.0, clock=clock_at(1.0)
    )
    assert error is not None and error.validator == "uniqueItems"
    with pytest.raises(_CpuCeilingPassed):
        _published_judgment(
            {"x": AT_4096_UNSORTED},
            schema,
            budget=10**9,
            cpu_seconds=1.0,
            clock=clock_at(1.0 + 2.0**-10),
        )


def test_unique_items_compares_only_inside_a_judgment():
    """Outside a judgment the comparisons' first reading refuses, as a charge does."""
    with pytest.raises(_StepBudgetSpent):
        device_config._unique([None, *range(100)])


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


def _const_case(t: str) -> tuple[dict, dict]:
    # `const` costs the weight of its value; the config equals it, so no error.
    return {"properties": {"vlan": {"const": t}}}, {"vlan": t}


def _enum_case(t: str) -> tuple[dict, dict]:
    # `enum` costs the weight of its value; the config is one of its items.
    return {"properties": {"vlan": {"enum": [t, 1]}}}, {"vlan": 1}


def _dependent_required_case(t: str) -> tuple[dict, dict]:
    # `dependentRequired` costs the weight of its value, the names it lists included.
    return {"properties": {"x": {"dependentRequired": {"a": [t]}}}}, {"x": {"b": 1}}


def _member_key_case(t: str) -> tuple[dict, dict]:
    # `type` refuses the member: the error comes up through `properties` under the
    # member's key, 1 step per 64 characters of it; the error itself weighs 1.
    return {"properties": {t: {"type": "string"}}}, {t: 1}


@pytest.mark.parametrize(
    ("build", "counted_places"),
    [
        (_ref_case, 1),
        (_ref_walk_case("unevaluatedProperties"), 2),
        (_ref_walk_case("unevaluatedItems"), 2),
        (_not_case, 1),
        (_key_case, 1),
        (_const_case, 1),
        (_enum_case, 1),
        (_dependent_required_case, 1),
        (_member_key_case, 1),
    ],
    ids=[
        "ref-followed",
        "ref-in-the-properties-walk",
        "ref-in-the-items-walk",
        "error-weighs-the-keywords-value",
        "error-weighs-the-configs-keys",
        "a-long-const",
        "a-long-enum-item",
        "a-long-dependent-required-name",
        "an-error-under-a-long-key",
    ],
)
def test_a_longer_text_costs_one_step_per_64_characters_where_it_is_counted(build, counted_places):
    short = _steps(*build("k"))
    long = _steps(*build("k" * (1 + LONG)))
    assert long - short == counted_places * LONG // 64


def _list_enum(lists: int) -> dict:
    """An `enum` of 5 and `lists` one-item lists: each list weighs 2 (itself and its
    item) and is two of the schema's JSON values."""
    return {"title": MARKER, "properties": {"vlan": {"enum": [5, *([[0]] * lists)]}}}


def test_an_enum_at_the_values_bound_costs_its_weight_each_time_it_is_judged():
    """An `enum` is charged the weight of its whole value each time it judges a config
    value, at the most items the values bound leaves as at a few: a judgment of
    {"vlan": 5} costs 2 more steps per one-item list, and one of {"vlan": [5, 5, 5]}
    judged by `items` three times as many."""
    # The schema's other values: the schema, `title`, `properties`, `vlan`, `enum`, 5.
    most = (2_000 - 6) // 2
    assert json.dumps(_list_enum(most)).count("[0]") == most
    assert device_config.published_schema_text(_list_enum(most))[1] is None
    assert device_config.published_schema_text(_list_enum(most + 1))[1] is not None
    one = _steps(_list_enum(1), {"vlan": 5})
    assert _steps(_list_enum(most), {"vlan": 5}) == one + 2 * (most - 1)

    def under_items(lists: int) -> dict:
        return {
            "title": MARKER,
            "properties": {"vlan": {"items": _list_enum(lists)["properties"]["vlan"]}},
        }

    # `items` is one value more, so its `enum` holds one list fewer.
    assert device_config.published_schema_text(under_items(most - 1))[1] is None
    judged = _steps(under_items(most - 1), {"vlan": [5, 5, 5]})
    assert judged == _steps(under_items(1), {"vlan": [5, 5, 5]}) + 3 * 2 * (most - 2)


# Every way the library enters a `false` subschema, and how many times it enters one
# with the config's value: the keyword itself (a kept error, or one `if`, `not`,
# `contains`, or a passing `anyOf` branch throws away), a `$ref` to `false`, and the
# `unevaluated*` walks.
FALSE_ENTRIES = {
    "kept-error": ({"properties": {"x": False}}, 1),
    "if": ({"properties": {"x": {"if": False}}}, 1),
    "not": ({"properties": {"x": {"not": False}}}, 1),
    "passing-anyof-branch": ({"properties": {"x": {"anyOf": [False, True]}}}, 1),
    "ref-to-false": ({"$defs": {"no": False}, "properties": {"x": {"$ref": "#/$defs/no"}}}, 1),
    "contains-and-the-items-walk": (
        {"properties": {"y": {"contains": False, "minContains": 0, "unevaluatedItems": True}}},
        2,
    ),
    "the-property-walk": (
        {"properties": {"z": {"additionalProperties": False, "unevaluatedProperties": True}}},
        2,
    ),
}


class _Unwritable(str):
    """A config string the library cannot write out: `repr` of it fails the test."""

    def __repr__(self) -> str:
        raise AssertionError("a config value was written into a message")


def _with_false(value: Any) -> dict:
    return {"x": value, "y": [value], "z": {"k": value}}


@pytest.mark.parametrize(
    ("schema", "entries"), list(FALSE_ENTRIES.values()), ids=list(FALSE_ENTRIES)
)
def test_entering_a_false_subschema_costs_the_same_whatever_the_value(schema, entries):
    """A value 640 characters longer costs nothing more to enter a `false` subschema
    with, and a value whose `repr` fails is judged: the error made there has a fixed
    message, so the library never writes the value out, whether the error is kept or
    thrown away. (`additionalProperties: false` beside the property walk makes its
    own error as well, which weighs the object it refuses: one value's worth more.)"""
    short = _steps(schema, _with_false("v"))
    grows = LONG // 64 if "additionalProperties" in json.dumps(schema) else 0
    assert _steps(schema, _with_false("v" * (1 + LONG))) - short == grows
    _published_judgment(
        _with_false(_Unwritable("v")), _sanitize_published_schema(schema), budget=10**9
    )
    assert entries >= 1


@pytest.mark.parametrize("count", [1, 7, 300])
def test_entering_a_subschema_costs_one_step_and_true_none(count):
    """Over a list of `count` items, `contains` with `minContains` 0 enters its
    subschema once per item and keeps no error: `{}` and `false` cost 1 step an item
    more than `true`; and `items: {}` costs 1 step an item more than `items: true`."""

    def contains(subschema: Any) -> dict:
        return {"properties": {"x": {"contains": subschema, "minContains": 0}}}

    config = {"x": [0] * count}
    baseline = _steps(contains(True), config)
    assert _steps(contains({}), config) - baseline == count
    assert _steps(contains(False), config) - baseline == count
    items = _steps({"properties": {"x": {"items": {}}}}, config)
    assert items - _steps({"properties": {"x": {"items": True}}}, config) == count


def test_a_false_subschema_error_has_a_fixed_message_and_the_librarys_fields():
    """The error is the library's in every field HERD reads (no keyword, no keyword
    value, the config value, the `false` schema, no path step of its own), and its
    message is fixed text, never the value."""
    error, _ = _published_judgment({"x": "v"}, False, budget=10**9)
    assert error.message == "False schema does not allow the value"
    library = next(jsonschema.Draft202012Validator(False).iter_errors({"x": "v"}))
    assert "'v'" in library.message
    for field in ("validator", "validator_value", "instance", "schema"):
        assert getattr(error, field) == getattr(library, field), field
    schema = FALSE_ENTRIES["kept-error"][0]
    ours = _published_best_match({"x": "v"}, _sanitize_published_schema(schema))
    theirs = jsonschema.exceptions.best_match(
        jsonschema.Draft202012Validator(schema).iter_errors({"x": "v"})
    )
    assert list(ours.absolute_path) == list(theirs.absolute_path) == []
    assert list(ours.absolute_schema_path) == list(theirs.absolute_schema_path)


def _chain(levels: int) -> dict:
    node: dict = {}
    for _ in range(levels):
        node = {"if": node}
    return node


@pytest.mark.parametrize("segments", [4, 16, 62, 63])
@pytest.mark.parametrize("separator", ["/", "%2F"], ids=["slash", "percent-encoded"])
def test_a_ref_costs_its_pointer_segments_and_their_square(segments, separator):
    """A `$ref` to the end of a chain of `if`s, whose target has no keyword: the
    judgment is entering the root 1, `properties` 3, entering `x`'s subschema 1, the
    reference (1 + 1 per 64 characters + 1 per segment once percent-decoded + 1 per
    128 of the segments squared), and entering its target 1."""
    ref = "#/$defs/c/if" + (separator + "if") * (segments - 3)
    schema = {"$defs": {"c": _chain(segments - 2)}, "properties": {"x": {"$ref": ref}}}
    assert unquote(ref).count("/") == segments
    expected = 1 + len(ref) // 64 + segments + segments * segments // 128
    assert _steps(schema, {"x": 1}) == 6 + expected


@pytest.mark.parametrize("sign", [1, -1], ids=["positive", "negative"])
def test_an_integer_in_the_config_weighs_by_its_bit_length_and_its_square(sign):
    """`type` refuses the integer: its error weighs the value, 1 plus 1 per 256 bits
    plus 1 per 2**20 of the bit length squared. So 1 weighs 1, 2**1023 - 1 (1,023
    bits) 4, 2**1023 (1,024 bits) 6, and 10**4299, the largest integer a route reads
    (4,300 digits, 14,281 bits), 1 + 55 + 194 = 250."""
    schema = {"properties": {"vlan": {"type": "string"}}}
    small = _steps(schema, {"vlan": sign})
    assert _steps(schema, {"vlan": sign * (2**1023 - 1)}) - small == 3
    assert _steps(schema, {"vlan": sign * 2**1023}) - small == 5
    assert (10**4299).bit_length() == 14_281
    assert _steps(schema, {"vlan": sign * 10**4299}) - small == 249
    with pytest.raises(ConfigValidationError):
        _judge(schema, {"vlan": sign * 10**4299})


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


def _walk_reaching_each_level_twice(keyword: str, levels: int) -> dict:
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
    ("evaluating", "keyword", "value", "cost"),
    [
        ({"properties": {"a": {}}}, "unevaluatedProperties", {"a": 1}, 5),
        ({"prefixItems": [{}]}, "unevaluatedItems", [1], 6),
    ],
    ids=["properties", "items"],
)
def test_each_schema_the_unevaluated_walks_visit_costs_steps(evaluating, keyword, value, cost):
    """Adding `<keyword>: false` to a schema whose other keyword already evaluates
    the config's one member costs exactly 5 steps: the keyword 2 (1, plus the
    config's 1 entry), the walk's one visit 2 (1, plus the config's 1 entry), and the
    walk entering the `false` subschema with the member's value 1. The items walk's
    visit also counts the 1 entry of `prefixItems`."""
    without = _steps({"properties": {"x": evaluating}}, {"x": value})
    with_keyword = _steps({"properties": {"x": {**evaluating, keyword: False}}}, {"x": value})
    assert with_keyword - without == cost


@pytest.mark.parametrize(
    ("keyword", "value"), [("unevaluatedProperties", {"a": 1}), ("unevaluatedItems", [1])]
)
def test_the_unevaluated_walks_charge_each_boolean_subschema_they_visit(keyword, value):
    """Each `true` more in an `allOf` beside `<keyword>: false` costs exactly 3 steps:
    1 for `allOf`'s entry, 1 for the walk's visit of `allOf`'s entry, and 1 for the
    walk visiting the `true` (entering `true` itself costs nothing)."""

    def steps(count: int) -> int:
        schema = {"allOf": [True] * count, keyword: False}
        return _steps({"properties": {"x": schema}}, {"x": value})

    assert steps(2) - steps(1) == 3
    assert steps(5) - steps(1) == 12


@pytest.mark.parametrize(
    ("keyword", "value"), [("unevaluatedProperties", {"a": 1}), ("unevaluatedItems", [1])]
)
def test_the_unevaluated_walks_are_counted(keyword, value):
    small = _steps(_walk_reaching_each_level_twice(keyword, 4), {"x": value})
    larger = _steps(_walk_reaching_each_level_twice(keyword, 5), {"x": value})
    assert larger > 2 * small - 10
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_walk_reaching_each_level_twice(keyword, 30), {"x": value})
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


# The step counts CFG-SCHEMA-15 states for the driver's and the registry's schemas,
# each with the exact config it was counted on.
STATED_STEP_COUNTS = {
    "frr-100-lines-of-512": ("frr_mgmt", {"commands": ["x" * 512] * 100}, 819),
    "frr-100-lines-of-513": ("frr_mgmt", {"commands": ["x" * 513] * 100}, 2_119),
    "management-every-field-at-its-longest": (
        "registry-Management",
        {"vlan": 4094, "ip": "1" * 64, "hostname": "h" * 128, "description": "d" * 500},
        35,
    ),
    "layer-2-200-assignments-and-a-description": (
        "registry-Layer 2 Switch",
        {
            "vlan_assignments": {f"ge-0/0/{i}": 10 for i in range(200)},
            "description": "d" * 500,
        },
        3_020,
    ),
    "layer-3-50-interfaces-and-50-routes-every-field-set": (
        "registry-Layer 3 Switch",
        {
            "interfaces": [
                {
                    "name": f"eth{i}",
                    "ip": f"10.0.{i}.1/24",
                    "zone": "trust",
                    "kind": "physical",
                    "port": f"ge-0/0/{i}",
                }
                for i in range(50)
            ],
            "routes": [
                {"destination": f"10.{i}.0.0/16", "next_hop": "10.0.0.254", "interface": "eth0"}
                for i in range(50)
            ],
        },
        4_778,
    ),
}


@pytest.mark.parametrize("case", list(STATED_STEP_COUNTS))
def test_the_stated_step_counts_of_the_driver_and_registry_schemas(case):
    name, config, steps = STATED_STEP_COUNTS[case]
    assert _steps(ORDINARY_SCHEMAS[name], config) == steps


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


# --- What a judgment keeps ------------------------------------------------------------

# A config string of 65,000 characters outside the Basic Multilingual Plane (260,000
# bytes of UTF-8, inside a route's body).
_WIDE_VALUE = "\U000e0001" * 65_000

MEMORY_SHAPES = {
    "an-anyof-of-195-failing-branches": {
        "properties": {"x": {"anyOf": [{"type": "integer", "minimum": i} for i in range(195)]}}
    },
    "an-anyof-of-196-false-branches": {"properties": {"x": {"anyOf": [False] * 196}}},
}


@pytest.mark.parametrize("schema", list(MEMORY_SHAPES.values()), ids=list(MEMORY_SHAPES))
def test_a_judgment_keeps_no_message_that_writes_the_value_out(schema):
    """Each failing branch's error is kept for `best_match`; none keeps a message
    holding the value, so judging and refusing this config allocates under 8 MiB at
    its peak."""
    _sanitize_published_schema(schema)
    tracemalloc.start()
    try:
        with pytest.raises(ConfigValidationError) as refused:
            _judge(schema, {"x": _WIDE_VALUE})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at x: "
        "must match at least one of the shapes the schema allows"
    )
    assert peak < 8 * 2**20, peak


# Shapes whose errors hold other errors (`anyOf`, `oneOf`): refused, and, over a
# config of many keys, past the cap on errors.
_MANY_KEYS = {f"{i:x}": 0 for i in range(29_000)}
RETAINING_SHAPES = {
    "one-of-refused": ({"oneOf": [{"propertyNames": False}] * 2}, {"a": 0, "b": 1}),
    "nested-any-of-refused": (
        {"properties": {"x": {"anyOf": [{"properties": {"a": {"type": "string"}}}, False]}}},
        {"x": {"a": 1}},
    ),
    "one-of-past-the-cap": ({"oneOf": [{"propertyNames": False}] * 4}, _MANY_KEYS),
    "any-of-past-the-cap": (
        {"anyOf": [{"propertyNames": False}] * 3 + [{"type": "string"}]},
        _MANY_KEYS,
    ),
}


@pytest.mark.parametrize("shape", list(RETAINING_SHAPES))
def test_nothing_a_judgment_makes_outlives_the_call(shape):
    """With the collector of reference cycles off, a whole call leaves nothing for it
    to collect, and nothing it allocated is still held once it returns: every link
    between the errors a judgment made is undone before the call returns or raises.
    Its peak stays under 64 MiB."""
    schema, config = RETAINING_SHAPES[shape]
    schema = {"title": MARKER, **schema}
    _sanitize_published_schema(schema)
    gc.collect()
    gc.disable()
    tracemalloc.start()
    try:
        with pytest.raises((ConfigValidationError, PublishedSchemaError)):
            _judge(schema, config)
        held, peak = tracemalloc.get_traced_memory()
        found = gc.collect()
    finally:
        tracemalloc.stop()
        gc.enable()
    assert found == 0
    assert held < 2**20, held
    assert peak < 64 * 2**20, peak


def _combinator_making(keyword: str, made: int) -> tuple[dict, dict]:
    """A schema and config whose judgment makes `made` errors, the last of them the
    `anyOf` or `oneOf` error holding all the others: each of two `propertyNames: false`
    branches makes one error per key of the config, a `not: {}` branch (added for an
    even count) makes one, and the combinator's own error is made last."""
    branches: list[Any] = [{"propertyNames": False}] * 2
    if made % 2 == 0:
        branches.append({"not": {}})
    keys = (made - len(branches) + 1) // 2
    assert 2 * keys + len(branches) - 1 == made
    return {"title": MARKER, keyword: branches}, {f"k{i:05d}": 0 for i in range(keys)}


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
@pytest.mark.parametrize(
    "made", [MAX_ERRORS - 1, MAX_ERRORS, MAX_ERRORS + 1], ids=["under", "at", "past"]
)
def test_the_combinator_error_at_the_cap_on_errors_is_released(keyword, made):
    """The `anyOf` or `oneOf` error is the last error made, one under the cap, at it,
    and the one past it: the first two are judged, the third makes the schema unusable
    with the cap's text, and in each case, with the collector of reference cycles off,
    nothing the call allocated is left for the collector and under 1 MiB is held once
    the call returns or raises."""
    schema, config = _combinator_making(keyword, made)
    _sanitize_published_schema(schema)
    gc.collect()
    gc.disable()
    tracemalloc.start()
    try:
        if made > MAX_ERRORS:
            with pytest.raises(PublishedSchemaError) as exc:
                _judge(schema, config)
            _assert_fixed(exc, ERRORS_PAST_THE_CAP_TEXT)
        else:
            with pytest.raises(ConfigValidationError):
                _judge(schema, config)
        held, _ = tracemalloc.get_traced_memory()
        found = gc.collect()
    finally:
        tracemalloc.stop()
        gc.enable()
    assert found == 0
    assert held < 2**20, held


def test_a_refusal_reads_the_same_path_once_the_errors_are_released():
    """The error a refusal names keeps its whole path from the top of the config when
    the links between the judgment's errors are undone (`x.a`, under `x`'s `anyOf`)."""
    schema, config = RETAINING_SHAPES["nested-any-of-refused"]
    with pytest.raises(ConfigValidationError) as refused:
        _judge({"title": MARKER, **schema}, config)
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at x.a: must be of type string"
    )
    assert _library_verdict(schema, config) == "at x.a: must be of type string"


def test_every_error_a_judgment_keeps_has_an_empty_message():
    """The best match and every error in its context: messages and arguments are
    dropped as each error is counted."""
    schema = _sanitize_published_schema(MEMORY_SHAPES["an-anyof-of-195-failing-branches"])
    error, _ = _published_judgment({"x": "v" * 100}, schema, budget=10**9)
    assert error.validator == "anyOf"
    assert len(error.context) == 195
    for each in [error, *error.context]:
        assert each.message == ""
        assert each.args == ()


# --- The clock readings of a judgment's walks ---------------------------------------

# The members a config value has below, and the most loop turns a judgment takes
# between two readings of its clock: twenty for each of the 256 members (entries of a
# loop, or units of work, which these tests also read the clock every 256 of) between
# two readings. It is less than one turn for each member.
MEMBERS = 6_000
MOST_TURNS = 20 * 256
assert MOST_TURNS < MEMBERS

# Every keyword the published validator evaluates, with values that loop over the
# members of a list or an object, over a subschema, or over the keyword's own value.
# `if` is judged with `then` and `else`, `contains` with its two bounds.
KEYWORD_VALUES: dict[str, list[Any]] = {
    "$ref": ["#/$defs/each"],
    "additionalProperties": [True, False, {}],
    "allOf": [[True], [{}], [{"$ref": "#/$defs/each"}]],
    "anyOf": [[True], [False, {}], [False, {"$ref": "#/$defs/each"}]],
    "const": [0, [0] * 200],
    "contains": [True, False, {}],
    "dependentRequired": [{"k0": ["k1", "k2"]}],
    "dependentSchemas": [{"k0": True}, {"k0": {"$ref": "#/$defs/each"}}],
    "enum": [[0, 1], [[0] * 200] * 3],
    "exclusiveMaximum": [0],
    "exclusiveMinimum": [0],
    "format": ["email"],
    "if": [True, False, {"$ref": "#/$defs/each"}],
    "items": [True, False, {}],
    "maxItems": [1],
    "maxLength": [1],
    "maxProperties": [1],
    "maximum": [0],
    "minItems": [MEMBERS + 1],
    "minLength": [1],
    "minProperties": [MEMBERS + 1],
    "minimum": [0],
    "multipleOf": [2],
    "not": [True, {}, {"$ref": "#/$defs/each"}],
    "oneOf": [[True, True], [{}, False], [{"$ref": "#/$defs/each"}]],
    "pattern": ["^a"],
    "patternProperties": [{}, {"^k": True}, {"^z": {}}],
    "prefixItems": [[True] * 100, [{}]],
    "properties": [{f"k{i}": True for i in range(100)}],
    "propertyNames": [True, {}],
    "required": [["k0", "k1"]],
    "type": ["string", ["array", "object"]],
    "unevaluatedItems": [True, False, {}],
    "unevaluatedProperties": [True, False, {}],
    "uniqueItems": [True],
}
BESIDE: list[dict[str, Any]] = [
    {},
    {"unevaluatedItems": True},
    {"unevaluatedItems": {}},
    {"unevaluatedProperties": True},
    {"unevaluatedProperties": {}},
]


def _looping_values() -> dict[str, Any]:
    """Config values of MEMBERS members: at the top, or under a few members."""
    return {
        "a-list": [0] * MEMBERS,
        "an-object": {f"k{i}": 0 for i in range(MEMBERS)},
        "a-list-in-a-list": [[0] * MEMBERS],
        "an-object-in-an-object": {"k0": {f"m{i}": 0 for i in range(MEMBERS)}},
        "two-equal-lists": [[float(i) for i in range(MEMBERS)] for _ in range(2)],
        "two-equal-objects": [{f"m{i}": float(i) for i in range(MEMBERS)} for _ in range(2)],
        "two-equal-trees": [
            [[float(i) for i in range(40)] for _ in range(MEMBERS // 40)] for _ in range(2)
        ],
    }


class _TurnClock:
    """A clock that stands still and counts, with `sys.monitoring`, the loop turns
    Python code takes between two readings of it, the library's code included: a JUMP
    event comes at least once for each turn of a `for`, a `while`, or a comprehension.
    `most` is the largest count between two readings, or after the last. No time is
    read, so the count is the same on any host."""

    def __init__(self) -> None:
        self.turns = self.most = self.reads = 0
        self.thread = threading.get_ident()

    def __call__(self) -> float:
        self.most, self.turns = max(self.most, self.turns), 0
        self.reads += 1
        return 0.0

    def _turn(self, *_where: Any) -> None:
        if threading.get_ident() == self.thread:
            self.turns += 1

    def judge(self, schema: dict, config: dict[str, Any]) -> None:
        cleaned = _sanitize_published_schema(schema)
        monitoring, jump = sys.monitoring, sys.monitoring.events.JUMP
        tool = next((each for each in _cost._TOOL_IDS if monitoring.get_tool(each) is None), None)
        assert tool is not None, f"sys.monitoring tool ids {_cost._TOOL_IDS} are all taken"
        monitoring.use_tool_id(tool, "herd judgment loop turns")
        try:
            monitoring.register_callback(tool, jump, self._turn)
            monitoring.set_events(tool, jump)
            try:
                _published_judgment(config, cleaned, budget=BUDGET, clock=self)
            except _StepBudgetSpent:
                pass  # ended at a counted bound: what it did until then is counted
            finally:
                monitoring.set_events(tool, 0)
                monitoring.register_callback(tool, jump, None)
        finally:
            monitoring.free_tool_id(tool)
        self()


def _keyword_schema(keyword: str, value: Any, beside: dict[str, Any]) -> dict:
    schema = {keyword: value}
    if keyword == "if":
        schema |= {"then": {"$ref": "#/$defs/each"}, "else": {"$ref": "#/$defs/each"}}
    if keyword == "contains":
        schema |= {"minContains": 1, "maxContains": MEMBERS}
    each = {"items": True, "contains": True, "propertyNames": True, "unevaluatedProperties": True}
    return {"$defs": {"each": each}, "properties": {"x": {**beside, **schema}}}


def test_the_keywords_below_are_every_keyword_the_published_validator_evaluates():
    """A keyword added to the published validator fails here until it is given values.
    `$dynamicRef` is the one left out: the cleaning removes it."""
    assert set(KEYWORD_VALUES) == set(device_config._PUBLISHED_KEYWORDS) - {"$dynamicRef"}


@pytest.mark.parametrize("keyword", sorted(KEYWORD_VALUES))
def test_loop_turns_between_two_clock_readings(monkeypatch, keyword):
    """Each keyword alone and beside each `unevaluated*` keyword, over lists and
    objects of 6,000 members: a judgment takes at most MOST_TURNS loop turns between
    two readings of its clock. The count reads no time."""
    monkeypatch.setattr(device_config, "_WORK_PER_CLOCK_READ", CLOCK_CHECK_STEPS)
    values, most_reads = _looping_values(), 0
    for value in KEYWORD_VALUES[keyword]:
        for beside in BESIDE:
            schema = _keyword_schema(keyword, value, beside)
            for name, config_value in values.items():
                clock = _TurnClock()
                clock.judge(schema, {"x": config_value})
                assert clock.most <= MOST_TURNS, (value, beside, name)
                most_reads = max(most_reads, clock.reads)
    # The first reading sets the deadline and the last is this test's own.
    assert most_reads > 2


def test_the_count_of_turns_counts_every_turn():
    """The measure itself: a loop over the members between two readings is counted, one
    turn or more for each."""
    clock = _TurnClock()

    def counted(validator: Any, value: Any, instance: Any, schema: Any) -> list[Any]:
        assert not [member for member in instance if member]
        return []

    with pytest.MonkeyPatch.context() as patched:
        patched.setitem(_PublishedValidator.VALIDATORS, "maxItems", counted)
        clock.judge({"properties": {"x": {"maxItems": 1}}}, {"x": [0] * MEMBERS})
    assert clock.most >= MEMBERS


# The clock readings of a judgment whose loops walk 2,560 members, ten times 256, after
# the one that sets the deadline: one at each charge of 256 steps or more, and one at
# every 256 members of a loop. Each case: the schema of `x`,
# its value, and the readings, counted loop by loop.
TEN = 2_560
LIST_OF_TEN = [0] * TEN
KEYS_OF_TEN = {f"k{i}": 0 for i in range(TEN)}
READINGS: dict[str, tuple[dict[str, Any], Any, int]] = {
    # The keyword's charge, then its `true` entered for each item.
    "contains": ({"contains": True}, LIST_OF_TEN, 1 + 10),
    "items": ({"items": True}, LIST_OF_TEN, 1 + 10),
    "propertyNames": ({"propertyNames": True}, KEYS_OF_TEN, 1 + 10),
    # The keyword's charge, then the keys that no other keyword covers.
    "additionalProperties": ({"additionalProperties": True}, KEYS_OF_TEN, 1 + 10),
    # The same, the refused keys read back in the object's order, and its error's charge.
    # The weights walked are under 4,096 units.
    "additionalProperties-refused": (
        {"additionalProperties": False},
        KEYS_OF_TEN,
        1 + 10 + 10 + 1 + 1,
    ),
    # The keyword's charge and the walk's, `true` entered for each item, the evaluated
    # indexes, and the items looked up in them.
    "unevaluatedItems": ({"unevaluatedItems": True}, LIST_OF_TEN, 1 + 1 + 10 + 10 + 10),
    # The same over `items`, which evaluates every index without entering one, with the
    # `items` keyword's own charge and entries first.
    "unevaluatedItems-beside-items": (
        {"items": True, "unevaluatedItems": False},
        LIST_OF_TEN,
        (1 + 10) + (1 + 1 + 10 + 10),
    ),
    # The keyword's charge and the walk's, `true` entered for each key, the evaluated
    # keys, and the keys looked up in them.
    "unevaluatedProperties": ({"unevaluatedProperties": True}, KEYS_OF_TEN, 1 + 1 + 10 + 10 + 10),
    # With a `patternProperties` that holds no pattern: its charge, and the walk's loop
    # over the keys for it.
    "unevaluatedProperties-beside-patterns": (
        {"patternProperties": {}, "unevaluatedProperties": True},
        KEYS_OF_TEN,
        1 + (1 + 1 + 10 + 10 + 10 + 10),
    ),
}


@pytest.mark.parametrize("case", list(READINGS))
def test_a_loop_reads_the_clock_every_256_members(case):
    schema, value, readings = READINGS[case]
    clock = _checks({"properties": {"x": schema}}, {"x": value}, 0.0)
    assert clock.reads - 1 == readings


UNITS = 4_096
VALUE_WALKS = {
    "a-list": lambda count: [0] * (count - 1),
    "an-object": lambda count: {f"k{i}": 0 for i in range((count - 1) // 2)},
}


@pytest.mark.parametrize("walked", list(VALUE_WALKS))
def test_weighing_a_value_reads_the_clock_every_4096_values_and_keys(walked):
    """A value is weighed whole before its weight is charged: one value fewer than
    three times 4,096 (each key of an object counted too) reads the clock twice."""
    for count, readings in ((3 * UNITS - 1, 2), (3 * UNITS + 1, 3)):
        clock = _Clock(0.0)
        judgment = device_config._Judgment(BUDGET, clock, CPU_SECONDS, [])
        token = device_config._JUDGMENT.set(judgment)
        try:
            device_config._weight(VALUE_WALKS[walked](count))
        finally:
            device_config._JUDGMENT.reset(token)
        assert clock.reads - 1 == readings


def _judging(call: Callable[[], Any]) -> tuple[Any, int]:
    """What `call` answers inside a judgment, and the clock readings it makes."""
    clock = _Clock(0.0)
    token = device_config._JUDGMENT.set(device_config._Judgment(10**9, clock, CPU_SECONDS, []))
    try:
        return call(), clock.reads - 1
    finally:
        device_config._JUDGMENT.reset(token)


def _twins(count: int) -> dict[str, tuple[Any, Any]]:
    """Pairs of equal values, no part shared, that hold `count` members in all."""

    def pair(build: Callable[[], Any]) -> tuple[Any, Any]:
        return build(), build()

    half = count // 2
    return {
        "a-list": pair(lambda: [float(i) for i in range(count)]),
        "lists-in-a-list": pair(lambda: [[float(i)] for i in range(half)]),
        "objects-in-a-list": pair(lambda: [{"a": float(i)} for i in range(half)]),
    }


@pytest.mark.parametrize("name", list(_twins(2)))
def test_comparing_two_values_reads_the_clock_every_4096_members(name):
    one, two = _twins(3 * UNITS)[name]
    assert _judging(lambda: device_config._equal(one, two, itertools.count(1))) == (True, 3)


@pytest.mark.parametrize("name", ["a-list", "lists-in-a-list"])
def test_ordering_two_lists_reads_the_clock_every_4096_members(name):
    """Two lists alike to the last member are ordered by it: each comparison the sort
    makes (one or two, by the interpreter's version) walks them once."""
    one, two = _twins(3 * UNITS)[name]
    ordered, readings = _judging(lambda: device_config._in_order([two + [2], one + [1]]))
    assert [item[-1] for item in ordered] == [1, 2]
    assert readings in (3, 6)


def test_unique_items_reads_the_clock_as_it_weighs_sorts_and_compares():
    """Two lists of 12,287 members and a last one of their own: weighing them reads the
    clock 6 times (24,579 values), the charge once, ordering them 3 times for each
    comparison the sort makes (one or two), and comparing them 3 times."""
    one, two = _twins(3 * UNITS - 1)["a-list"]
    clock = _checks(UNIQUE_SCHEMA, {"x": [two + [2], one + [1]]}, 0.0)
    assert clock.reads - 1 in (6 + 1 + 3 + 3, 6 + 1 + 6 + 3)


def test_unique_items_counts_the_members_of_all_its_comparisons_together(monkeypatch):
    """Nine lists of 1,024 members, alike to the last one, in order already: the eight
    comparisons of neighbours walk 8,192 members and read the clock twice, though none
    walks 4,096."""
    monkeypatch.setattr(device_config, "_in_order", sorted)
    items = [[float(i) for i in range(1_023)] + [last] for last in range(9)]
    assert _judging(lambda: device_config._unique(items)) == (True, 2)


# Values of every JSON type, nested, some equal in Python and apart in JSON Schema.
ASSORTED: list[Any] = [
    None, True, False, 0, 1, 1.0, 2, 1.5, 10**17, 1e17, "", "a", "b", "\U0001f600",
    [], [0], [1], [True], [1.0], [1, 2], [1, "a"], [None], [[1]], [[2]], [[1], 2], [[True]],
    [{"a": 1}],
    {}, {"a": 1}, {"a": True}, {"a": 1.0}, {"b": 1}, {"a": [1]}, {"a": 1, "b": 2}, {"b": 2, "a": 1},
]  # fmt: skip


def test_two_values_compare_and_order_as_the_library_and_python_have_them():
    """`_equal` answers as the library's `equal`, and `_in_order` as `sorted`, its
    TypeError included, for every pair and for every three lists of the values."""

    def outcome(order: Callable[[list[Any]], list[Any]], items: list[Any]) -> Any:
        try:
            return repr(order(items))
        except TypeError:
            return TypeError

    def compare() -> set[bool]:
        for one, two in itertools.product(ASSORTED, repeat=2):
            two = json.loads(json.dumps(two))
            library = jsonschema._utils.equal(one, two)
            assert device_config._equal(one, two, itertools.count(1)) is library, (one, two)
        sorts = set()
        lists = [value for value in ASSORTED if isinstance(value, list)]
        groups = itertools.chain(
            itertools.product(ASSORTED, repeat=2), itertools.product(lists, repeat=3)
        )
        for group in groups:
            items = json.loads(json.dumps(group))
            expected = outcome(sorted, items)
            assert outcome(device_config._in_order, items) == expected, items
            sorts.add(expected is not TypeError)
        return sorts

    assert _judging(compare)[0] == {True, False}


def test_every_error_under_an_unevaluated_key_is_counted():
    """A key refused by two keywords of the `unevaluatedProperties` schema costs both
    errors: the second one's 3 steps are 1, plus the weight of the value (1), plus the
    weight of the keyword's value (1)."""

    def steps(maximum: int) -> int:
        schema = {"unevaluatedProperties": {"type": "string", "maximum": maximum}}
        return _steps({"properties": {"x": schema}}, {"x": {"a": 1}})

    assert steps(0) - steps(1) == 3


class _UnwritableList(list):
    def __repr__(self) -> str:
        raise AssertionError("a config value was written out")

    __str__ = __repr__


class _UnwritableObject(dict):
    __repr__ = __str__ = _UnwritableList.__repr__


class _UnwritableText(str):
    __slots__ = ()
    __repr__ = __str__ = _UnwritableList.__repr__


# Each keyword that refuses a list, an object, or a string, with a value it refuses.
REFUSING: dict[str, tuple[dict[str, Any], Any]] = {
    "additionalProperties": ({"additionalProperties": False}, _UnwritableObject(a=1)),
    "anyOf": ({"anyOf": [False, {"type": "integer"}]}, _UnwritableList([1])),
    "const": ({"const": 1}, _UnwritableList([1])),
    "contains": ({"contains": {"type": "string"}}, _UnwritableList([1])),
    "enum": ({"enum": [1, [2]]}, _UnwritableList([1])),
    "items": ({"items": False}, _UnwritableList([_UnwritableList([1])])),
    "maxItems": ({"maxItems": 0}, _UnwritableList([1])),
    "maxLength": ({"maxLength": 0}, _UnwritableText("a")),
    "maxProperties": ({"maxProperties": 0}, _UnwritableObject(a=1)),
    "minItems": ({"minItems": 2}, _UnwritableList([1])),
    "minLength": ({"minLength": 2}, _UnwritableText("a")),
    "minProperties": ({"minProperties": 2}, _UnwritableObject(a=1)),
    "not": ({"not": {}}, _UnwritableList([1])),
    "oneOf": ({"oneOf": [False, {"type": "integer"}]}, _UnwritableList([1])),
    "oneOf-two-taking-it": ({"oneOf": [{}, {}]}, _UnwritableList([1])),
    "pattern": ({"pattern": "^b"}, _UnwritableText("a")),
    "propertyNames": ({"propertyNames": {"maxLength": 0}}, {_UnwritableText("a"): 1}),
    "required": ({"required": ["b"]}, _UnwritableObject(a=1)),
    "dependentRequired": ({"dependentRequired": {"a": ["b"]}}, _UnwritableObject(a=1)),
    "type": ({"type": "integer"}, _UnwritableList([1])),
    "unevaluatedItems": ({"unevaluatedItems": False}, _UnwritableList([_UnwritableList([1])])),
    "unevaluatedProperties": (
        {"unevaluatedProperties": False},
        {_UnwritableText("a"): _UnwritableList([1])},
    ),
    "unevaluatedProperties-with-a-schema": (
        {"unevaluatedProperties": {"type": "integer"}},
        {_UnwritableText("a"): _UnwritableList([1])},
    ),
    "uniqueItems": ({"uniqueItems": True}, _UnwritableList([1, 1])),
}


@pytest.mark.parametrize("case", list(REFUSING))
def test_no_keyword_writes_out_a_list_an_object_or_a_string_of_the_config(case):
    """Each value raises when it is written out, and each keyword refuses it."""
    schema, value = REFUSING[case]
    error, _ = _published_judgment(
        {"x": value}, _sanitize_published_schema({"properties": {"x": schema}}), budget=BUDGET
    )
    assert error is not None


# Every keyword HERD judges in place of the library's own, several values of each.
REPLACED: list[dict[str, Any]] = [
    *({"type": value} for value in ("array", "integer", "number", ["string", "null"], ["object"])),
    *({"enum": value} for value in ([1], [True, "a"], [[1], {"a": 1}], [None, [True]])),
    *({"not": value} for value in (True, False, {"type": "array"}, {"minItems": 1})),
    *(
        {keyword: value}
        for keyword in ("anyOf", "oneOf")
        for value in (
            [True],
            [False],
            [True, True],
            [{"type": "array"}, {"minItems": 1}, {"maxItems": 1}],
            [{"type": "integer"}, {"type": "string", "minLength": 1}, False],
            [{"items": {"type": "integer"}}, {"properties": {"a": {"type": "string"}}}],
        )
    ),
    *(
        {"contains": value, **bounds}
        for value in (True, False, {"type": "integer"})
        for bounds in ({}, {"minContains": 0}, {"minContains": 2}, {"maxContains": 1})
    ),
    *(
        {"items": value, **prefix}
        for value in (True, False, {"type": "integer"})
        for prefix in ({}, {"prefixItems": [True]}, {"prefixItems": [{"type": "string"}, True]})
    ),
    *(
        {f"{side}{what}": bound}
        for side in ("min", "max")
        for what in ("Items", "Length", "Properties")
        for bound in (0, 1, 2)
    ),
    {"uniqueItems": True},
    {"pattern": "^a"},
    *(
        {"unevaluatedItems": value, "prefixItems": [True]}
        for value in (True, False, {"type": "integer"})
    ),
    *(
        {"unevaluatedProperties": value, "properties": {"a": True}}
        for value in (True, False, {"type": "integer"})
    ),
    *({"additionalProperties": value} for value in (True, False, {"type": "integer"})),
]


def _facts(error: Any) -> tuple[Any, ...]:
    """What `best_match` and the refusal text read of an error, and of those it holds."""
    return (
        error.validator,
        error.validator_value,
        list(error.path),
        list(error.schema_path),
        error.instance,
        error.schema,
        [_facts(held) for held in error.context],
    )


@pytest.mark.parametrize("schema", REPLACED, ids=json.dumps)
def test_the_replaced_keywords_make_the_errors_the_library_makes(schema):
    """Every error, in the library's order, for every one of the assorted values."""

    def errors() -> list[list[Any]]:
        validator = _PublishedValidator(schema, registry=device_config._NO_RETRIEVAL)
        return [[_facts(each) for each in validator.iter_errors(value)] for value in ASSORTED]

    library = jsonschema.Draft202012Validator(schema)
    expected = [[_facts(each) for each in library.iter_errors(value)] for value in ASSORTED]
    assert repr(_judging(errors)[0]) == repr(expected)


def test_a_judgment_of_a_long_list_stops_at_the_ceiling(monkeypatch):
    """A list judged by `items: true`: a clock that passes the ceiling at the sixth
    reading of the loop makes the schema unusable for the config, with the ceiling's own
    text, and reads the clock no more; one that stands still judges it."""
    schema = {"title": MARKER, "properties": {"x": {"items": True}}}
    _judge(schema, {"x": LIST_OF_TEN})
    clock = _Clock(CPU_SECONDS / 6)
    monkeypatch.setattr(device_config, "_cpu_clock", clock)
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(schema, {"x": LIST_OF_TEN})
    _assert_fixed(exc, CPU_CEILING_TEXT)
    # The deadline's reading, the charge's, and those of the loop up to the ceiling.
    assert clock.reads == 1 + 1 + 6
    assert clock.reads < 1 + READINGS["items"][2]


# --- The clocks every test here reads ----------------------------------------------


def test_every_test_here_reads_schema_clocks_that_stand_still():
    """The suite's fixture holds both clocks still: a reading after work reads the
    same as one before it."""
    assert device_config._cpu_clock is not time.thread_time
    assert device_config._read_cpu_clock is not time.thread_time
    before = (device_config._cpu_clock(), device_config._read_cpu_clock())
    _steps(_fan_out(8), {"vlan": 5})
    assert (device_config._cpu_clock(), device_config._read_cpu_clock()) == before


def test_two_reference_shapes_end_at_a_counted_bound_or_a_verdict():
    """The fan-out at 22 levels ends at the cap on errors, and the repeated group on
    41 characters is judged: each ends without the ceiling, the same on any host."""
    with pytest.raises(PublishedSchemaError) as exc:
        _judge(_fan_out(22), {"vlan": 5})
    _assert_fixed(exc, ERRORS_PAST_THE_CAP_TEXT)
    with pytest.raises(ConfigValidationError) as refused:
        _judge(_pattern_schema(REPEATED_GROUP), {"hostname": "a" * 40 + "!"})
    assert str(refused.value) == (
        "device 'r1': config failed schema validation at hostname: must match the schema's pattern"
    )
