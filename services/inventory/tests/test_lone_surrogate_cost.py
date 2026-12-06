"""Inventory's import checks cost about one parse, at any depth.

The check for a lone surrogate in a value this service parses itself was a walk that
built a location tuple for every element, so its memory grew with elements times nesting
depth (review of #1456). It is now `herd_common.validation_errors.holds_lone_surrogate`,
one serialization in C. Each check includes a parse and a serialization. Each test
bounds the check by the parse it follows: its peak memory (`tracemalloc`) under 4 times
the parse's, and its CPU time under `TIME_BOUND` (10) times.

On this input (lists 300 deep, 100,000 numbers wide) the check peaked at 2.5 to 3.9
times the parse's memory, the same on every run of a build, since a peak counts
allocations, not time; the old walk, put back as a mutation, peaked at about 250 to 310
times (255 MB). The check cost 1.49 to 2.45 times the parse's CPU time, the old walk
48.50 to 88.44 times, so the bound is at least 4.0 times clear of each. Measured on
Python 3.12.3 (Ubuntu), 3.12.12 (python-build-standalone), and 3.14.0 on an AMD Ryzen
Threadripper PRO 5955WX, pinned to one core (`taskset -c 0`) and unpinned, 20 runs of
the check and 1 to 5 of the old walk per build and mode, the first attempt of each run.

The time is the CPU time of this process (`time.process_time`), never wall time: under a
shared core a check that outlasts a scheduler slice is charged for time it waited, and
the wall-clock bound of 5 read 5.03 on a CI runner with the code unchanged (#1776). The
two sides alternate, each keeps its fastest of five calls, and a ratio over the bound is
measured once more before it fails (`_cpu_ratio`).
"""

from __future__ import annotations

import json
import time
import tracemalloc

import pytest
from app.services.bulk_service import (
    IMPORT_NOT_TEXT_DETAIL,
    JSON_CELL_NOT_TEXT_REASON,
    _coerce_json_cell,
    parse_import,
)
from fastapi import HTTPException

DEPTH = 300
WIDTH = 100_000
TIME_BOUND = 10.0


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


def _cpu_seconds(fn) -> float:
    started = time.process_time()
    fn()
    return time.process_time() - started


def _cpu_ratio(check, parse, *, bound: float, repeats: int = 5) -> float:
    """The CPU time of `check` over that of `parse`, each its fastest call of `repeats`
    rounds that call both, alternating; when the ratio reaches `bound`, `repeats` more
    rounds run and each side keeps its fastest time across both attempts. The rule of
    `cpu_ratio` in `services/common/tests/_cost.py`, which this suite cannot import
    (its own `tests` package shadows common's)."""
    best = [float("inf"), float("inf")]
    for _attempt in range(2):
        for _ in range(repeats):
            best[0] = min(best[0], _cpu_seconds(check))
            best[1] = min(best[1], _cpu_seconds(parse))
        if best[0] / best[1] < bound:
            break
    return best[0] / best[1]


@pytest.mark.parametrize("leaf", [b'"\\ud83d\\ude00"', b'"\\ud800"'], ids=["pair", "lone"])
def test_a_deep_and_wide_json_import_file_costs_about_one_parse(leaf):
    raw = b'{"items": ' + _deep(leaf) + b"}"

    def check():
        try:
            parse_import(raw, "json", ["name"])
        except HTTPException as exc:
            assert exc.detail == IMPORT_NOT_TEXT_DETAIL

    def parse():
        return json.loads(raw)

    assert _peak(check) < 4 * _peak(parse)
    assert _cpu_ratio(check, parse, bound=TIME_BOUND) < TIME_BOUND


@pytest.mark.parametrize("leaf", [b'"\\ud83d\\ude00"', b'"\\ud800"'], ids=["pair", "lone"])
def test_a_deep_and_wide_csv_json_cell_costs_about_one_parse(leaf):
    cell = _deep(leaf).decode("ascii")

    def check():
        try:
            _coerce_json_cell(cell, {})
        except ValueError as exc:
            assert str(exc) == JSON_CELL_NOT_TEXT_REASON

    def parse():
        return json.loads(cell)

    assert _peak(check) < 4 * _peak(parse)
    assert _cpu_ratio(check, parse, bound=TIME_BOUND) < TIME_BOUND
