"""Config's settings-save check costs about one parse, at any depth.

The check for a lone surrogate in a value this service parses itself was a walk that
built a location tuple for every element, so its memory grew with elements times nesting
depth (review of #1456). It is now `holds_lone_surrogate` in config's standalone
`app/validation_errors.py`, one serialization in C. Here the check is one serialization
of the parsed values, so it costs less than the other callers' checks, which include a
parse. Each test bounds the check by the parse it follows: its peak memory
(`tracemalloc`) under 4 times the parse's, and its CPU time under `TIME_BOUND` (10)
times.

What the bounds detect, on this input (lists 300 deep, 100,000 numbers wide). The time
bound holds a cost class, not a constant factor: it is the exception, recorded in
`docs/specs/TESTING.md`, to the rule that a cost test fails a check about three times
slower. It fails the per-element walk, 48.89 to 89.15 times the parse's CPU time, and a
check that serializes every nested container before it descends, 167.60 ([lone]) and
210.15 ([pair]) times. That second check peaks at 1.46 and 2.34 times the parse's memory,
under the memory bound: its time grows with depth times width while its memory stays
linear, which is what the time bound catches that the memory bound does not. The memory
bound fails the per-element walk, which peaked at about 250 times the parse.

What passes: a check that keeps its cost class and is a constant factor slower, and here
the gap is the widest of the four suites. Today's check measured 0.54 to 1.40 times the
parse in the plain runs and 0.90 to 1.51 under CI's condition, so a check 7 to 18 times
slower than today's (10 over 1.40 and over 0.54) still passes. Twelve serializations in
place of one measured 6.73 ([lone]) and 8.93 ([pair]) and passed; sixteen measured 9.08
([lone]), which passed, and 11.57 ([pair]), which failed. The bound is 6.6 times the
worst run under CI's condition.

The check's peak is 1.46 times the parse's for [lone] and 2.33 to 2.34 for [pair] on
every run measured, plain and under coverage: a peak counts allocations, not time, so
it moved by under 1 percent from run to run.

Timing. The time is the CPU time of this process (`time.process_time`), never wall time:
under a shared core a check that outlasts a scheduler slice is charged for time it
waited, and the wall-clock bound of 5 read 5.03 on a CI runner with the code unchanged
(#1776). The ratio comes from `cpu_ratio` in `services/common/tests/_cost.py`, loaded by
its path: the two sides alternate, each keeps its fastest of five calls, and a ratio at
or over the bound is measured once more, each side keeping its fastest time, before it
fails.

Measurements. The plain runs: Python 3.12.3 (Ubuntu), 3.12.12 (python-build-standalone),
and 3.14.0 on an AMD Ryzen Threadripper PRO 5955WX, pinned to one core (`taskset -c 0`)
and unpinned, 20 runs of the check and 1 to 5 of the old walk per build and mode, the
first attempt of each run. CI's condition: the `backend` job runs
`pytest tests/ -v --cov=app --cov-report=term` on Python 3.12, under coverage's C
tracer; it was measured on both 3.12 builds, pinned and unpinned, 100 runs per test,
build, and mode, with the host running other work. No run of today's check reached the
bound, so none was measured twice. The mutants were measured in fewer runs: the
serializing walk and the twelve and sixteen serializations once per case.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tracemalloc
from pathlib import Path

import pytest
from app.validation_errors import holds_lone_surrogate

DEPTH = 300
WIDTH = 100_000
TIME_BOUND = 10.0

# `cpu_ratio`, the cost-test rule of `services/common/tests/_cost.py`, loaded by its path:
# this suite's own `tests` package shadows common's, so it cannot be imported by name.
_COST_PATH = Path(__file__).resolve().parents[2] / "common" / "tests" / "_cost.py"
_COST_SPEC = importlib.util.spec_from_file_location("herd_common_tests_cost", _COST_PATH)
_cost = importlib.util.module_from_spec(_COST_SPEC)
sys.modules[_COST_SPEC.name] = _cost  # its dataclasses look their module up by name
_COST_SPEC.loader.exec_module(_cost)
cpu_ratio = _cost.cpu_ratio


def _deep(leaf: bytes) -> bytes:
    """A list nested DEPTH deep whose innermost list holds WIDTH zeros, then `leaf`."""
    return b"[" * DEPTH + b"0," * WIDTH + leaf + b"]" * DEPTH


def _peak(fn) -> int:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    ("leaf", "expected"), [(b'"\\ud83d\\ude00"', False), (b'"\\ud800"', True)], ids=["pair", "lone"]
)
def test_the_save_check_on_deep_and_wide_values_costs_about_one_parse(leaf, expected):
    """`update_settings` calls this on the request's `values` before anything else."""
    raw = b'{"LOG_LEVEL": ' + _deep(leaf) + b"}"
    values = json.loads(raw)
    assert holds_lone_surrogate(values) is expected

    def check():
        return holds_lone_surrogate(values)

    def parse():
        return json.loads(raw)

    assert _peak(check) < 4 * _peak(parse)
    assert cpu_ratio(check, parse, bound=TIME_BOUND) < TIME_BOUND
