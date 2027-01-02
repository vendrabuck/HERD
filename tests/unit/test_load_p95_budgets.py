"""The locust load test's per-endpoint p95 budgets (issues #1305, #1739, #2230, #2303,
#2304).

`tests/load/p95_budgets.py` reads locust stats, derives the budget table
`tests/load/p95_budgets.json` from every green main nightly kept in its store, and
judges a run against it; the locustfile's `--p95-budgets` option and `quitting`
listener apply it when `make test-load` runs. These tests pin, without a stack:

- the judging rules, row by row (under, at, and over the budget, a budgeted row with 1
  to 20 requests, which fails only when it has 5 or more and their median is over the
  budget, one with no requests or missing, a row with no budget, a known row with too few
  requests);
- the derivation rule: a budget is max(ceil(1.5 x the worst p95), 250 ms) rounded up
  to locust's recording step at that size, checked at its boundaries and for every
  worst value from 0 to 7000 ms, with the script's copy of locust's rounding compared
  with locust's own function (in a subprocess); the request minimum; any number of
  runs from five up, and fewer refused; a slower green run raising a budget and a
  faster one leaving it;
  a run that is not a green main nightly (red, cancelled, unfinished, another branch,
  another workflow) refused, never counted; the order of the runs and which of tied
  runs is the worst;
- the rule for which runs judge a row (issues #2230 and #2304), over every pattern of
  no, too few, and enough requests in seven runs against a rule written apart from the
  module: a row is judged from its runs with 21 or more requests, budgeted from the
  fifth such run on, and reported with how many it needs until then; a run of 1 to 20
  requests, wherever it is in the store, leaves the budget as it is and is named; a row
  that stops being recorded (in the newest run, in several, or for a while) and one with
  a hole keep the budget, and a run without the row fails; on the checked-in data every
  budget of the rule before #2230 is unchanged;
- a budgeted row whose newest five runs are all thin fails, four do not, and
  `BUDGETS_GIVEN_UP` names one whose budget is given up on purpose; `RETIRED_ROWS` names
  one whose request was removed on purpose (issue #2303); each entry of either mapping
  that no longer holds fails, and so does a removed row that neither the locustfile
  sends nor `RETIRED_ROWS` names; the states a row can be in, sent or not, thin or not,
  named or not, are one table;
- what the refresh prints of each retired row, each budget given up or lost, each row
  that stays thin, each run that missed a budgeted row, and each row that waits;
- that every budget of the checked-in table is that rule applied to the p95 values the
  table itself lists, that the table is exactly what the derivation gives from every run
  of the store (`tests/unit/fixtures/load_p95/`: the artifacts' `load_stats.csv` files
  and `runs.json`), that every stored run is green, records its artifact, and still has
  the SHA-256 recorded at its fetch, that no stored run with 21 or more requests of a row
  is over its budget and none lacks a budgeted row the table does not say it lacks, that
  none of its rows stays
  thin, and that for every budgeted row a p95 of 1.5 times its worst (as locust records
  it) passes and one recording step over the budget fails;
- the store (what it writes it reads back byte for byte; a CSV edited after its fetch,
  a listed run without its CSV, a file the manifest does not list, or files without a
  manifest are refused);
- the refresh through a fake `gh`: every call names the repository, the run listing
  asks for green Nightly runs on main and drops any other record, only runs with a
  live artifact are downloaded and each is recorded with its artifact and digest, a
  rerun counts only when its green attempt made the artifact, a run with two live
  artifacts is not counted, a listing cut at its limit above the newest stored run
  fails, stored runs stay when their artifact has expired, `--offline` calls no `gh`,
  and a refused refresh writes neither the table nor the store;
- reading a log (the last locust run only, which must have exited 0) and a stats CSV;
- the listener on real locust objects, in a subprocess so gevent's monkey patching
  stays out of this process: the option parses, the p95 and the median it judges are the
  ones locust prints and writes to its CSV, every row at 1.5 times its worst passes, a row over
  its budget or without requests sets the exit code to 1, and nothing else ever sets
  it;
- the wiring: `make test-load`'s real recipe (run through make with a stub `uv`)
  passes the table and a `--csv` prefix and returns locust's status, the OIDC load
  writes its CSV too, and nightly.yml uploads the results directory on every run;
- that every request the locustfile names with a variable path or computed query
  parameters gives an explicit `name=`, so its stats row is the same in every run
  (a row whose name changes per run can never be budgeted). Limits: the scan reads
  the calls `self._auth_*` and `<x>.client.<method>` / `client.request` only, a path
  built in a variable counts as variable, a `params=` value that is a name is taken
  as computed, and a call that forwards `**kwargs` (the `_auth_*` wrappers) is left
  to its callers;
- that the table and the locustfile name the same rows, both ways, by method and
  name: a row the locustfile sends that no stored run recorded fails unless
  `NOT_IN_THE_DATA` names it with a reason, a row of the table (budgeted or not) the
  locustfile does not send fails (a retired row is in no section of the table), and so
  does a stale `NOT_IN_THE_DATA` entry; a
  request whose row the scan cannot read fails unless `UNREAD_REQUESTS` names the
  function that holds it with a reason, and so does a stale entry there (how the scan
  reads a row, and what it still does not see, are in the comment above those
  tests).

What these tests do NOT prove: that a real load run on a real stack stays inside the
budgets. That is the nightly's and the gate's load step (NOT RUN here, no stack).
"""

from __future__ import annotations

import ast
import dataclasses
import importlib.util
import itertools
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
LOAD_DIR = REPO / "tests" / "load"
MODULE_PATH = LOAD_DIR / "p95_budgets.py"
LOCUSTFILE = LOAD_DIR / "locustfile.py"
TABLE_PATH = LOAD_DIR / "p95_budgets.json"
FIXTURES = REPO / "tests" / "unit" / "fixtures" / "load_p95"
MAKEFILE = REPO / "Makefile"
NIGHTLY = REPO / ".github" / "workflows" / "nightly.yml"
HAS_MAKE = shutil.which("make") is not None


def _load_module():
    spec = importlib.util.spec_from_file_location("p95_budgets", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


pb = _load_module()
Row = pb.Row


def _table(budgets: dict[str, int], too_few: tuple[str, ...] = ()) -> dict:
    return {
        "budgets": {key: {"budget_ms": ms} for key, ms in budgets.items()},
        "too_few_requests": {key: {"requests": [1] * pb.MIN_RUNS} for key in too_few},
    }


# --- Judging a run -----------------------------------------------------------------

KEY = "GET /api/inventory/devices"


@pytest.mark.parametrize(
    ("row", "failed", "bucket"),
    [
        (Row(requests=80, p95_ms=149), False, "within"),
        (Row(requests=80, p95_ms=150), False, "within"),
        (Row(requests=80, p95_ms=151), True, "over"),
        (Row(requests=21, p95_ms=151), True, "over"),
        (Row(requests=21, p95_ms=150), False, "within"),
        (Row(requests=20, p95_ms=2000), False, "not_judged"),
        (Row(requests=20, p95_ms=5), False, "not_judged"),
        (Row(requests=20, p95_ms=2000, median_ms=150), False, "not_judged"),
        (Row(requests=20, p95_ms=2000, median_ms=151), True, "over"),
        (Row(requests=5, p95_ms=2000, median_ms=151), True, "over"),
        (Row(requests=4, p95_ms=2000, median_ms=2000), False, "not_judged"),
        (Row(requests=21, p95_ms=150, median_ms=151), False, "within"),
        (Row(requests=1, p95_ms=2000), False, "not_judged"),
        (Row(requests=0, p95_ms=0), True, "no_requests"),
        (None, True, "no_requests"),
    ],
    ids=["under", "at", "one-ms-over", "over-at-the-minimum", "at-the-minimum"]
    + ["thin-and-slow", "thin-and-fast", "thin-median-at", "thin-median-over"]
    + ["five-median-over", "four-slow-requests", "median-not-read-from-21"]
    + ["one-slow-request", "zero-requests", "missing"],
)
def test_a_budgeted_row_is_judged_on_its_p95(row, failed, bucket):
    rows = {} if row is None else {KEY: row}
    verdict = pb.evaluate(_table({KEY: 150}), rows)
    assert verdict.failed is failed
    buckets = {
        name: [entry[0] for entry in getattr(verdict, name)]
        for name in ("within", "over", "not_judged", "no_requests", "no_budget", "too_few")
    }
    assert buckets[bucket] == [KEY]
    assert sum(len(keys) for keys in buckets.values()) == 1


def test_the_failure_lines_name_the_row_its_p95_and_its_budget():
    verdict = pb.evaluate(_table({KEY: 150, "POST /api/auth/login": 930}), {KEY: Row(83, 2100)})
    assert verdict.failure_lines() == [
        "p95 over budget: GET /api/inventory/devices: p95 2100 ms, budget 150 ms (83 requests)",
        "p95 budget row recorded no requests: POST /api/auth/login (budget 930 ms); "
        "a renamed or dropped task, or one that never ran",
    ]
    assert verdict.summary() == (
        "p95 budgets: 2 budgeted, 0 within, 1 over, 1 without requests; "
        "0 not judged (under 21 requests); 0 rows with no budget"
    )


def test_a_thin_run_with_one_slow_request_is_said_and_counted_and_passes():
    """Issue #2304: the nightly 51368605738 failed on 14 requests of a budgeted row, whose
    p95 was one request's time; their median was 23 ms."""
    thin, gone = "GET /api/reservations/", "POST /api/auth/login"
    table = _table({KEY: 250, thin: 250, gone: 1200})
    verdict = pb.evaluate(table, {KEY: Row(80, 40), thin: Row(14, 267, 23), gone: Row(103, 700)})
    assert not verdict.failed
    assert verdict.failure_lines() == []
    assert verdict.note_lines() == [
        "p95 not judged: GET /api/reservations/: 14 requests, 21 needed"
    ]
    assert verdict.summary() == (
        "p95 budgets: 3 budgeted, 2 within, 0 over, 0 without requests; "
        "1 not judged (under 21 requests); 0 rows with no budget"
    )
    # A thin row beside one that recorded nothing: that one still fails the run.
    verdict = pb.evaluate(table, {KEY: Row(80, 40), thin: Row(14, 267, 23)})
    assert verdict.failed
    assert [key for key, _ in verdict.no_requests] == [gone]
    assert [key for key, _, _ in verdict.not_judged] == [thin]


def test_a_row_slow_enough_to_be_sent_too_rarely_fails_on_its_median():
    """A locust user waits for each answer, so a slow row is sent less often: 3 seconds
    added to the unread count on a real stack left 19 requests of it."""
    key = "GET /api/notifications/notifications/unread-count"
    verdict = pb.evaluate(_table({key: 250}), {key: Row(19, 3019, 3004)})
    assert verdict.failed
    assert verdict.failure_lines() == [
        f"median over budget: {key}: median 3004 ms, budget 250 ms (19 requests, 21 needed "
        "for a p95)"
    ]
    assert verdict.note_lines() == []
    assert "1 budgeted, 0 within, 1 over" in verdict.summary()


def test_the_median_is_read_from_the_csv_of_every_stored_run():
    rows = [row for _, rows, _ in pb.read_store(FIXTURES) for row in rows.values()]
    assert rows and all(0 <= row.median_ms <= row.p95_ms for row in rows)
    assert Row(20, 900, 120) != Row(20, 900, 121), "the comparisons below would not see it"
    row = pb.parse_stats_csv(
        "Type,Name,Request Count,50%,95%\r\nGET,/a,20,120,900\r\nGET,/b,3,,7\r\n"
    )
    assert [r.median_ms for r in row.values()] == [120, None]


def test_a_row_with_no_budget_passes_and_is_reported_on_its_own_line():
    new = "POST /api/reservations/ [create several]"
    verdict = pb.evaluate(_table({KEY: 150}), {KEY: Row(80, 40), new: Row(12, 5000)})
    assert not verdict.failed
    assert verdict.note_lines() == [
        "p95 no budget: POST /api/reservations/ [create several]: p95 5000 ms over 12 "
        "requests; not judged: tests/load/p95_budgets.json holds 0 of the 5 green runs a "
        "budget needs that recorded it with at least 21 requests, so it needs 5 more"
    ]
    assert verdict.summary().endswith("; 1 rows with no budget")


def test_a_known_row_with_too_few_requests_passes_and_is_only_counted():
    small = "POST /api/cabling/connections/bulk"
    verdict = pb.evaluate(
        _table({KEY: 150}, too_few=(small,)), {KEY: Row(80, 40), small: Row(15, 9000)}
    )
    assert not verdict.failed
    assert verdict.note_lines() == []
    assert [entry[0] for entry in verdict.too_few] == [small]
    assert verdict.table().splitlines()[-1].split() == [
        "too",
        "few",
        "15",
        "9000",
        "-",
        "POST",
        "/api/cabling/connections/bulk",
    ]


def test_the_verdict_table_lists_every_row_with_its_numbers():
    verdict = pb.evaluate(
        _table({KEY: 150, "GET /a": 150, "GET /b": 150, "GET /d": 150}, too_few=("GET /c",)),
        {KEY: Row(83, 2100), "GET /a": Row(30, 20), "GET /new": Row(3, 7), "GET /c": Row(2, 9)}
        | {"GET /d": Row(20, 900)},
    )
    lines = verdict.table().splitlines()
    assert lines[0] == verdict.summary()
    assert lines[2].split() == ["verdict", "requests", "p95", "ms", "budget", "row"]
    assert [line.split()[:4] for line in lines[3:]] == [
        ["OVER", "83", "2100", "150"],
        ["NO", "REQUESTS", "0", "0"],
        ["not", "judged", "20", "900"],
        ["within", "30", "20", "150"],
        ["no", "budget", "3", "7"],
        ["too", "few", "2", "9"],
    ]


# --- Deriving the table ------------------------------------------------------------


def _reference_budget(worst: int) -> int:
    """The rule in integers, written apart from the module: 1.5 x worst rounded up to
    a whole ms, at least 250, then rounded up to a multiple of locust's recording step
    for that size (1 below 100, 10 below 1000, 100 below 10000, else 1000)."""
    raw = max(-(-3 * worst // 2), 250)
    step = 1 if raw < 100 else 10 if raw < 1000 else 100 if raw < 10000 else 1000
    return -(-raw // step) * step


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([6, 9, 4, 5, 4], pb.FLOOR_MS),
        ([166, 166, 166, 166, 166], pb.FLOOR_MS),
        ([1, 1, 1, 1, 167], 260),
        ([201, 1, 1, 1, 1], 310),
        ([660, 1, 1, 1, 1], 990),
        ([666, 1, 1, 1, 1], 1000),
        ([667, 1, 1, 1, 1], 1100),
        ([700, 1, 1, 1, 1], 1100),
        ([734, 1, 1, 1, 1], 1200),
        ([550, 520, 660, 560, 450, 550, 570, 470, 790, 640, 540, 560, 680, 550, 560], 1200),
        ([6666, 1, 1, 1, 1], 10000),
        ([6667, 1, 1, 1, 1], 11000),
    ],
    ids=[
        "tiny",
        "just-under-the-floor",
        "worst-alone-over-the-floor-to-the-10-ms-step",
        "rounded-up-to-the-10-ms-step",
        "on-a-10-ms-step",
        "999-to-1000",
        "1001-to-the-100-ms-step",
        "on-a-100-ms-step",
        "1101-to-1200",
        "login",
        "9999-to-10000",
        "10001-to-the-1000-ms-step",
    ],
)
def test_a_budget_is_the_margin_times_the_worst_rounded_up_to_the_recording_step(values, expected):
    assert (pb.MARGIN, pb.FLOOR_MS) == (1.5, 250)
    assert pb.budget_ms(values) == expected


def test_every_budget_is_the_least_recordable_value_at_or_over_the_margin_times_the_worst():
    for worst in range(0, 7001):
        budget = pb.budget_ms([0, worst // 2, worst])
        raw = max(1.5 * worst, pb.FLOOR_MS)
        assert budget == _reference_budget(worst), worst
        assert budget >= raw, worst
        assert pb.recorded_ms(budget) == budget, worst
        assert pb.recorded_ms(1.5 * worst) <= budget, worst
        assert budget - pb.recording_step_ms(budget - 1) < raw, worst


@pytest.mark.parametrize(
    ("ms", "step"),
    [(0, 1), (99, 1), (99.9, 1), (100, 10), (999, 10), (999.9, 10), (1000, 100)]
    + [(9999, 100), (10000, 1000), (60000, 1000)],
)
def test_the_recording_step_changes_where_locust_s_does(ms, step):
    assert pb.recording_step_ms(ms) == step


_LOCUST_BUCKETS = textwrap.dedent(
    """
    import json, sys
    from locust.stats import bucket_response_time

    values = json.loads(sys.stdin.read())
    print(json.dumps([bucket_response_time(v) for v in values]))
    """
)


def test_recorded_ms_is_locust_s_own_rounding_of_a_response_time():
    """Compared with locust's function, in a subprocess (gevent's monkey patching
    stays out of this process): every whole ms to 20000, every half and quarter ms
    to 2000 and around each step boundary, and 1.5 times every whole ms to 7000. A
    locust upgrade that moves a step or changes how a tie rounds fails here."""
    values: list[float] = list(range(0, 20001))
    values += [n / 4 for n in range(0, 8001)]
    values += [b + d for b in (100, 1000, 10000) for d in (-0.75, -0.5, -0.25, 0.25, 0.5)]
    values += [1.5 * n for n in range(0, 7001)]
    values += [n * 5.0 for n in range(19, 400, 2)]  # 95, 105, ...: halves of 10 ms steps
    values += [n * 50.0 for n in range(19, 400, 2)]  # 950, 1050, ...: halves of 100 ms steps
    result = subprocess.run(
        [sys.executable, "-c", _LOCUST_BUCKETS],
        input=json.dumps(values),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    locust = json.loads(result.stdout.strip().splitlines()[-1])
    mismatched = [
        (v, theirs, pb.recorded_ms(v))
        for v, theirs in zip(values, locust, strict=True)
        if pb.recorded_ms(v) != theirs
    ]
    assert mismatched[:10] == []


def _run(n: int, **changes) -> pb.Run:
    fields = {
        "id": str(1000 + n),
        "created_at": f"2026-12-01T{n:02d}:00:00Z",
        "started_at": f"2026-12-01T{n:02d}:00:00Z",
        "head_sha": f"{n:040x}",
        "branch": "main",
        "workflow": "Nightly",
        "conclusion": "success",
        "event": "schedule",
        "attempt": 1,
    }
    return pb.Run(**{**fields, **changes})


def _derive(per_run: list[dict[str, Row]], changes: dict[int, dict] | None = None) -> dict:
    changes = changes or {}
    pairs = [(_run(n, **changes.get(n, {})), rows) for n, rows in enumerate(per_run)]
    return pb.derive(pairs, "2026-12-09", retired={}, given_up={})


def test_derive_budgets_rows_with_enough_full_runs_and_lists_the_rest():
    many, few, later, newest = "GET /many", "GET /few", "GET /later", "GET /newest"
    once = "GET /once-thin"
    per_run = []
    for n in range(6):
        rows = {
            many: Row(pb.MIN_REQUESTS + n, [300, 100, 200, 500, 400, 450][n]),
            few: Row(pb.MIN_REQUESTS - 1, 10),
            once: Row(20, 9000) if n == 3 else Row(50, 10 + n),
        }
        if n:
            rows[later] = Row(100, 10 + n)
        if n > 3:
            rows[newest] = Row(100, 10)
        per_run.append(rows)
    table = _derive(per_run)
    assert table["budgets"] == {
        many: {
            "requests": [21, 22, 23, 24, 25, 26],
            "p95_ms": [300, 100, 200, 500, 400, 450],
            "worst_ms": 500,
            "worst_run": "1003",
            "budget_ms": 750,
        },
        later: {
            "requests": [0, 100, 100, 100, 100, 100],
            "p95_ms": [None, 11, 12, 13, 14, 15],
            "worst_ms": 15,
            "worst_run": "1005",
            "budget_ms": 250,
        },
        once: {
            "requests": [50, 50, 50, 20, 50, 50],
            "p95_ms": [10, 11, 12, None, 14, 15],
            "worst_ms": 15,
            "worst_run": "1005",
            "budget_ms": 250,
            "thin_runs": ["1003"],
        },
    }
    assert table["waiting_for_runs"] == {
        newest: {"requests": [0, 0, 0, 0, 100, 100], "runs_needed": 3}
    }
    assert table["too_few_requests"] == {few: {"requests": [20] * 6}}
    assert [run["id"] for run in table["runs"]] == [str(1000 + n) for n in range(6)]
    assert table["runs"][0] == {
        "id": "1000",
        "created_at": "2026-12-01T00:00:00Z",
        "head_sha": f"{0:040x}",
    }
    assert (table["margin"], table["floor_ms"], table["min_requests"], table["min_runs"]) == (
        1.5,
        250,
        21,
        5,
    )
    assert json.loads(pb.dump_table(table)) == table


@pytest.mark.parametrize("count", [0, 1, 4])
def test_derive_refuses_fewer_runs_than_the_minimum(count):
    with pytest.raises(ValueError, match=f"at least 5 green runs, not {count}"):
        _derive([{KEY: Row(30, 10)}] * count)


@pytest.mark.parametrize("count", [5, 6, 15, 40])
def test_derive_takes_every_run_it_is_given_from_the_minimum_up(count):
    table = _derive([{KEY: Row(30, 10 + n)} for n in range(count)])
    assert len(table["runs"]) == count
    assert table["budgets"][KEY]["p95_ms"] == [10 + n for n in range(count)]
    assert table["budgets"][KEY]["worst_ms"] == 10 + count - 1


def test_a_slower_green_run_raises_a_budget_and_a_faster_one_never_lowers_it():
    base = [{KEY: Row(30, ms)} for ms in (300, 400, 200, 350, 100)]
    before = _derive(base)["budgets"][KEY]
    slower = _derive([*base, {KEY: Row(30, 500)}])["budgets"][KEY]
    faster = _derive([*base, {KEY: Row(30, 5)}])["budgets"][KEY]
    assert (before["worst_ms"], before["budget_ms"], before["worst_run"]) == (400, 600, "1001")
    assert (slower["worst_ms"], slower["budget_ms"], slower["worst_run"]) == (500, 750, "1005")
    assert (faster["worst_ms"], faster["budget_ms"], faster["worst_run"]) == (400, 600, "1001")


@pytest.mark.parametrize(
    "changes",
    [
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"conclusion": ""},
        {"branch": "fix/some-branch"},
        {"workflow": "CI"},
    ],
    ids=["red", "cancelled", "unfinished", "other-branch", "other-workflow"],
)
def test_derive_never_counts_a_run_that_is_not_a_green_main_nightly(changes):
    per_run = [{KEY: Row(30, 10)}] * 5 + [{KEY: Row(30, 9000)}]
    with pytest.raises(ValueError, match="run 1005 is a .*; only green runs count"):
        _derive(per_run, {5: changes})
    assert _run(5, **changes).not_green() is not None
    assert _run(5).not_green() is None


def test_derive_refuses_a_run_given_twice():
    pairs = [(_run(n), {KEY: Row(30, 10)}) for n in range(5)]
    with pytest.raises(ValueError, match="a run is given twice"):
        pb.derive([*pairs, pairs[0]], "2026-12-09")


def test_derive_orders_the_runs_by_creation_time_then_by_the_id_as_a_number():
    # Ids against the times: the creation time decides, not the id; two runs created
    # in the same second go by the id as a number (999 before 1000, which a string
    # order would reverse).
    order = [("5000", "2026-12-01T01:00:00Z"), ("999", "2026-12-01T02:00:00Z")]
    order += [("1000", "2026-12-01T02:00:00Z"), ("10", "2026-12-01T03:00:00Z")]
    order += [("4000", "2026-12-01T04:00:00Z")]
    pairs = [
        (_run(0, id=run_id, created_at=at), {KEY: Row(30, 10 * (n + 1))})
        for n, (run_id, at) in enumerate(order)
    ]
    for given in (pairs, list(reversed(pairs)), [pairs[n] for n in (3, 0, 4, 2, 1)]):
        table = pb.derive(given, "2026-12-09")
        assert [run["id"] for run in table["runs"]] == ["5000", "999", "1000", "10", "4000"]
        assert table["budgets"][KEY]["p95_ms"] == [10, 20, 30, 40, 50]


def test_the_worst_run_is_the_first_in_run_order_of_those_tied_at_the_worst():
    values = [40, 90, 60, 90, 90]
    pairs = [(_run(n), {KEY: Row(30, ms)}) for n, ms in enumerate(values)]
    for given in (pairs, list(reversed(pairs))):
        entry = pb.derive(given, "2026-12-09")["budgets"][KEY]
        assert (entry["worst_ms"], entry["worst_run"]) == (90, "1001")


# --- Which runs judge a row (issues #2230 and #2304) --------------------------------

ROW, STEADY = "PATCH /api/reservations/[id] [edit devices]", "GET /steady"


def _rows(count: int, ms: int) -> dict[str, Row]:
    """One run's rows: STEADY always, ROW unless `count` is 0."""
    rows = {STEADY: Row(40, 10)}
    if count:
        rows[ROW] = Row(count, ms)
    return rows


def _place(table: dict, key: str) -> str | None:
    """The one section of the table that holds the row, or None."""
    found = [
        section
        for section in ("budgets", "waiting_for_runs", "too_few_requests")
        if key in table[section]
    ]
    assert len(found) <= 1, (key, found)
    return found[0] if found else None


def _fails_without_the_row(table: dict) -> bool:
    """Whether a run that recorded STEADY but not ROW fails against the table."""
    verdict = pb.evaluate(table, {STEADY: Row(40, 10)})
    assert verdict.over == []
    return verdict.failed


def test_a_row_first_recorded_in_a_later_run_is_judged_once_five_runs_recorded_it():
    """INVARIANT 1. Fifteen runs without the row, then one more run at a time with it:
    not in the table, waiting with the number still needed, then budgeted from the fifth
    on, from its own runs' p95 alone."""
    before = [_rows(0, 0)] * 15
    for own in range(0, 8):
        ms = [200 + 10 * n for n in range(own)]
        table = _derive([*before, *(_rows(30, m) for m in ms)])
        verdict = pb.evaluate(table, _rows(30, 9000))
        if own == 0:
            assert _place(table, ROW) is None
        elif own < 5:
            assert table["waiting_for_runs"][ROW] == {
                "requests": [0] * 15 + [30] * own,
                "runs_needed": 5 - own,
            }
        else:
            assert table["budgets"][ROW] == {
                "requests": [0] * 15 + [30] * own,
                "p95_ms": [None] * 15 + ms,
                "worst_ms": ms[-1],
                "worst_run": str(1000 + 15 + own - 1),
                "budget_ms": _reference_budget(ms[-1]),
            }
        assert verdict.failed is (own >= 5), own
        if own < 5:
            assert verdict.note_lines() == [
                f"p95 no budget: {ROW}: p95 9000 ms over 30 requests; not judged: "
                f"tests/load/p95_budgets.json holds {own} of the 5 green runs a budget needs "
                f"that recorded it with at least 21 requests, so it needs {5 - own} more"
            ]
        else:
            assert [entry[0] for entry in verdict.over] == [ROW]


@pytest.mark.parametrize(
    ("counts", "missed"),
    [
        ([30] * 5 + [0], ["1005"]),
        ([30] * 5 + [0] * 4, ["1005", "1006", "1007", "1008"]),
        ([30] * 5 + [0, 0, 30], ["1005", "1006"]),
        ([0, 0] + [30] * 5 + [0], ["1007"]),
        ([30, 30, 0, 30, 30, 30], ["1002"]),
        ([0, 30, 30, 0, 0, 30, 30, 30], ["1003", "1004"]),
        ([30, 0, 30, 0, 30, 0, 30, 0, 30, 0], ["1001", "1003", "1005", "1007", "1009"]),
    ],
    ids=[
        "gone-in-the-newest-run",
        "gone-for-several-runs",
        "gone-then-back",
        "added-later-then-gone",
        "a-hole-in-the-middle",
        "added-later-with-a-hole",
        "every-other-run",
    ],
)
def test_a_row_some_later_run_did_not_record_keeps_its_budget_and_a_run_without_it_fails(
    counts, missed
):
    """INVARIANTS 2 and 3. A run without the row counts as 0 requests: it gives no p95,
    is named, and never takes the budget away, so the next run without the row fails."""
    table = _derive([_rows(count, 300 + n) for n, count in enumerate(counts)])
    entry = table["budgets"][ROW]
    assert entry["requests"] == counts
    assert entry["p95_ms"] == [300 + n if count else None for n, count in enumerate(counts)]
    assert entry["missed_runs"] == missed
    assert entry["worst_ms"] == max(300 + n for n, count in enumerate(counts) if count)
    assert _fails_without_the_row(table)
    lines = pb.change_lines({ROW: 250, STEADY: 250}, table, {ROW, STEADY}, {})
    assert lines == [
        f"  NOT RECORDED: {ROW}: run(s) {', '.join(missed)} did not record it after an "
        "earlier run did; it keeps its budget, so a run without it fails"
    ]


def test_every_pattern_of_seven_runs_is_judged_by_the_rule():
    """The whole space for seven runs, each with no, too few (20), or just enough (21)
    requests of the row, against the rule written apart from the module. A thin run is
    slow here, so a budget that read it would differ."""
    seen = {"budgets": 0, "waiting_for_runs": 0, "too_few_requests": 0, None: 0}
    for counts in itertools.product((0, 20, 21), repeat=7):
        table = _derive([_rows(c, 9000 if c == 20 else 300 + 10 * n) for n, c in enumerate(counts)])
        full = [n for n, count in enumerate(counts) if count == 21]
        thin = [str(1000 + n) for n, count in enumerate(counts) if count == 20]
        if not any(counts):
            expected = None
        elif not full:
            expected = "too_few_requests"
        elif len(full) >= 5:
            expected = "budgets"
        else:
            expected = "waiting_for_runs"
        assert _place(table, ROW) == expected, counts
        assert _fails_without_the_row(table) is (expected == "budgets"), counts
        entry = table[expected][ROW] if expected else {}
        assert entry.get("requests", [0] * 7) == list(counts)
        if expected == "too_few_requests":
            assert set(entry) == {"requests"}, counts
        elif expected:
            assert entry.get("thin_runs", []) == thin, counts
        if expected == "waiting_for_runs":
            assert entry["runs_needed"] == 5 - len(full), counts
        if expected == "budgets":
            assert entry["p95_ms"] == [300 + 10 * n if n in full else None for n in range(7)]
            assert entry["budget_ms"] == _reference_budget(300 + 10 * full[-1]), counts
            missed = [str(1000 + n) for n, c in enumerate(counts) if not c and any(counts[:n])]
            assert entry.get("missed_runs", []) == missed, counts
        seen[expected] += 1
    assert seen == {"budgets": 99, "waiting_for_runs": 1960, "too_few_requests": 127, None: 1}


@pytest.mark.parametrize("at", range(6))
@pytest.mark.parametrize("count", [1, 20])
def test_a_thin_run_anywhere_in_the_store_leaves_the_budget_as_it_is_and_is_named(at, count):
    """Issue #2304: before it, one such run took the budget away for good."""
    full = [_rows(30, 300 + 10 * n) for n in range(5)]
    before = _derive(full)["budgets"][ROW]
    entry = _derive([*full[:at], _rows(count, 9000), *full[at:]])["budgets"][ROW]
    assert (entry["budget_ms"], entry["worst_ms"]) == (before["budget_ms"], 340) == (510, 340)
    assert entry["thin_runs"] == [str(1000 + at)]
    assert entry["p95_ms"][at] is None
    assert [ms for ms in entry["p95_ms"] if ms is not None] == before["p95_ms"]
    assert "missed_runs" not in entry and "thin_runs" not in before


# --- A row that stays thin (issue #2304) --------------------------------------------


@pytest.mark.parametrize(
    ("newest", "thin", "full"),
    [
        ([], 0, 6),
        ([20], 1, 0),
        ([20] * 4, 4, 0),
        ([20] * 5, 5, 0),
        ([1] * 7, 7, 0),
        ([20] * 5 + [21], 0, 1),
        ([20] * 4 + [21, 20], 1, 0),
        ([20, 0, 20, 0, 20, 20, 20], 5, 0),
        ([20] * 5 + [0], 5, 0),
        ([20] * 4 + [0], 4, 0),
        ([0] * 5, 0, 6),
        ([20] + [21] * 4 + [0, 21], 0, 5),
    ],
    ids=["none", "one", "four", "five", "seven", "five-then-full", "a-full-run-between"]
    + ["runs-without-the-row-between", "five-then-gone", "four-then-gone", "only-gone"]
    + ["full-again"],
)
def test_five_thin_runs_in_a_row_from_the_newest_fail_and_four_do_not(newest, thin, full):
    """After six full runs. A run without the row is skipped: it neither ends the thin
    runs in a row nor counts as one."""
    counts = [30] * 6 + newest
    assert pb.THIN_RUNS_LIMIT == 5
    assert pb.runs_in_a_row(counts, thin=True) == thin
    assert pb.runs_in_a_row(counts, thin=False) == full
    table = _derive([_rows(count, 300) for count in counts])
    assert _place(table, ROW) == "budgets"
    assert pb.rows_that_stay_thin(table) == ({ROW: thin} if thin >= 5 else {})


def test_a_row_that_never_had_a_budget_has_none_to_lose_by_staying_thin():
    for counts in ([20] * 9, [30] * 4 + [20] * 9):
        assert pb.rows_that_stay_thin(_derive([_rows(count, 300) for count in counts])) == {}


def test_no_budgeted_row_of_the_checked_in_table_stays_thin():
    thin = pb.rows_that_stay_thin(pb.load_table(TABLE_PATH))
    assert thin == {}, (
        f"the newest runs of these budgeted rows (row: how many) all recorded fewer than "
        f"{pb.MIN_REQUESTS} requests: {thin}. Their budgets judge no p95: raise the weight "
        "of each task or give the budget up, name the row in BUDGETS_GIVEN_UP in "
        "tests/load/p95_budgets.py with the reason, and derive the table again with --offline "
        '(docs/LOAD_TESTING.md, "How the table is derived")'
    )


def test_a_row_recorded_with_no_requests_counts_as_not_recorded():
    per_run = [_rows(0, 0)] + [_rows(30, 50)] * 5
    given = [{**per_run[0], ROW: Row(0, 0)}, *per_run[1:]]
    assert _derive(given) == _derive(per_run)


def _rule_before_2230(runs) -> tuple[dict, dict]:
    """The budgets and the rows without one by the rule before issue #2230, written apart
    from the module: at least 21 requests in EVERY run, one that did not record the row
    counting as 0."""
    budgets, rest = {}, {}
    for key in {key for _, rows in runs for key in rows}:
        requests = [rows[key].requests if key in rows else 0 for _, rows in runs]
        if min(requests) < 21:
            rest[key] = {"requests": requests}
            continue
        p95 = [rows[key].p95_ms for _, rows in runs]
        budgets[key] = {
            "requests": requests,
            "p95_ms": p95,
            "worst_ms": max(p95),
            "worst_run": runs[p95.index(max(p95))][0].id,
            "budget_ms": _reference_budget(max(p95)),
        }
    return budgets, rest


def test_a_row_every_run_recorded_keeps_exactly_the_budget_of_the_rule_before():
    """INVARIANT 4, on the checked-in data: every budget of the rule before #2230 is in
    the table unchanged unless it is given up or retired, and a row that is budgeted now
    and was not is one that some run did not record, or recorded with 1 to 20 requests."""
    stored = [(run, rows) for run, rows, _ in pb.read_store(FIXTURES)]
    before, rest = _rule_before_2230(stored)
    before = {
        k: v for k, v in before.items() if k not in {**pb.RETIRED_ROWS, **pb.BUDGETS_GIVEN_UP}
    }
    table = json.loads(TABLE_PATH.read_text())
    assert before
    assert {key: table["budgets"].get(key) for key in before} == before
    for key in set(table["budgets"]) - set(before):
        assert min(rest[key]["requests"]) < 21, key
        assert sum(count >= 21 for count in rest[key]["requests"]) >= 5, key


def test_a_row_named_as_not_in_the_data_is_reported_as_needing_every_run():
    """INVARIANT 6. No stored run recorded a row of NOT_IN_THE_DATA (the reservation
    edits, availability, the activity reads, the yearly report, the names reads), so each
    passes at any p95 and says it needs five runs."""
    table = pb.load_table(TABLE_PATH)
    recorded = {key for _, rows, _ in pb.read_store(FIXTURES) for key in rows}
    assert not recorded & set(pb.NOT_IN_THE_DATA)
    rows = {key: Row(50, 60_000) for key in pb.NOT_IN_THE_DATA}
    verdict = pb.evaluate(table, rows)
    assert verdict.over == []
    assert [line.endswith(", so it needs 5 more") for line in verdict.note_lines()] == [True] * len(
        rows
    )


def _texts(counts: dict[int, int], **more: Row) -> dict[str, str]:
    """The live artifacts of a refresh: for each run number, STEADY and KEY with that many
    requests (none for 0)."""
    texts = {}
    for n, count in counts.items():
        rows = {STEADY: Row(40, 10), **({KEY: Row(count, 300)} if count else {}), **more}
        texts[str(1000 + n)] = _csv(rows)
    return texts


def test_the_refresh_keeps_a_budget_through_thin_runs_and_says_when_the_row_stays_thin(
    tmp_path, capsys
):
    new = "GET /api/brand/new"
    code, out, _ = _refresh(
        tmp_path, FakeGh([_record(n) for n in range(5)], _texts(dict.fromkeys(range(5), 30)))
    )
    printed = capsys.readouterr().out
    assert code == 0
    assert set(json.loads(out.read_text())["budgets"]) == {STEADY, KEY}
    assert "LOST" not in printed and "more runs needed" not in printed
    live = _texts({5: 30, 6: 20, 7: 7, 8: 0, 9: 1, 10: 20}, **{new: Row(40, 9)})
    live |= _texts({9: 1})
    code, out, _ = _refresh(tmp_path, FakeGh([_record(n) for n in range(5, 11)], live))
    printed = capsys.readouterr().out
    assert code == 0
    entry = json.loads(out.read_text())["budgets"][KEY]
    assert (entry["budget_ms"], entry["thin_runs"]) == (450, ["1006", "1007", "1009", "1010"])
    assert "LOST" not in printed and "STAYS THIN" not in printed
    assert f"  NOT RECORDED: {KEY}: run(s) 1008 did not record it" in printed
    assert "budget yet" not in printed  # five of the new runs recorded it
    code, out, _ = _refresh(tmp_path, FakeGh([_record(11)], _texts({11: 19})))
    printed = capsys.readouterr().out
    assert code == 0
    assert KEY in json.loads(out.read_text())["budgets"]
    assert (
        f"  STAYS THIN: {KEY}: its newest 5 runs recorded fewer than 21 requests of it, and 5 "
        "in a row fail the unit tests: raise its weight or give its budget up, name it in "
        "BUDGETS_GIVEN_UP with the reason, and derive the table again (--offline)\n"
    ) in printed


def test_the_refresh_names_a_row_that_waits_and_a_budget_the_store_no_longer_carries(
    tmp_path, capsys
):
    new = "GET /api/brand/new"
    live = _texts({0: 30, 1: 30, 2: 30}) | _texts({3: 20, 4: 30}, **{new: Row(40, 9)})
    out = tmp_path / "table.json"
    out.write_text(json.dumps(_table({KEY: 450, STEADY: 250})))
    code, out, _ = _refresh(tmp_path, FakeGh([_record(n) for n in range(5)], live))
    printed = capsys.readouterr().out
    assert code == 0
    table = json.loads(out.read_text())
    assert table["waiting_for_runs"][KEY] == {
        "requests": [30, 30, 30, 20, 30],
        "runs_needed": 1,
        "thin_runs": ["1003"],
    }
    assert (
        f"  LOST ITS BUDGET of 450 ms: {KEY}: fewer than 5 stored runs recorded it with at "
        "least 21 requests\n"
    ) in printed
    assert f"  {KEY}: no budget yet, 1 more runs needed\n" in printed
    assert f"  {new}: no budget yet, 3 more runs needed\n" in printed


@pytest.mark.parametrize(
    ("mapping", "word", "section"),
    [
        ("RETIRED_ROWS", "RETIRED", None),
        ("BUDGETS_GIVEN_UP", "BUDGET GIVEN UP", "too_few_requests"),
    ],
)
def test_the_refresh_prints_the_budget_a_named_row_had_and_changes_no_stored_csv(
    tmp_path, capsys, monkeypatch, mapping, word, section
):
    """A budgeted row named with a reason, then `--offline`: its budget goes, the refresh
    says so, the store and every other row stay as they were, and a run without the row
    passes. Without the entry the budget comes back from the same store."""
    live = _texts(dict.fromkeys(range(6), 30))
    code, out, store = _refresh(tmp_path, FakeGh([_record(n) for n in range(6)], live))
    before, files = json.loads(out.read_text()), {p: p.read_bytes() for p in store.iterdir()}
    capsys.readouterr()
    assert code == 0 and pb.evaluate(before, {STEADY: Row(40, 10)}).failed
    monkeypatch.setattr(pb, mapping, {KEY: "its reason (issue #1)"})
    assert _refresh(tmp_path, FakeGh([], {}), "--offline")[0] == 0
    printed = capsys.readouterr().out
    after = json.loads(out.read_text())
    assert (
        f"  {word}: {KEY}: had a budget of 450 ms in the table before: its reason (issue #1)\n"
    ) in printed
    assert "LOST" not in printed
    assert _place(after, KEY) == section
    if section:
        assert after[section][KEY] == {
            "requests": [30] * 6,
            "budget_given_up": "its reason (issue #1)",
        }
    assert after["budgets"] == {STEADY: before["budgets"][STEADY]}
    assert {p: p.read_bytes() for p in store.iterdir()} == files
    assert not pb.evaluate(after, {STEADY: Row(40, 10)}).failed
    assert not pb.evaluate(after, {STEADY: Row(40, 10), KEY: Row(30, 60_000)}).failed
    # The second refresh: the table before holds no budget of it.
    assert _refresh(tmp_path, FakeGh([], {}), "--offline")[0] == 0
    assert f"  {word}: {KEY}: had no budget in the table before: " in capsys.readouterr().out
    monkeypatch.setattr(pb, mapping, {})
    assert _refresh(tmp_path, FakeGh([], {}), "--offline")[0] == 0
    assert json.loads(out.read_text()) == before


def test_the_refresh_says_when_a_retired_row_is_one_no_stored_run_recorded(
    tmp_path, capsys, monkeypatch
):
    """A mistyped entry retires nothing, and the row it meant stays."""
    monkeypatch.setattr(pb, "RETIRED_ROWS", {f"{KEY}s": "a typo"})
    live = _texts(dict.fromkeys(range(5), 30))
    code, out, _ = _refresh(tmp_path, FakeGh([_record(n) for n in range(5)], live))
    assert code == 0
    assert KEY in json.loads(out.read_text())["budgets"]
    assert (
        f"  RETIRED: {KEY}s: had no budget in the table before: a typo; NO STORED RUN RECORDED "
        "IT, so nothing was retired\n"
    ) in capsys.readouterr().out


def test_every_budget_of_the_checked_in_table_is_the_rule_applied_to_its_own_data():
    table = json.loads(TABLE_PATH.read_text())
    ids = [run["id"] for run in table["runs"]]
    assert len(ids) >= pb.MIN_RUNS and len(set(ids)) == len(ids)
    assert (table["margin"], table["floor_ms"], table["min_requests"]) == (1.5, 250, 21)
    assert table["budgets"]
    for key, entry in table["budgets"].items():
        assert len(entry["p95_ms"]) == len(entry["requests"]) == len(ids), key
        full = [count >= table["min_requests"] for count in entry["requests"]]
        assert sum(full) >= table["min_runs"], key
        assert [ms is not None for ms in entry["p95_ms"]] == full, key
        worst = max(ms for ms in entry["p95_ms"] if ms is not None)
        assert entry["worst_ms"] == worst, key
        assert entry["worst_run"] == ids[entry["p95_ms"].index(worst)], key
        assert entry["budget_ms"] >= 1.5 * worst, key
        assert entry["budget_ms"] == _reference_budget(worst), key
    for key, entry in table["too_few_requests"].items():
        assert len(entry["requests"]) == len(ids), key
        given_up = pb.BUDGETS_GIVEN_UP.get(key)
        assert entry.get("budget_given_up") == given_up, key
        assert given_up or 0 < max(entry["requests"]) < table["min_requests"], key
    for key, entry in table["waiting_for_runs"].items():
        full = [count for count in entry["requests"] if count >= table["min_requests"]]
        assert len(entry["requests"]) == len(ids) and full, key
        assert entry["runs_needed"] == table["min_runs"] - len(full) > 0, key
    for key, entry in {**table["budgets"], **table["waiting_for_runs"]}.items():
        assert entry.get("thin_runs", []) == [
            run_id
            for run_id, count in zip(ids, entry["requests"], strict=True)
            if 0 < count < table["min_requests"]
        ], key
    sections = [table[name] for name in ("budgets", "waiting_for_runs", "too_few_requests")]
    assert len(set().union(*sections)) == sum(len(section) for section in sections)


def test_the_checked_in_table_is_what_the_derivation_gives_from_every_stored_run():
    table = json.loads(TABLE_PATH.read_text())
    stored = pb.read_store(FIXTURES)
    again = pb.derive([(run, rows) for run, rows, _ in stored], table["derived_on"])
    assert again == table
    assert TABLE_PATH.read_text() == pb.dump_table(again)
    assert sorted(path.name for path in FIXTURES.iterdir()) == sorted(
        [pb.MANIFEST, *(f"{run.id}.csv" for run, _, _ in stored)]
    )


def test_every_stored_run_is_a_green_main_nightly():
    stored = pb.read_store(FIXTURES)
    assert len(stored) >= pb.MIN_RUNS
    assert [run.not_green() for run, _, _ in stored] == [None] * len(stored)


def test_every_stored_run_records_its_artifact_and_the_digest_of_its_csv():
    """Each record names the repository, the artifact GitHub listed (id, digest,
    creation time) and the SHA-256 of the CSV as fetched; the CSV still has that
    SHA-256 (read_store checks it too), so a hand edit of a stored CSV fails; and the
    artifact was the green attempt's (a run on attempt 1, or an artifact created
    after its attempt started)."""
    records = json.loads((FIXTURES / pb.MANIFEST).read_text())
    assert [set(record) for record in records] == [
        {f.name for f in dataclasses.fields(pb.Run)}
    ] * len(records)
    for run, _, data in pb.read_store(FIXTURES):
        assert run.repository == pb.REPOSITORY, run.id
        assert isinstance(run.artifact_id, int) and run.artifact_id > 0, run.id
        assert (run.artifact_digest or "").startswith("sha256:"), run.id
        assert run.artifact_created_at and run.artifact_created_at > run.started_at, run.id
        assert run.event in ("schedule", "workflow_dispatch"), run.id
        assert run.csv_sha256 == pb.sha256_hex(data), run.id
        artifact = pb.Artifact(
            run.artifact_id, run.id, run.artifact_digest, run.artifact_created_at
        )
        assert run.artifact_problem([artifact]) is None, run.id


def test_a_run_at_the_margin_times_the_worst_passes_every_budget_and_a_step_over_fails():
    """For every budgeted row of the checked-in table: a p95 of exactly 1.5 times the
    row's worst green p95, as locust records it, passes; the budget itself passes;
    the next value locust can record above the budget fails."""
    table = pb.load_table(TABLE_PATH)
    for key, entry in table["budgets"].items():
        budget = entry["budget_ms"]
        at_margin = pb.recorded_ms(1.5 * entry["worst_ms"])
        step_over = budget + pb.recording_step_ms(budget)
        assert pb.recorded_ms(step_over) == step_over, key
        for p95, failed in ((at_margin, False), (budget, False), (step_over, True)):
            verdict = pb.evaluate({"budgets": {key: entry}}, {key: Row(30, p95)})
            assert verdict.failed is failed, (key, p95, budget)
    # The case that made the step rounding necessary: 1.5 x 790 ms is 1185 ms, which
    # locust records as 1200 ms, over a budget of 1185 ms.
    assert (pb.recorded_ms(1185), pb.budget_ms([790])) == (1200, 1200)


def _assert_no_full_run_is_over(table: dict, stored) -> None:
    """A stored run can fail the table only for a budgeted row it did not record, where the
    table's own list says 0 for that run, or on the median of a thin one."""
    for n, (run, rows) in enumerate(stored):
        assert table["runs"][n]["id"] == run.id
        verdict = pb.evaluate(table, rows)
        full_and_over = [key for key, row, _ in verdict.over if row.requests >= pb.MIN_REQUESTS]
        assert full_and_over == [], (run.id, verdict.failure_lines())
        assert [key for key, _ in verdict.no_requests] == [
            key for key, entry in sorted(table["budgets"].items()) if not entry["requests"][n]
        ], run.id
        assert sorted(key for key, _, _ in [*verdict.not_judged, *verdict.over]) == [
            key
            for key, entry in sorted(table["budgets"].items())
            if run.id in entry.get("thin_runs", [])
        ], run.id


def test_the_checked_in_table_loads_and_no_stored_full_run_is_over_a_budget_of_it():
    table = pb.load_table(TABLE_PATH)
    assert "POST /api/auth/login" in table["budgets"]
    _assert_no_full_run_is_over(table, [(run, rows) for run, rows, _ in pb.read_store(FIXTURES)])


def test_a_stored_run_thin_and_slow_before_the_row_had_a_budget_does_not_block_a_refresh():
    """The budget comes from the full runs alone, so a green run stored while the row was
    thin, slow, and not budgeted can have a median over it. That run stays in the store for
    good, so a check that refused it could never be cleared again. A full run over a budget
    is still refused: the rule cannot derive such a table."""
    slow = {STEADY: Row(40, 10, 8), ROW: Row(20, 900, 600)}
    fast = {STEADY: Row(40, 10, 8), ROW: Row(30, 50, 20)}
    stored = [(_run(n), slow if n == 0 else fast) for n in range(6)]
    table = pb.derive(stored, "2026-12-09", {}, {})
    assert table["budgets"][ROW]["budget_ms"] == 250
    assert [key for key, _, _ in pb.evaluate(table, slow).over] == [ROW]
    _assert_no_full_run_is_over(table, stored)
    table["budgets"][ROW]["budget_ms"] = 40
    with pytest.raises(AssertionError, match="p95 over budget"):
        _assert_no_full_run_is_over(table, stored)


@pytest.mark.parametrize(
    "text",
    [
        '{"budgets": {}}',
        '{"budgets": {"GET /x": {"budget_ms": "150"}}}',
        '{"budgets": {"GET /x": {"budget_ms": 150}}, "waiting_for_runs": []}',
        '{"budgets": {"GET /x": {"budget_ms": 150}}, "too_few_requests": []}',
        "[]",
        "not json",
    ],
)
def test_load_table_refuses_a_table_without_whole_ms_budgets(tmp_path, text):
    path = tmp_path / "t.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        pb.load_table(path)


# --- The store of runs -------------------------------------------------------------

CSV_HEAD = "Type,Name,Request Count,95%\n"


def _csv(rows: dict[str, Row]) -> str:
    lines = [
        f"{key.split(' ', 1)[0]},{key.split(' ', 1)[1]},{r.requests},{r.p95_ms}"
        for key, r in rows.items()
    ]
    return CSV_HEAD + "\n".join(lines) + "\n,Aggregated,1,1\n"


def _stored(count: int, ms: int = 100) -> list:
    out = []
    for n in range(count):
        rows = {KEY: Row(30, ms + n)}
        data = _csv(rows).replace("\n", "\r\n").encode()
        run = _run(n, csv_sha256=pb.sha256_hex(data))
        out.append((run, rows, data))
    return out


def test_the_store_reads_back_what_it_wrote_byte_for_byte(tmp_path):
    runs = _stored(5)
    assert all(b"\r\n" in data for _, _, data in runs)
    pb.write_store(tmp_path, list(reversed(runs)))
    assert pb.read_store(tmp_path) == runs
    for run, _, data in runs:
        assert (tmp_path / f"{run.id}.csv").read_bytes() == data
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["runs.json", *(f"{1000 + n}.csv" for n in range(5))]
    )


@pytest.mark.parametrize(
    "edit",
    [
        lambda data: data.replace(b"\r\n", b"\n"),
        lambda data: data.replace(b",30,100", b",30,99"),
        lambda data: data + b"\r\n",
    ],
    ids=["line-ends", "a-number", "a-trailing-line"],
)
def test_a_stored_csv_edited_after_its_fetch_is_refused(tmp_path, edit):
    pb.write_store(tmp_path, _stored(5))
    path = tmp_path / "1000.csv"
    before = path.read_bytes()
    path.write_bytes(edit(before))
    assert path.read_bytes() != before
    with pytest.raises(ValueError, match="1000.csv has SHA-256 .* the file changed after"):
        pb.read_store(tmp_path)


def test_a_stored_run_without_a_recorded_digest_is_read_unchecked(tmp_path):
    runs = [
        (dataclasses.replace(run, csv_sha256=None), rows, data) for run, rows, data in _stored(5)
    ]
    pb.write_store(tmp_path, runs)
    (tmp_path / "1000.csv").write_bytes(_csv({KEY: Row(30, 7)}).encode())
    assert pb.read_store(tmp_path)[0][1] == {KEY: Row(30, 7)}


def test_an_absent_or_empty_store_holds_no_runs(tmp_path):
    assert pb.read_store(tmp_path / "missing") == []
    assert pb.read_store(tmp_path) == []


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda d: (d / "1002.csv").unlink(), "run 1002 is listed in runs.json but has no CSV"),
        (lambda d: (d / "47401653627.txt").write_text("old"), "files runs.json does not list"),
        (lambda d: (d / "runs.json").unlink(), "holds files but no runs.json"),
    ],
    ids=["listed-run-without-csv", "stray-file", "no-manifest"],
)
def test_the_store_refuses_files_its_manifest_does_not_match(tmp_path, damage, message):
    pb.write_store(tmp_path, _stored(5))
    damage(tmp_path)
    with pytest.raises(ValueError, match=message):
        pb.read_store(tmp_path)


# --- Reading locust stats ----------------------------------------------------------

_PREFIX = "full-stack\tUNKNOWN STEP\t2026-12-05T17:37:38.6425377Z "
_HEAD = (
    "Type     Name                    50%    66%    75%    80%    90%    95%    98%    99%  "
    "99.9% 99.99%   100% # reqs"
)
_SEP = "--------|----------------------|--------|------|------|------|------|------|------"


def _locust_tail(code: int, rows: list[str]) -> list[str]:
    return [
        f"[2026-12-05 17:37:38,642] host/INFO/locust.main: Shutting down (exit code {code})",
        "Type     Name    # reqs      # fails |    Avg     Min     Max    Med |   req/s",
        "Response time percentiles (approximated)",
        _HEAD,
        _SEP,
        *rows,
        _SEP,
        "         Aggregated   11  20  36  50  240  240  270  510  1000  1000  1000   300",
        "",
    ]


_OIDC_ROW = "GET      /api/auth/oidc/login  4  5  5  5  6  7  9  9  9  9  9  120"
_LOAD_ROWS = [
    "POST     /api/auth/login  290  290  310  310  360  640  890  920  1000  1000  1000  109",
    "GET      /api/cabling/topologies [search, owner, sort]  10 11 12 14 18 21 22 22 22 22 22 22",
]


@pytest.mark.parametrize("prefix", ["", _PREFIX], ids=["console", "gh-run-view"])
def test_parse_log_reads_the_last_locust_run_only(prefix):
    lines = ["noise", *_locust_tail(0, [_OIDC_ROW]), "pytest noise", *_locust_tail(0, _LOAD_ROWS)]
    rows = pb.parse_log("\n".join(prefix + line for line in lines))
    assert rows == {
        "POST /api/auth/login": Row(109, 640, 290),
        "GET /api/cabling/topologies [search, owner, sort]": Row(22, 21, 10),
    }


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        (["no locust here"], "no finished locust run"),
        ([*_locust_tail(0, _LOAD_ROWS), *_locust_tail(1, _LOAD_ROWS)], "exited 1, not 0"),
        (_locust_tail(0, [])[:1], "no percentile table"),
        (_locust_tail(0, []), "is empty"),
        (_locust_tail(0, ["GET /x 1 2 3"]), "unreadable percentile row"),
    ],
    ids=["no-run", "last-run-red", "no-table", "empty-table", "short-row"],
)
def test_parse_log_refuses_what_is_not_a_green_run_s_table(lines, message):
    with pytest.raises(ValueError, match=message):
        pb.parse_log("\n".join(lines))


def test_parse_stats_csv_reads_request_rows_and_skips_the_aggregate():
    header = (
        "Type,Name,Request Count,Failure Count,Median Response Time,Average Response Time,"
        "Min Response Time,Max Response Time,Average Content Size,Requests/s,Failures/s,"
        "50%,66%,75%,80%,90%,95%,98%,99%,99.9%,99.99%,100%"
    )
    text = "\n".join(
        [
            header,
            'GET,"/api/cabling/topologies [search, owner, sort]",22,0,10,11,3,22,9,0.3,0,'
            "10,11,12,14,18,21,22,22,22,22,22",
            "GET,/api/x,0,0,0,0,0,0,0,0,0,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A,N/A",
            ",Aggregated,22,0,10,11,3,22,9,0.3,0,10,11,12,14,18,21,22,22,22,22,22",
        ]
    )
    assert pb.parse_stats_csv(text) == {
        "GET /api/cabling/topologies [search, owner, sort]": Row(22, 21, 10)
    }
    with pytest.raises(ValueError, match="not a locust stats CSV"):
        pb.parse_stats_csv("a,b\n1,2\n")


def _record(n: int, **changes) -> dict:
    run = _run(n)
    record = {
        "databaseId": int(run.id),
        "createdAt": run.created_at,
        "startedAt": run.started_at,
        "headSha": run.head_sha,
        "headBranch": run.branch,
        "workflowName": run.workflow,
        "conclusion": run.conclusion,
        "event": run.event,
        "attempt": run.attempt,
    }
    return {**record, **changes}


def _artifact(run_id: str, **changes) -> dict:
    record = {
        "id": int(run_id) * 10,
        "run_id": int(run_id),
        "digest": f"sha256:{int(run_id):064x}",
        "created_at": "2026-12-02T00:00:00Z",
    }
    return {**record, **changes}


class FakeGh:
    """`gh` for the refresh: the run listing, the live artifacts (one per run in
    `live` unless `artifacts` lists them), and each download."""

    def __init__(
        self,
        listed: list[dict],
        live: dict[str, str | None],
        artifacts: list[dict] | None = None,
    ):
        self.listed, self.live, self.calls = listed, live, []
        self.artifacts = (
            [_artifact(run_id) for run_id in sorted(live)] if artifacts is None else artifacts
        )

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["run", "list"]:
            return json.dumps(self.listed)
        if args[0] == "api":
            return "".join(f"{json.dumps(a)}\n" for a in self.artifacts)
        if args[:2] == ["run", "download"]:
            text = self.live[args[2]]
            if text is not None:
                Path(args[args.index("--dir") + 1], pb.STATS_CSV).write_bytes(text.encode())
            return ""
        raise AssertionError(f"unexpected gh call {args}")

    def downloaded(self) -> list[str]:
        return [args[2] for args in self.calls if args[:2] == ["run", "download"]]


def _live(count: int, ms: int = 100, first: int = 0) -> dict[str, str]:
    return {str(1000 + n): _csv({KEY: Row(30, ms + n)}) for n in range(first, first + count)}


def test_list_green_runs_asks_gh_for_green_main_nightlies_and_drops_any_other_record():
    listed = [
        _record(0),
        _record(1, conclusion="failure"),
        _record(2, headBranch="fix/x"),
        _record(3, workflowName="CI"),
        _record(4, event="workflow_dispatch"),
    ]
    gh = FakeGh(listed, {})
    green, refused = pb.list_green_runs(gh)
    assert gh.calls == [
        [
            "run",
            "list",
            "--repo",
            "vendrabuck/HERD",
            "--workflow",
            "nightly.yml",
            "--branch",
            "main",
            "--status",
            "success",
            "--limit",
            "200",
            "--json",
            "databaseId,createdAt,startedAt,headSha,headBranch,workflowName,conclusion,"
            "event,attempt",
        ]
    ]
    assert [run.id for run in green] == ["1000", "1004"]
    assert green[0] == _run(0)
    assert green[1] == _run(4, event="workflow_dispatch")
    assert [line.split(" is ")[0] for line in refused] == ["run 1001", "run 1002", "run 1003"]
    assert all(line.endswith(": not counted") for line in refused)


def test_live_artifacts_lists_the_unexpired_stats_artifacts_of_the_repository_in_one_call():
    artifacts = [_artifact("7"), _artifact("9", digest=None), _artifact("9", id=91)]
    gh = FakeGh([], {}, artifacts)
    assert pb.live_artifacts(gh) == {
        "7": [pb.Artifact(70, "7", f"sha256:{7:064x}", "2026-12-02T00:00:00Z")],
        "9": [
            pb.Artifact(90, "9", None, "2026-12-02T00:00:00Z"),
            pb.Artifact(91, "9", f"sha256:{9:064x}", "2026-12-02T00:00:00Z"),
        ],
    }
    assert gh.calls == [
        [
            "api",
            "--paginate",
            "repos/vendrabuck/HERD/actions/artifacts?name=nightly-load-stats&per_page=100",
            "--jq",
            ".artifacts[] | select(.expired | not) | "
            "{id, run_id: .workflow_run.id, digest, created_at} | @json",
        ]
    ]


def test_every_gh_call_names_the_repository_from_one_constant(tmp_path):
    gh = FakeGh([_record(n) for n in range(5)], _live(5))
    code, _, _ = _refresh(tmp_path, gh)
    assert code == 0
    assert pb.REPOSITORY == "vendrabuck/HERD"
    for args in gh.calls:
        if args[0] == "api":
            assert args[2].startswith(f"repos/{pb.REPOSITORY}/"), args
        else:
            assert args[args.index("--repo") + 1] == pb.REPOSITORY, args
    assert len(gh.calls) == 7


def test_fetch_stats_returns_the_csv_bytes_and_refuses_an_artifact_without_it():
    with pytest.raises(RuntimeError, match="run 7: the nightly-load-stats artifact has no"):
        pb.fetch_stats("7", FakeGh([], {"7": None}))
    assert pb.fetch_stats("8", FakeGh([], {"8": "a,b\r\n1,2\r\n"})) == b"a,b\r\n1,2\r\n"


def _refresh(tmp_path, gh, *extra) -> tuple[int, Path, Path]:
    out, store = tmp_path / "table.json", tmp_path / "store"
    code = pb.main(
        ["--store", str(store), "--out", str(out), "--date", "2026-12-09", *extra], gh=gh
    )
    return code, out, store


def test_a_refresh_counts_every_green_run_with_a_live_artifact_and_nothing_else(tmp_path, capsys):
    live = _live(5)
    live["1005"] = _csv({KEY: Row(30, 9000)})  # a red run's artifact: never read
    listed = [_record(n) for n in range(5)] + [
        _record(5, conclusion="failure"),
        _record(6),  # green, but its artifact is gone
    ]
    gh = FakeGh(listed, live)
    code, out, store = _refresh(tmp_path, gh)
    assert code == 0, capsys.readouterr().err
    table = json.loads(out.read_text())
    assert [run["id"] for run in table["runs"]] == ["1000", "1001", "1002", "1003", "1004"]
    assert table["budgets"][KEY]["worst_ms"] == 104
    assert sorted(gh.downloaded()) == ["1000", "1001", "1002", "1003", "1004"]
    assert [run.id for run, _, _ in pb.read_store(store)] == [run["id"] for run in table["runs"]]
    printed = capsys.readouterr().out
    assert "run 1005 is a 'failure' run of 'Nightly' on 'main'" in printed
    assert "1 green runs from 1006 to 1006 have no live nightly-load-stats artifact" in printed
    assert "5 green runs (5 new: 1000, 1001, 1002, 1003, 1004)" in printed


def test_a_refresh_stores_the_csv_bytes_and_records_the_artifact_and_the_digest(tmp_path):
    live = {run_id: text.replace("\n", "\r\n") for run_id, text in _live(5).items()}
    gh = FakeGh([_record(n, event="workflow_dispatch") for n in range(5)], live)
    code, _, store = _refresh(tmp_path, gh)
    assert code == 0
    records = json.loads((store / pb.MANIFEST).read_text())
    for n, record in enumerate(records):
        run_id = str(1000 + n)
        data = live[run_id].encode()
        assert (store / f"{run_id}.csv").read_bytes() == data
        assert record == {
            **dataclasses.asdict(_run(n, event="workflow_dispatch")),
            "repository": "vendrabuck/HERD",
            "artifact_id": int(run_id) * 10,
            "artifact_digest": f"sha256:{int(run_id):064x}",
            "artifact_created_at": "2026-12-02T00:00:00Z",
            "csv_sha256": pb.sha256_hex(data),
        }


@pytest.mark.parametrize(
    ("attempt", "started_at", "artifact_created_at", "refusal"),
    [
        (1, "2026-12-03T00:00:00Z", "2026-12-02T00:00:00Z", None),
        (2, "2026-12-01T09:00:00Z", "2026-12-01T09:40:00Z", None),
        (2, "2026-12-01T09:00:00Z", "2026-12-01T08:40:00Z", "an earlier attempt may have made it"),
        (3, "2026-12-01T09:00:00Z", "2026-12-01T09:00:00Z", "an earlier attempt may have made it"),
        (2, "2026-12-01T09:00:00Z", None, "which attempt made the artifact cannot be told"),
        (2, "", "2026-12-01T09:40:00Z", "which attempt made the artifact cannot be told"),
    ],
    ids=[
        "first-attempt",
        "made-by-the-green-attempt",
        "made-before-the-green-attempt",
        "made-as-the-attempt-started",
        "no-artifact-time",
        "no-attempt-start",
    ],
)
def test_a_rerun_counts_only_when_its_green_attempt_made_the_artifact(
    tmp_path, capsys, attempt, started_at, artifact_created_at, refusal
):
    listed = [_record(n) for n in range(5)]
    listed.append(_record(5, attempt=attempt, startedAt=started_at))
    live = {**_live(5), "1005": _csv({KEY: Row(30, 700)})}
    artifacts = [_artifact(run_id) for run_id in sorted(live)]
    artifacts[-1]["created_at"] = artifact_created_at
    gh = FakeGh(listed, live, artifacts)
    code, out, store = _refresh(tmp_path, gh)
    assert code == 0, capsys.readouterr().err
    printed = capsys.readouterr().out
    ids = [run["id"] for run in json.loads(out.read_text())["runs"]]
    if refusal is None:
        assert "1005" in ids and "1005" in gh.downloaded()
        assert ": not counted" not in printed
    else:
        assert "1005" not in ids and "1005" not in gh.downloaded()
        assert f"run 1005 is on attempt {attempt}" in printed
        assert f"{refusal}: not counted" in printed
        assert not (store / "1005.csv").exists()


def test_a_run_with_two_live_artifacts_of_the_name_is_not_counted(tmp_path, capsys):
    live = {**_live(5), "1005": _csv({KEY: Row(30, 700)})}
    artifacts = [_artifact(run_id) for run_id in sorted(live)] + [_artifact("1005", id=99)]
    gh = FakeGh([_record(n) for n in range(6)], live, artifacts)
    code, out, _ = _refresh(tmp_path, gh)
    assert code == 0, capsys.readouterr().err
    assert "1005" not in gh.downloaded()
    assert (
        "run 1005 has 2 live nightly-load-stats artifacts [99, 10050], so which one the "
        "download reads cannot be told: not counted"
    ) in capsys.readouterr().out
    assert len(json.loads(out.read_text())["runs"]) == 5


@pytest.mark.parametrize(
    ("listed_count", "oldest_offset", "stored", "refused"),
    [
        (6, 0, True, True),
        (6, -1, True, False),
        (6, -2, True, False),
        (5, 0, True, False),
        (6, 0, False, True),
        (5, 0, False, False),
    ],
    ids=[
        "full-and-newer-than-the-store",
        "full-and-reaching-the-newest-stored-run",
        "full-and-older-than-the-newest-stored-run",
        "one-short-of-the-limit",
        "full-and-the-store-empty",
        "one-short-and-the-store-empty",
    ],
)
def test_a_listing_cut_at_the_limit_above_every_stored_run_fails_the_refresh(
    tmp_path, capsys, monkeypatch, listed_count, oldest_offset, stored, refused
):
    """The store holds runs 0 to 4 (the newest is run 4) when `stored`; the listing
    returns `listed_count` green runs, the oldest of them run 5 + oldest_offset."""
    monkeypatch.setattr(pb, "LIST_LIMIT", 6)
    store = tmp_path / "store"
    if stored:
        pb.write_store(store, _stored(5))
    first = 5 + oldest_offset
    listed = [_record(n) for n in reversed(range(first, first + listed_count))]
    live = _live(listed_count, first=first)
    gh = FakeGh(listed, live)
    code, out, _ = _refresh(tmp_path, gh)
    err = capsys.readouterr().err
    assert gh.calls[0][gh.calls[0].index("--limit") + 1] == "6"
    if refused:
        assert code == 1
        assert f"gh run list returned {listed_count} runs, the limit LIST_LIMIT" in err
        assert f"the oldest of them, {1000 + first}" in err
        assert "green runs between the two may be missing" in err
        assert not out.exists()
        assert gh.downloaded() == []
    else:
        assert code == 0, err
        assert out.exists()


def test_a_refresh_keeps_stored_runs_never_reads_them_again_and_adds_slower_ones(tmp_path, capsys):
    store = tmp_path / "store"
    pb.write_store(store, _stored(5, ms=100))
    listed = [_record(n) for n in range(6)]
    # 1001 to 1004 expired; 1000's artifact is still live, with other numbers in it,
    # and must not be read again: the store's copy is the one that counts.
    live = {"1000": _csv({KEY: Row(30, 5000)}), "1005": _csv({KEY: Row(30, 300)})}
    gh = FakeGh(listed, live)
    code, out, _ = _refresh(tmp_path, gh)
    assert code == 0, capsys.readouterr().err
    table = json.loads(out.read_text())
    assert len(table["runs"]) == 6
    assert table["budgets"][KEY]["p95_ms"] == [100, 101, 102, 103, 104, 300]
    assert (table["budgets"][KEY]["worst_run"], table["budgets"][KEY]["budget_ms"]) == ("1005", 450)
    assert gh.downloaded() == ["1005"]
    assert len(pb.read_store(store)) == 6


def test_an_offline_refresh_calls_no_gh(tmp_path):
    pb.write_store(tmp_path / "store", _stored(5))
    gh = FakeGh([], {})
    code, out, _ = _refresh(tmp_path, gh, "--offline")
    assert (code, gh.calls) == (0, [])
    assert len(json.loads(out.read_text())["runs"]) == 5


@pytest.mark.parametrize(
    ("live", "message"),
    [
        (_live(4), "at least 5 green runs, not 4"),
        ({**_live(4), "1004": None}, "run 1004: the nightly-load-stats artifact has no"),
    ],
    ids=["too-few-runs", "artifact-without-csv"],
)
def test_a_refused_refresh_writes_nothing(tmp_path, capsys, live, message):
    gh = FakeGh([_record(n) for n in range(5)], live)
    code, out, store = _refresh(tmp_path, gh)
    assert code == 1
    assert message in capsys.readouterr().err
    assert not out.exists()
    assert not store.exists()


def test_main_dates_the_table_with_the_utc_day_when_no_date_is_given(tmp_path):
    from datetime import datetime, timedelta, timezone

    def clock(tz):
        # 23:30 on Dec 4 in UTC-8 is Dec 5 in UTC: the table must say Dec 5.
        local = datetime(2026, 12, 4, 23, 30, tzinfo=timezone(timedelta(hours=-8)))
        return local.astimezone(tz)

    store, out = tmp_path / "store", tmp_path / "t.json"
    pb.write_store(store, _stored(5))
    argv = ["--offline", "--store", str(store), "--out", str(out)]
    assert pb.main(argv, gh=FakeGh([], {}), clock=clock) == 0
    assert json.loads(out.read_text())["derived_on"] == "2026-12-05"


def test_main_refuses_a_run_id_on_the_command_line(tmp_path):
    with pytest.raises(SystemExit) as exit_info:
        pb.main(["47720867091", "--out", str(tmp_path / "t.json")], gh=FakeGh([], {}))
    assert exit_info.value.code == 2
    assert not (tmp_path / "t.json").exists()


# --- The listener on real locust objects -------------------------------------------

_CHILD = textwrap.dedent(
    """
    import csv, io, json, logging, sys
    from pathlib import Path

    spec = json.loads(sys.stdin.read())
    sys.path.insert(0, spec["load_dir"])
    import locust
    from locust.argument_parser import get_parser
    from locust.env import Environment
    from locust.stats import PERCENTILES_TO_REPORT, StatsCSV, get_percentile_stats_summary
    import importlib.util

    messages = []

    class Keep(logging.Handler):
        def emit(self, record):
            messages.append((record.levelname, record.getMessage()))

    logging.getLogger().addHandler(Keep())
    logging.getLogger().setLevel(logging.INFO)
    module_spec = importlib.util.spec_from_file_location("locustfile", spec["locustfile"])
    locustfile = importlib.util.module_from_spec(module_spec)
    sys.modules["locustfile"] = locustfile
    module_spec.loader.exec_module(locustfile)
    import p95_budgets

    results = {}
    for case in spec["cases"]:
        messages.clear()
        options = get_parser().parse_args(case["argv"])
        env = Environment(events=locust.events, parsed_options=options)
        for method, name, times in case["requests"]:
            for t in times:
                env.stats.log_request(method, name, t, 0)
        for method, name in case.get("errors", []):
            env.stats.log_error(method, name, "boom")
        observed = p95_budgets.observed(env.stats.entries)
        buffer = io.StringIO()
        StatsCSV(env, PERCENTILES_TO_REPORT).requests_csv(csv.writer(buffer))
        printed = "\\n".join(
            ["Shutting down (exit code 0)", *get_percentile_stats_summary(env.stats)]
        )
        same = (
            not observed
            or p95_budgets.parse_stats_csv(buffer.getvalue()) == observed
            and p95_budgets.parse_log(printed) == observed
        )
        locust.events.quitting.fire(environment=env, reverse=True)
        prefix = getattr(options, "csv_prefix", None)
        report = Path(f"{prefix}_p95_budgets.txt") if prefix else None
        results[case["id"]] = {
            "option": options.p95_budgets,
            "exit_code": env.process_exit_code,
            "messages": messages[:],
            "report": report.read_text() if report and report.is_file() else None,
            "same_p95": same,
        }
    print(json.dumps(results))
    """
)


def _requests_at(table: dict, ms_of) -> list:
    return [
        [key.split(" ", 1)[0], key.split(" ", 1)[1], [ms_of(key, entry)] * 30]
        for key, entry in table["budgets"].items()
    ]


# A budgeted row with this many requests, this many of them slow and the rest exactly at
# the budget, and whether its median, as locust computes it, is over the budget.
_THIN_LOGINS = [(4, 4, False), (5, 2, False), (5, 3, True), (6, 2, False), (6, 3, True)] + [
    (19, 9, False),
    (19, 10, True),
    (20, 0, False),
    (20, 9, False),
    (20, 10, True),
]


@pytest.fixture(scope="module")
def listener_results(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("listener")
    table = json.loads(TABLE_PATH.read_text())
    at_budget = _requests_at(table, lambda key, entry: entry["budget_ms"])
    over = _requests_at(
        table, lambda key, entry: 2000 if key == "GET /api/inventory/devices" else 5
    )
    budgets = ["--p95-budgets", str(TABLE_PATH)]
    login = table["budgets"]["POST /api/auth/login"]["budget_ms"]

    def p95_at(ms_of) -> list:
        # 29 requests at the time, one slower: locust's p95 of 30 is the 29th
        # slowest, recorded at the time's step, and the slow one keeps it from
        # being held down to the slowest request.
        return [
            [key.split(" ", 1)[0], key.split(" ", 1)[1], [t] * 29 + [2 * t + 5000]]
            for key, entry in table["budgets"].items()
            for t in [ms_of(entry)]
        ]

    spec = {
        "load_dir": str(LOAD_DIR),
        "locustfile": str(LOCUSTFILE),
        "cases": [
            {
                "id": "margin-times-worst",
                "argv": ["--headless", *budgets],
                "requests": p95_at(lambda entry: 1.5 * entry["worst_ms"]),
            },
            {
                "id": "step-over",
                "argv": ["--headless", *budgets],
                "requests": p95_at(
                    lambda entry: entry["budget_ms"] + pb.recording_step_ms(entry["budget_ms"])
                ),
            },
            {
                "id": "at-budget-plus-new",
                "argv": ["--headless", *budgets, "--csv", str(tmp / "green")],
                "requests": [*at_budget, ["GET", "/api/brand/new", [9000]]],
            },
            {
                "id": "one-over",
                "argv": ["--headless", *budgets, "--csv", str(tmp / "slow")],
                "requests": over,
            },
            {
                "id": "one-dropped",
                "argv": ["--headless", *budgets],
                "requests": [r for r in at_budget if r[1] != "/api/auth/login"],
            },
            {
                "id": "one-thin",
                "argv": ["--headless", *budgets, "--csv", str(tmp / "thin")],
                "requests": [r for r in at_budget if r[1] != "/api/auth/login"]
                + [["POST", "/api/auth/login", [100] * 11 + [9000] * 9]],
            },
            {
                "id": "one-thin-and-slow",
                "argv": ["--headless", *budgets],
                "requests": [r for r in at_budget if r[1] != "/api/auth/login"]
                + [["POST", "/api/auth/login", [100] * 10 + [9000] * 10]],
            },
            *(
                {
                    "id": f"{count}-requests-{slow}-slow",
                    "argv": ["--headless", *budgets],
                    "requests": [r for r in at_budget if r[1] != "/api/auth/login"]
                    + [["POST", "/api/auth/login", [login] * (count - slow) + [9000] * slow]],
                }
                for count, slow, _ in _THIN_LOGINS
            ),
            {
                "id": "one-at-the-minimum",
                "argv": ["--headless", *budgets],
                "requests": [r for r in at_budget if r[1] != "/api/auth/login"]
                + [["POST", "/api/auth/login", [9000] * 21]],
            },
            {
                "id": "errors-only",
                "argv": ["--headless", *budgets],
                "requests": at_budget,
                "errors": [["GET", "/api/inventory/devices"]],
            },
            {
                "id": "no-option",
                "argv": ["--headless", "--csv", str(tmp / "plain")],
                "requests": over,
            },
            {
                "id": "varied",
                "argv": ["--headless"],
                "requests": [
                    ["GET", "/api/v", list(range(3, 400, 9))],
                    ["POST", "/api/w [x, y]", [5, 1200, 7, 35, 990, 101, 99, 3000, 64]],
                    ["GET", "/api/one", [77]],
                    # The 94th, 95th, and 96th percentiles of these are three times.
                    ["GET", "/api/hundred", list(range(1, 100)) + [150]],
                ],
            },
            {
                "id": "unreadable-table",
                "argv": ["--headless", "--p95-budgets", str(tmp / "missing.json")],
                "requests": at_budget,
            },
        ],
    }
    result = subprocess.run(
        [sys.executable, "-c", _CHILD],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        timeout=180,
        cwd=tmp,
        env={**os.environ, "HERD_LOAD_OIDC": ""},
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout.strip().splitlines()[-1]), tmp


def test_the_listener_passes_a_run_at_its_budgets_and_reports_a_new_row(listener_results):
    results, tmp = listener_results
    green = results["at-budget-plus-new"]
    assert green["option"] == str(TABLE_PATH)
    assert green["same_p95"] is True
    assert green["exit_code"] is None
    assert ["INFO"] * 2 == [level for level, _ in green["messages"]]
    assert green["messages"][0][1].startswith("p95 no budget: GET /api/brand/new: p95 9000 ms")
    count = len(json.loads(TABLE_PATH.read_text())["budgets"])
    assert green["messages"][1][1].startswith(
        f"p95 budgets: {count} budgeted, {count} within, 0 over"
    )
    assert green["report"].splitlines()[0] == green["messages"][1][1]
    assert (tmp / "green_p95_budgets.txt").is_file()


def test_real_locust_passes_every_row_at_the_margin_times_its_worst_and_fails_a_step_over(
    listener_results,
):
    """The listener on real locust stats: every budgeted row with a p95 of exactly 1.5
    times its worst green p95 passes, as locust records that time; every row one
    recording step over its budget fails, each by name."""
    results = listener_results[0]
    count = len(json.loads(TABLE_PATH.read_text())["budgets"])
    at_margin = results["margin-times-worst"]
    assert at_margin["same_p95"] is True
    assert at_margin["exit_code"] is None, at_margin["messages"]
    assert at_margin["messages"][-1][1].startswith(
        f"p95 budgets: {count} budgeted, {count} within, 0 over"
    )
    over = results["step-over"]
    assert over["exit_code"] == 1
    failures = [text for level, text in over["messages"] if level == "ERROR"]
    assert len(failures) == count
    assert all(text.startswith("p95 over budget: ") for text in failures)
    for key, entry in json.loads(TABLE_PATH.read_text())["budgets"].items():
        budget = entry["budget_ms"]
        over_by_a_step = budget + pb.recording_step_ms(budget)
        assert f"p95 over budget: {key}: p95 {over_by_a_step} ms, budget {budget} ms" in [
            text.rsplit(" (", 1)[0] for text in failures
        ]


def test_the_judged_p95_is_the_one_locust_prints_and_writes_to_its_csv(listener_results):
    varied = listener_results[0]["varied"]
    assert varied["same_p95"] is True
    assert (varied["exit_code"], varied["messages"]) == (None, [])


def test_the_listener_fails_a_row_over_its_budget_by_name(listener_results):
    slow = listener_results[0]["one-over"]
    assert slow["exit_code"] == 1
    assert slow["same_p95"] is True
    assert (
        "ERROR",
        "p95 over budget: GET /api/inventory/devices: p95 2000 ms, budget 250 ms (30 requests)",
    ) in [tuple(m) for m in slow["messages"]]
    assert "OVER               30    2000     250  GET /api/inventory/devices" in slow["report"]


def test_the_listener_fails_a_budgeted_row_that_recorded_nothing(listener_results):
    dropped = listener_results[0]["one-dropped"]
    assert dropped["exit_code"] == 1
    assert dropped["report"] is None
    assert any(
        level == "ERROR"
        and text.startswith("p95 budget row recorded no requests: POST /api/auth/login (")
        for level, text in dropped["messages"]
    )


def test_the_listener_passes_a_thin_budgeted_row_says_so_and_judges_it_from_21(listener_results):
    results, _ = listener_results
    count = len(json.loads(TABLE_PATH.read_text())["budgets"])
    thin = results["one-thin"]
    assert thin["same_p95"] is True
    assert thin["exit_code"] is None
    assert [tuple(m) for m in thin["messages"]] == [
        ("INFO", "p95 not judged: POST /api/auth/login: 20 requests, 21 needed"),
        (
            "INFO",
            f"p95 budgets: {count} budgeted, {count - 1} within, 0 over, 0 without requests; "
            "1 not judged (under 21 requests); 0 rows with no budget",
        ),
    ]
    budget = json.loads(TABLE_PATH.read_text())["budgets"]["POST /api/auth/login"]["budget_ms"]
    assert f"not judged         20    9000 {budget:>7}  POST /api/auth/login" in thin["report"]
    slow = results["one-thin-and-slow"]
    assert slow["exit_code"] == 1
    assert slow["messages"][0][1].startswith(
        "median over budget: POST /api/auth/login: median 9000"
    )
    enough = results["one-at-the-minimum"]
    assert enough["exit_code"] == 1
    assert enough["messages"][0][1].startswith("p95 over budget: POST /api/auth/login: p95 9000")


@pytest.mark.parametrize(("count", "slow", "fails"), _THIN_LOGINS)
def test_the_listener_fails_a_thin_row_once_half_of_its_requests_are_slow(
    listener_results, count, slow, fails
):
    """Five to twenty requests, on locust's own median: of an even count it is the slower of
    the two in the middle, a median at the budget passes, and four requests are never
    judged. Each such row is counted once in the summary, as over or as not judged."""
    result = listener_results[0][f"{count}-requests-{slow}-slow"]
    assert result["same_p95"] is True
    assert result["exit_code"] == (1 if fails else None)
    table = json.loads(TABLE_PATH.read_text())["budgets"]
    budget = table["POST /api/auth/login"]["budget_ms"]
    line = (
        [
            "ERROR",
            f"median over budget: POST /api/auth/login: median 9000 ms, budget {budget} ms "
            f"({count} requests, 21 needed for a p95)",
        ]
        if fails
        else ["INFO", f"p95 not judged: POST /api/auth/login: {count} requests, 21 needed"]
    )
    over, not_judged = (1, 0) if fails else (0, 1)
    assert result["messages"] == [
        line,
        [
            "INFO",
            f"p95 budgets: {len(table)} budgeted, {len(table) - 1} within, {over} over, "
            f"0 without requests; {not_judged} not judged (under 21 requests); "
            "0 rows with no budget",
        ],
    ]


def test_the_listener_never_clears_the_exit_code_locust_gives_request_errors(listener_results):
    errors = listener_results[0]["errors-only"]
    # None leaves locust's own rule in force: a run with request errors exits 1.
    assert errors["exit_code"] is None


def test_without_the_option_nothing_is_judged(listener_results):
    plain = listener_results[0]["no-option"]
    assert (plain["option"], plain["exit_code"], plain["messages"], plain["report"]) == (
        "",
        None,
        [],
        None,
    )


def test_an_unreadable_table_fails_the_run(listener_results):
    broken = listener_results[0]["unreadable-table"]
    assert broken["exit_code"] == 1
    assert broken["messages"][0][0] == "ERROR"
    assert "cannot read the table" in broken["messages"][0][1]


# --- Wiring ------------------------------------------------------------------------


def _scratch_checkout(tmp_path: Path, uv_status: int) -> tuple[Path, dict, Path]:
    root = tmp_path / "checkout"
    (root / "tests" / "load").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "uv-calls.json"
    stub = bin_dir / "uv"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$PWD" "$@" > {calls}\nexit {uv_status}\n')
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "HERD_BASE_URL": "https://203.0.113.5/api",
    }
    return root, env, calls


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize("uv_status", [0, 1, 3])
@pytest.mark.parametrize(
    ("results_dir", "tmpdir", "expected_dir"),
    [
        (None, "/scratch-tmp", "/scratch-tmp/herd-load-results"),
        (None, None, "/tmp/herd-load-results"),
        (None, "", "/tmp/herd-load-results"),
        ("/srv/load-results", "/scratch-tmp", "/srv/load-results"),
    ],
    ids=["tmpdir", "tmpdir-unset", "tmpdir-empty", "results-dir"],
)
def test_make_test_load_passes_the_budgets_and_a_csv_prefix_and_keeps_locust_s_status(
    tmp_path, uv_status, results_dir, tmpdir, expected_dir
):
    root, env, calls = _scratch_checkout(tmp_path, uv_status)
    assert "TMPDIR" not in env
    if tmpdir is not None:
        env["TMPDIR"] = tmpdir
    if results_dir:
        env["HERD_LOAD_RESULTS_DIR"] = results_dir
    result = subprocess.run(
        ["make", "-s", "-C", str(root), "test-load"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is (uv_status == 0), result.stdout + result.stderr
    cwd, *args = calls.read_text().splitlines()
    assert Path(cwd) == root / "tests" / "load"
    assert args == [
        "run",
        "locust",
        "-f",
        "locustfile.py",
        "--host",
        "https://203.0.113.5",
        "--headless",
        "-u",
        "20",
        "-r",
        "5",
        "--run-time",
        "1m",
        "--csv",
        f"{expected_dir}/load",
        "--p95-budgets",
        "p95_budgets.json",
    ]
    assert (
        f"Load stats and the p95 budget verdict: {expected_dir}/load_stats.csv, "
        f"{expected_dir}/load_p95_budgets.txt"
    ) in result.stdout
    assert (LOAD_DIR / "p95_budgets.json").is_file()


def test_the_oidc_sign_in_load_writes_its_csv_beside_test_load_s():
    text = MAKEFILE.read_text()
    recipe = text[text.index("\n_gate-oidc-stack-tests:") :]
    recipe = recipe[: recipe.index("\n\n")]
    locust = [line for line in recipe.splitlines() if "--run-time 30s" in line]
    assert len(locust) == 1 and '--csv "$(HERD_LOAD_RESULTS_DIR)/oidc"' in locust[0], locust
    assert "--p95-budgets" not in recipe


def _nightly_job() -> dict:
    return yaml.safe_load(NIGHTLY.read_text())["jobs"]["full-stack"]


def test_nightly_points_the_results_dir_into_the_workspace_and_uploads_it_on_every_run():
    job = _nightly_job()
    assert job["env"]["HERD_LOAD_RESULTS_DIR"] == "${{ github.workspace }}/load-results"
    steps = job["steps"]
    load = next(i for i, s in enumerate(steps) if "make test-load" in str(s.get("run", "")))
    oidc = next(i for i, s in enumerate(steps) if "_gate-oidc-stack-tests" in str(s.get("run", "")))
    uploads = [
        (i, s)
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("actions/upload-artifact")
        and s["with"]["name"] == "nightly-load-stats"
    ]
    assert len(uploads) == 1
    index, upload = uploads[0]
    assert upload.get("if") == "always()"
    assert upload["with"]["path"].strip() == "load-results/"
    assert index > max(load, oidc)
    assert pb.STATS_ARTIFACT == "nightly-load-stats" and pb.STATS_CSV == "load_stats.csv"


# The condition of a nightly step that runs after the load test, passed or failed. A
# condition with a status function in it replaces the `success()` GitHub adds to every other.
AFTER_ANY_LOAD_RESULT = "${{ !cancelled() && steps.load_test.outcome != 'skipped' }}"


def _hidden_by_a_red_load_test(job: dict) -> list[str]:
    """The names of the steps after the load test that a failed load test would skip, or
    that would run without it. A step whose condition asks for `always()`, `failure()`, or
    the outcome of another step is not one of the test steps, and is left alone."""
    steps = job["steps"]
    load = next(i for i, s in enumerate(steps) if "make test-load" in str(s.get("run", "")))
    if steps[load].get("id") != "load_test" or steps[load].get("continue-on-error"):
        return [steps[load]["name"]]
    return [
        s["name"]
        for s in steps[load + 1 :]
        if s.get("if") != AFTER_ANY_LOAD_RESULT
        and not any(
            words in str(s.get("if"))
            for words in ("always()", "failure()", "steps.manual_shots.outcome")
        )
    ]


def test_a_red_load_test_skips_no_later_test_of_the_nightly():
    job = _nightly_job()
    after = [s["name"] for s in job["steps"] if s.get("if") == AFTER_ANY_LOAD_RESULT]
    assert [name.split(" (")[0] for name in after] == [
        "Manual screenshots check",
        "Config Save and Restart",
    ]
    assert _hidden_by_a_red_load_test(job) == []


@pytest.mark.parametrize(
    "change, named",
    [
        (lambda by: by["Manual"].pop("if"), "Manual"),
        (lambda by: by["Config"].pop("if"), "Config"),
        (lambda by: by["Config"].update({"if": "success()"}), "Config"),
        (lambda by: by["Config"].update({"if": "${{ !cancelled() }}"}), "Config"),
        (lambda by: by["Load"].pop("id"), "Load"),
        (lambda by: by["Load"].update({"continue-on-error": True}), "Load"),
    ],
    ids=["check", "config", "success", "without-the-load", "no-id", "load-never-red"],
)
def test_a_nightly_step_that_a_red_load_test_hides_is_named(change, named):
    job = _nightly_job()
    change({s["name"].split()[0]: s for s in job["steps"] if "name" in s})
    assert [name.split()[0] for name in _hidden_by_a_red_load_test(job)] == [named]


# --- Stable stats row names --------------------------------------------------------

_REQUESTERS = {"_auth_get", "_auth_post", "_auth_put", "_auth_delete", "_auth_patch"}
_CLIENT_METHODS = {"get", "post", "put", "delete", "patch", "request"}


def _is_request(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and _is_requester(call.func)


def _unstable_requests(source: str) -> list[int]:
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and _is_request(node)):
            continue
        keywords = {k.arg: k.value for k in node.keywords}
        if "name" in keywords or None in keywords:
            # Named, or a wrapper forwarding its caller's keywords (and name) on.
            continue
        path_index = 1 if node.func.attr == "request" else 0
        path = node.args[path_index] if len(node.args) > path_index else None
        variable_path = not (isinstance(path, ast.Constant) and isinstance(path.value, str))
        params = keywords.get("params")
        computed_params = params is not None and not (
            isinstance(params, ast.Dict) and all(isinstance(v, ast.Constant) for v in params.values)
        )
        if variable_path or computed_params:
            offenders.append(node.lineno)
    return offenders


def test_every_request_with_a_variable_path_or_computed_params_names_its_stats_row():
    assert _unstable_requests(LOCUSTFILE.read_text()) == []


@pytest.mark.parametrize(
    ("snippet", "flagged"),
    [
        ('self._auth_get(f"/api/x/{i}")', True),
        ('self._auth_get(f"/api/x/{i}", name="/api/x/[id]")', False),
        ('self._auth_get("/api/x", params={"limit": 50})', False),
        ('self._auth_get("/api/x", params={"at": now.isoformat()})', True),
        ('self._auth_get("/api/x", params=query)', True),
        ("self.client.put(path, data=b)", True),
        ('client.request("GET", url, name="dex")', False),
        ('client.request("GET", url)', True),
        ('self.client.post("/api/auth/login", json={})', False),
        ("self.client.get(path, headers=h, **kwargs)", False),
    ],
)
def test_the_name_scan_flags_exactly_the_unstable_calls(snippet, flagged):
    assert bool(_unstable_requests(snippet)) is flagged


# --- The table and the locustfile name the same rows --------------------------------
#
# The budgets come from the rows the nightlies recorded, so the table and the
# locustfile must name the same rows. Load runs in no per-PR CI job: without these
# tests a renamed budgeted request would fail only the next nightly or gate ("recorded
# no requests"), a new or renamed request would run unbudgeted with nobody told, and a
# row the locustfile stopped sending would stay in the table. The scan reads the rows
# the locustfile can send, and the tests fail on a row it sends that is in neither the
# table nor `NOT_IN_THE_DATA` (tests/load/p95_budgets.py), on a row of the table,
# budgeted or not, that it does not send (a row `RETIRED_ROWS` names is not in the
# table), on an entry of `NOT_IN_THE_DATA` that the table holds or the locustfile does
# not send, on a stale entry of `RETIRED_ROWS` or `BUDGETS_GIVEN_UP` (the comments on
# them say which those are), and on a request whose row the scan
# cannot read, unless UNREAD_REQUESTS below names the function or method that holds
# it, with the reason. A request is a call of `self._auth_<method>`, of
# `<x>.client.<method>` or `client.<method>` (get, post, put, delete, patch, request);
# a reference to one of those that is not called (`get = self._auth_get`) is a
# request the scan cannot read. A request's row is `METHOD name`, where:
#
# - the method is the requester's (`_auth_get` is GET, `client.post` is POST), or, for
#   `client.request(method, ...)`, its first argument, which must be a string constant;
# - the name is its `name=` keyword (or `client.request`'s third argument), which must
#   be a string constant, a module-level string constant (`NAME = "..."` at the top
#   of the file), or a name the function holding the call assigns one string constant
#   and nothing else; with no name, it is the path, read the same way, plus, for a
#   `params=` dict whose keys and values are all constants, `?` and the query requests
#   builds from it. A request with no name that forwards `**kwargs` (which may carry
#   one) cannot be read, nor can one with a `*args` argument;
# - a `<x>.request_meta["name"] = <constant>` assignment (how `_login_limited` records
#   a 429 under LOGIN_LIMITED_NAME) produces that name under any method;
# - `OversizedBodySender` names its request with an f-string over
#   `OVERSIZED_BODY_ROUTES`, which the scan cannot read: the tests read that tuple (a
#   literal) and build the two names of each route, but only while the locustfile holds
#   that exact f-string line, so a changed name template fails every such row.
#
# What stays unseen: the rows of the requests UNREAD_REQUESTS allows are read another
# way or not at all (each entry says which); a request sent through anything the scan
# does not recognise as a request (`getattr(self.client, "get")`, a client object not
# named `client`, a call in another module) is not seen at all. The scan does not know
# whether the code that sends a request runs (a task that returns early, a class left
# out of the run): it proves a row can be sent, not that a run sends it, which is why a
# row no green run recorded is named in `NOT_IN_THE_DATA` with its reason.

_METHOD_OF = {
    "_auth_get": "GET",
    "_auth_post": "POST",
    "_auth_put": "PUT",
    "_auth_delete": "DELETE",
    "_auth_patch": "PATCH",
}

_WRAPPER_REASON = (
    "the HerdUser wrapper adds the headers and forwards its caller's path and keywords, "
    "name included, to the client; each caller's own `self._auth_*` call is read"
)
UNREAD_REQUESTS = {
    "HerdUser._auth_get": _WRAPPER_REASON,
    "HerdUser._auth_post": _WRAPPER_REASON,
    "HerdUser._auth_put": _WRAPPER_REASON,
    "HerdUser._auth_delete": _WRAPPER_REASON,
    "HerdUser._auth_patch": _WRAPPER_REASON,
    "OversizedBodySender.send_oversized_body": (
        "its method and f-string name come from OVERSIZED_BODY_ROUTES; _oversized_rows "
        "builds its rows from that tuple while the name line is unchanged"
    ),
    "_expect": (
        "the OIDC sign-in chain's one request helper, given each step's method, URL, and "
        "name by its callers; it runs only in the OIDC phase, writes oidc_stats.csv, and "
        "is not in the data, so its rows are not read"
    ),
}


def _module_strings(tree: ast.Module) -> dict[str, str]:
    strings = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            strings[node.targets[0].id] = node.value.value
    return strings


def _string(node: ast.AST | None, strings: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return strings.get(node.id)
    return None


def _function_scopes(tree: ast.Module, module: dict[str, str]) -> dict[int, dict[str, str]]:
    """For each node inside a function, the strings it can read: the names that
    function assigns exactly one string constant and nothing else, and the module's
    names it does not assign at all. An inner function's scope wins over its outer
    function's."""
    scopes: dict[int, dict[str, str]] = {}
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        values: dict[str, set] = {}
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constant = isinstance(node.value, ast.Constant) and isinstance(
                            node.value.value, str
                        )
                        values.setdefault(target.id, set()).add(
                            node.value.value if constant else None
                        )
        local = {
            name: next(iter(found))
            for name, found in values.items()
            if len(found) == 1 and None not in found
        }
        strings = {name: v for name, v in module.items() if name not in values}
        strings.update(local)
        for node in ast.walk(func):
            scopes[id(node)] = strings
    return scopes


def _holders(tree: ast.Module) -> dict[int, str]:
    """For each node, the dotted name of the classes and functions that hold it
    (`HerdUser._auth_get`), or `<module>` at the top level."""
    holders: dict[int, str] = {}

    def visit(node: ast.AST, holder: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = holder
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                inner = child.name if holder == "<module>" else f"{holder}.{child.name}"
            holders[id(child)] = inner
            visit(child, inner)

    visit(tree, "<module>")
    return holders


def _is_requester(node: ast.Attribute) -> bool:
    if node.attr in _REQUESTERS:
        return True
    target = node.value
    return node.attr in _CLIENT_METHODS and (
        (isinstance(target, ast.Attribute) and target.attr == "client")
        or (isinstance(target, ast.Name) and target.id == "client")
    )


def _read_request(call: ast.Call, strings: dict[str, str]) -> tuple[str, str] | None:
    """The row (method, name) a request call produces, or None when the scan cannot
    read it."""
    attr = call.func.attr
    args = list(call.args)
    keywords = {k.arg: k.value for k in call.keywords}
    if any(isinstance(arg, ast.Starred) for arg in args):
        return None
    if attr == "request":
        method = _string(args.pop(0) if args else keywords.get("method"), {})
        if method is None:
            return None
        method = method.upper()
        if len(args) > 1:
            keywords.setdefault("name", args[1])
    else:
        method = _METHOD_OF.get(attr, attr.upper())
    if "name" in keywords:
        name = _string(keywords["name"], strings)
        return None if name is None else (method, name)
    if None in keywords:
        return None
    path = args[0] if args else keywords.get("url", keywords.get("path"))
    name = _string(path, strings)
    params = keywords.get("params")
    if name is None or params is None:
        return None if name is None else (method, name)
    if not (
        isinstance(params, ast.Dict)
        and all(
            isinstance(k, ast.Constant) and isinstance(v, ast.Constant)
            for k, v in zip(params.keys, params.values, strict=True)
        )
    ):
        return None
    query = urlencode([(k.value, v.value) for k, v in zip(params.keys, params.values, strict=True)])
    return method, f"{name}?{query}"


def _scan(source: str) -> tuple[set[tuple[str | None, str]], list[tuple[str, int, str]]]:
    """(method, name) for every stats row the source can produce (method None is any),
    and (holder, line, what) for every request whose row the scan cannot read."""
    tree = ast.parse(source)
    module = _module_strings(tree)
    scope = _function_scopes(tree, module)
    holders = _holders(tree)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    rows: set[tuple[str | None, str]] = set()
    unread: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        strings = scope.get(id(node), module)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Attribute)
                    and target.value.attr == "request_meta"
                    and _string(target.slice, {}) == "name"
                ):
                    name = _string(node.value, strings)
                    if name is not None:
                        rows.add((None, name))
        if isinstance(node, ast.Attribute) and _is_requester(node) and id(node) not in called:
            unread.append((holders[id(node)], node.lineno, f"`{node.attr}` used without a call"))
        if isinstance(node, ast.Call) and _is_request(node):
            row = _read_request(node, strings)
            if row is None:
                unread.append((holders[id(node)], node.lineno, f"a `{node.func.attr}` call"))
            else:
                rows.add(row)
    return rows, sorted(unread, key=lambda item: item[1])


def _produced_rows(source: str) -> set[tuple[str | None, str]]:
    """(method, name) for every stats row the source can produce; method None is any."""
    return _scan(source)[0]


def _unread_problems(source: str, allowed: dict[str, str]) -> list[str]:
    """A line for each request whose row the scan cannot read that `allowed` does not
    name the holder of, and for each entry of `allowed` that holds no such request or
    gives no reason."""
    unread = _scan(source)[1]
    problems = [
        f"line {line}: {what} in {holder}: the scan cannot read its stats row; give it a "
        "string-constant name=, or name its holder in UNREAD_REQUESTS with the reason"
        for holder, line, what in unread
        if holder not in allowed
    ]
    holders = {holder for holder, _, _ in unread}
    for holder, reason in sorted(allowed.items()):
        if holder not in holders:
            problems.append(f"{holder}: in UNREAD_REQUESTS but holds no unread request")
        if not str(reason).strip():
            problems.append(f"{holder}: in UNREAD_REQUESTS with no reason")
    return problems


def _budgeted_rows_not_produced(source: str, keys) -> list[str]:
    rows = _produced_rows(source)
    missing = []
    for key in keys:
        method, name = key.split(" ", 1)
        if (method, name) not in rows and (None, name) not in rows:
            missing.append(key)
    return missing


_RENAME_OR_RETIRE = (
    "rename the request back; or, when it was removed on purpose, name the row in "
    "RETIRED_ROWS in tests/load/p95_budgets.py with the reason and derive the table again "
    '(docs/LOAD_TESTING.md, "Refreshing the data")'
)


def _not_produced_message(missing: list[str]) -> str:
    return (
        f"budgeted p95 row(s) {missing} of tests/load/p95_budgets.json are produced by no "
        "request in tests/load/locustfile.py, so the next load run would fail them as "
        f"'recorded no requests': {_RENAME_OR_RETIRE}"
    )


def test_every_budgeted_row_is_produced_by_a_request_of_the_locustfile():
    keys = json.loads(TABLE_PATH.read_text())["budgets"]
    missing = _budgeted_rows_not_produced(LOCUSTFILE.read_text(), keys)
    assert missing == [], _not_produced_message(missing)


def test_renaming_a_budgeted_request_in_the_real_locustfile_is_caught():
    source = LOCUSTFILE.read_text()
    old = 'self._auth_get("/api/reservations/")'
    assert source.count(old) == 1
    renamed = source.replace(
        old, 'self._auth_get("/api/reservations/", name="/api/reservations/ [list]")'
    )
    keys = _rows_of(_real_table())
    assert "GET /api/reservations/" in keys
    others = {f"{method} {name}" for method, name in _oversized_rows(source)}
    assert _budgeted_rows_not_produced(renamed, keys - others) == ["GET /api/reservations/"]
    message = _not_produced_message(["GET /api/reservations/"])
    assert "rename the request back; or, when it was removed on purpose, name" in message


@pytest.mark.parametrize(
    ("snippet", "key", "produced"),
    [
        ('self._auth_get("/api/x")', "GET /api/x", True),
        ('self._auth_post("/api/x")', "GET /api/x", False),
        ('self._auth_get("/api/x", name="/api/x [list]")', "GET /api/x", False),
        ('self._auth_get("/api/x", name="/api/x [list]")', "GET /api/x [list]", True),
        ('N = "/api/x [n]"\nself._auth_get(p, name=N)', "GET /api/x [n]", True),
        (
            'def f():\n    N = "/api/x [n]"\n    get(N)\nself._auth_get(p, name=N)',
            "GET /api/x [n]",
            False,
        ),
        ('P = "/api/x"\nself._auth_get(P)', "GET /api/x", True),
        (
            'def f():\n    n = "/api/x [n]"\n    self._auth_get(p, name=n)',
            "GET /api/x [n]",
            True,
        ),
        (
            'def f():\n    n = "/api/x [n]"\ndef g():\n    self._auth_get(p, name=n)',
            "GET /api/x [n]",
            False,
        ),
        (
            'def f(c):\n    n = "/api/x [n]"\n    if c:\n        n = "/api/y"\n'
            "    self._auth_get(p, name=n)",
            "GET /api/x [n]",
            False,
        ),
        (
            'N = "/api/x [n]"\ndef f():\n    N = g()\n    self._auth_get(p, name=N)',
            "GET /api/x [n]",
            False,
        ),
        ('self._auth_get(f"/api/x/{i}")', "GET /api/x/{i}", False),
        ('self._auth_get("/api/x", params={"limit": 50})', "GET /api/x?limit=50", True),
        ('self._auth_get("/api/x", params={"limit": 50})', "GET /api/x", False),
        (
            'self._auth_post("/api/i", params={"format": "json", "dry_run": "true"})',
            "POST /api/i?format=json&dry_run=true",
            True,
        ),
        ('self._auth_get("/api/x", params=q)', "GET /api/x", False),
        ('self.client.post("/api/auth/login", json={})', "POST /api/auth/login", True),
        ('client.request("PUT", "/api/x")', "PUT /api/x", True),
        ('client.request(method, "/api/x", name="/api/x")', "PUT /api/x", False),
        ('client.request("put", "/api/x", "/api/x [n]")', "PUT /api/x [n]", True),
        ('client.request(method, "/api/x", name=n)', "PUT /api/x", False),
        ('L = "/api/l [429]"\nresp.request_meta["name"] = L', "POST /api/l [429]", True),
        ('resp.request_meta["name"] = "/api/l [429]"', "GET /api/l [429]", True),
        ('resp.request_meta["other"] = "/api/l [429]"', "GET /api/l [429]", False),
        ("self.client.get(path, headers=h, **kwargs)", "GET /api/x", False),
    ],
)
def test_the_produced_row_scan_reads_exactly_the_rows_a_request_names(snippet, key, produced):
    assert (_budgeted_rows_not_produced(snippet, [key]) == []) is produced


def test_every_request_of_the_locustfile_has_a_row_the_scan_reads_or_an_allowed_holder():
    assert _unread_problems(LOCUSTFILE.read_text(), UNREAD_REQUESTS) == []
    assert sorted(holder for holder, _, _ in _scan(LOCUSTFILE.read_text())[1]) == sorted(
        UNREAD_REQUESTS
    )


def _in_a_task(body: str) -> str:
    return "class U(HerdUser):\n    def task(self, c, label):\n" + textwrap.indent(body, " " * 8)


@pytest.mark.parametrize(
    "body",
    [
        'self._auth_get(f"/api/x/{c}", name=f"/api/x/[{c}]")',
        'self._auth_get("/api/x", name=label)',
        'self._auth_get("/api/x", name=self.NAME)',
        'get = self._auth_get\nget("/api/x", name="/api/x")',
        'get = self.client.get\nget("/api/x", name="/api/x")',
        'self._auth_get("/api/x", name="/api/x [a]" if c else "/api/x [b]")',
        'self._auth_get("/api/x", name="/api/" + label)',
        'self._auth_get("/api/x", name="/api/" "x" if c else None)',
        'self._auth_get(f"/api/{c}")',
        'self._auth_get("/api/" + label)',
        'self._auth_get("/api/x", **options)',
        'self.client.get(*args, name="/api/x")',
        'self.client.request(verb, "/api/x", name="/api/x")',
        'self.client.request("GET", "/api/x", label)',
        'self._auth_get("/api/x", params={"at": c})',
        'self._auth_get("/api/x", params=query)',
        'n = "/api/x [n]"\nif c:\n    n = label\nself._auth_get("/api/x", name=n)',
    ],
    ids=[
        "f-string-name",
        "helper-parameter-name",
        "attribute-name",
        "aliased-requester",
        "aliased-client-method",
        "conditional-name",
        "concatenated-name",
        "conditional-of-joined-constants",
        "f-string-path",
        "concatenated-path",
        "kwargs-without-a-name",
        "starred-args",
        "variable-method",
        "variable-positional-name",
        "computed-params",
        "params-name",
        "name-assigned-twice",
    ],
)
def test_a_request_whose_row_cannot_be_read_fails_unless_its_holder_is_allowed(body):
    source = _in_a_task(body)
    problems = _unread_problems(source, {})
    assert len(problems) == 1, problems
    assert problems[0].startswith("line ")
    assert " in U.task: the scan cannot read its stats row" in problems[0]
    assert _unread_problems(source, {"U.task": "a reason"}) == []


@pytest.mark.parametrize(
    ("body", "row"),
    [
        ('self._auth_get("/api/x")', ("GET", "/api/x")),
        ('self._auth_get("/api/x", name="/api/x [n]")', ("GET", "/api/x [n]")),
        ('self._auth_post(f"/api/x/{c}", name="/api/x/[id]")', ("POST", "/api/x/[id]")),
        ('self._auth_get(f"/api/{c}", name=NAME)', ("GET", "/api/x [module]")),
        ('n = "/api/x [n]"\nself._auth_delete(p, name=n)', ("DELETE", "/api/x [n]")),
        ('self._auth_get("/api/x", params={"limit": 50})', ("GET", "/api/x?limit=50")),
        ('self._auth_get("/api/x", name="/api/x [o]", **options)', ("GET", "/api/x [o]")),
        ('self.client.post("/api/auth/login", json={})', ("POST", "/api/auth/login")),
        ('self.client.request("patch", "/api/x", "/api/x [p]")', ("PATCH", "/api/x [p]")),
        ('client.request(method="PUT", url="/api/x")', ("PUT", "/api/x")),
        ('self._auth_put(path="/api/x")', ("PUT", "/api/x")),
    ],
    ids=[
        "constant-path",
        "constant-name",
        "variable-path-constant-name",
        "module-constant-name",
        "function-constant-name",
        "constant-params",
        "kwargs-with-a-constant-name",
        "client-method",
        "request-positional-name",
        "request-keywords",
        "path-keyword",
    ],
)
def test_a_request_whose_row_the_scan_reads_is_not_flagged(body, row):
    source = 'NAME = "/api/x [module]"\n' + _in_a_task(body)
    rows, unread = _scan(source)
    assert unread == []
    assert row in rows
    assert _unread_problems(source, {}) == []


def test_an_unread_request_added_to_the_real_locustfile_is_caught_and_a_stale_entry_too():
    source = LOCUSTFILE.read_text()
    old = 'self._auth_get("/api/reservations/")'
    assert source.count(old) == 1
    added = source.replace(old, f'{old}\n        self._auth_get("/api/x", name=self.ROW)')
    problems = _unread_problems(added, UNREAD_REQUESTS)
    assert len(problems) == 1 and " in HerdUser._read_reservation_list:" in problems[0], problems
    assert _unread_problems(source, {**UNREAD_REQUESTS, "HerdUser.on_start": "x"}) == [
        "HerdUser.on_start: in UNREAD_REQUESTS but holds no unread request"
    ]
    fewer = {k: v for k, v in UNREAD_REQUESTS.items() if k != "_expect"}
    assert len(_unread_problems(source, fewer)) == 1
    assert _unread_problems(source, {**UNREAD_REQUESTS, "_expect": " "}) == [
        "_expect: in UNREAD_REQUESTS with no reason"
    ]


_OVERSIZED_NAME_LINE = (
    "name = f\"{path} [413 over the body limit{', chunked' if chunked else ''}]\""
)


def _oversized_rows(source: str) -> set[tuple[str, str]]:
    """The two rows of each route in OVERSIZED_BODY_ROUTES, while the locustfile still
    names them with exactly the f-string these names are built from; else none."""
    if _OVERSIZED_NAME_LINE not in source:
        return set()
    for node in ast.parse(source).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "OVERSIZED_BODY_ROUTES"
        ):
            routes = ast.literal_eval(node.value)
            return {
                (method, f"{path} [413 over the body limit{suffix}]")
                for method, path in routes
                for suffix in ("", ", chunked")
            }
    return set()


def _sent_rows(source: str) -> set[tuple[str | None, str]]:
    return _produced_rows(source) | _oversized_rows(source)


def _sends(rows: set[tuple[str | None, str]], key: str) -> bool:
    method, name = key.split(" ", 1)
    return (method, name) in rows or (None, name) in rows


def _rows_of(table: dict) -> set[str]:
    return set(table["budgets"]) | set(table["waiting_for_runs"]) | set(table["too_few_requests"])


def _sent_but_not_in_the_data(source: str, table: dict, not_in_data) -> list[str]:
    known = _rows_of(table) | set(not_in_data)
    names = {key.split(" ", 1)[1] for key in known}
    missing = []
    for method, name in sorted(_sent_rows(source), key=lambda row: (row[1], row[0] or "")):
        if method is None:
            if name not in names:
                missing.append(f"* {name}")
        elif f"{method} {name}" not in known:
            missing.append(f"{method} {name}")
    return missing


def _in_the_data_but_not_sent(source: str, table: dict) -> list[str]:
    rows = _sent_rows(source)
    keys = sorted(_rows_of(table))
    return [key for key in keys if not _sends(rows, key)]


def test_every_row_the_locustfile_sends_is_in_the_data_or_named_as_not_in_it():
    table = json.loads(TABLE_PATH.read_text())
    missing = _sent_but_not_in_the_data(LOCUSTFILE.read_text(), table, pb.NOT_IN_THE_DATA)
    assert missing == [], (
        f"rows {missing} are sent by tests/load/locustfile.py but no run of the store "
        "recorded them: refresh the store and the table once the nightlies ran them "
        '(docs/LOAD_TESTING.md, "Refreshing the data"), and until then name each in '
        "NOT_IN_THE_DATA in tests/load/p95_budgets.py with the reason; a row RETIRED_ROWS "
        "names is recorded and sent again: remove that entry instead"
    )


def test_every_row_of_the_data_is_one_the_locustfile_sends():
    missing = _in_the_data_but_not_sent(LOCUSTFILE.read_text(), json.loads(TABLE_PATH.read_text()))
    assert missing == [], (
        f"rows {missing} of tests/load/p95_budgets.json are sent by no request of "
        f"tests/load/locustfile.py: {_RENAME_OR_RETIRE}"
    )


def _stale_not_in_the_data(source: str, table: dict, not_in_data) -> list[str]:
    rows = _sent_rows(source)
    data = _rows_of(table)
    stale = []
    for key, reason in sorted(not_in_data.items()):
        if not str(reason).strip():
            stale.append(f"{key}: no reason given")
        if not _sends(rows, key):
            stale.append(f"{key}: the locustfile no longer sends it")
        if key in data:
            stale.append(f"{key}: in the data now, remove it from NOT_IN_THE_DATA")
    return stale


def test_every_row_named_as_not_in_the_data_is_sent_and_still_not_in_it():
    stale = _stale_not_in_the_data(LOCUSTFILE.read_text(), _real_table(), pb.NOT_IN_THE_DATA)
    assert stale == []


def _stale_retired(source: str, recorded, retired, not_in_data) -> list[str]:
    rows = _sent_rows(source)
    stale = []
    for key, reason in sorted(retired.items()):
        if not str(reason).strip():
            stale.append(f"{key}: no reason given")
        if _sends(rows, key):
            stale.append(f"{key}: the locustfile sends it, remove it from RETIRED_ROWS")
        if key not in recorded:
            stale.append(f"{key}: no stored run recorded it")
        if key in not_in_data:
            stale.append(f"{key}: in NOT_IN_THE_DATA too")
    return stale


def _stale_given_up(source: str, table: dict, given_up, retired) -> list[str]:
    rows = _sent_rows(source)
    stale = []
    for key, reason in sorted(given_up.items()):
        if not str(reason).strip():
            stale.append(f"{key}: no reason given")
        if not _sends(rows, key):
            stale.append(f"{key}: the locustfile does not send it")
        if key in retired:
            stale.append(f"{key}: in RETIRED_ROWS too")
            continue
        if key in table["budgets"]:
            stale.append(f"{key}: the table still budgets it, derive the table again")
            continue
        requests = table["too_few_requests"].get(key, {}).get("requests", [])
        if sum(count >= pb.MIN_REQUESTS for count in requests) < pb.MIN_RUNS:
            stale.append(f"{key}: it has no budget to give up")
        elif pb.runs_in_a_row(requests, thin=False) >= pb.THIN_RUNS_LIMIT:
            stale.append(f"{key}: its newest runs are full, remove it from BUDGETS_GIVEN_UP")
        elif not pb.stayed_thin(requests):
            stale.append(f"{key}: its runs did not stay thin, remove it from BUDGETS_GIVEN_UP")
    return stale


def test_every_retired_row_is_recorded_no_longer_sent_and_named_with_a_reason():
    recorded = {key for _, rows, _ in pb.read_store(FIXTURES) for key in rows}
    source = LOCUSTFILE.read_text()
    assert _stale_retired(source, recorded, pb.RETIRED_ROWS, pb.NOT_IN_THE_DATA) == []


def test_every_budget_given_up_is_one_a_sent_row_that_is_still_thin_would_have():
    source, table = LOCUSTFILE.read_text(), _real_table()
    assert _stale_given_up(source, table, pb.BUDGETS_GIVEN_UP, pb.RETIRED_ROWS) == []


_STEADY_SENT = 'self._auth_get("/steady")\n'
_ROW_SENT = f'self._auth_patch(p, name="{ROW.split(" ", 1)[1]}")\n'
_WHY = "removed or thin on purpose (issue #1)"
_THIN = [30] * 5 + [20] * 5


@pytest.mark.parametrize(
    ("sent", "counts", "retired", "given_up", "place", "problems"),
    [
        # Sent, and in neither mapping.
        (True, [30] * 5, "", "", "budgets", []),
        (True, [30] * 5 + [20] * 4, "", "", "budgets", []),
        (True, _THIN, "", "", "budgets", ["stays thin"]),
        (True, [20] * 9, "", "", "too_few_requests", []),
        (True, [30] * 5 + [0] * 5, "", "", "budgets", []),
        (True, [0] * 5, "", "", None, ["not in the data"]),
        # Sent, its budget given up.
        (True, _THIN, "", _WHY, "too_few_requests", []),
        (True, [*_THIN, 30], "", _WHY, "too_few_requests", []),
        (True, [*_THIN, 30, 30, 30, 30], "", _WHY, "too_few_requests", []),
        (True, [*_THIN, 30, 30, 30, 30, 30], "", _WHY, "too_few_requests", ["its newest runs"]),
        # A row that is thin now and then does not stay thin, so its budget stands.
        (True, [30] * 9 + [20], "", _WHY, "too_few_requests", ["its runs did not stay thin"]),
        (True, [30] * 5 + [20] * 4, "", _WHY, "too_few_requests", ["its runs did not stay"]),
        (True, [*_THIN, *[30] * 5, 20], "", _WHY, "too_few_requests", ["its runs did not stay"]),
        (True, [30, 30, 30, 20] * 3, "", _WHY, "too_few_requests", ["its runs did not stay thin"]),
        (True, [30] * 4 + [20] * 5, "", _WHY, "too_few_requests", ["it has no budget"]),
        (True, [0] * 5, "", _WHY, None, ["not in the data", "it has no budget"]),
        (True, _THIN, "", " ", "too_few_requests", ["no reason given"]),
        # Removed, and not named: fails whatever its runs were.
        (False, [30] * 5, "", "", "budgets", ["not sent"]),
        (False, [30] * 5 + [0] * 5, "", "", "budgets", ["not sent"]),
        (False, [30] * 2, "", "", "waiting_for_runs", ["not sent"]),
        (False, [2] * 7, "", "", "too_few_requests", ["not sent"]),
        (False, _THIN, "", "", "budgets", ["not sent", "stays thin"]),
        # Giving a budget up does not retire the row.
        (False, _THIN, "", _WHY, "too_few_requests", ["not sent", "the locustfile does not"]),
        # Removed and retired: gone from the table whatever its runs were.
        (False, [30] * 5, _WHY, "", None, []),
        (False, [30] * 5 + [0] * 5, _WHY, "", None, []),
        (False, [30] * 2, _WHY, "", None, []),
        (False, [2] * 7, _WHY, "", None, []),
        (False, _THIN, _WHY, "", None, []),
        (False, [30] * 5, " ", "", None, ["no reason given"]),
        (False, [0] * 5, _WHY, "", None, ["no stored run"]),
        (False, _THIN, _WHY, _WHY, None, ["the locustfile does not", "in RETIRED_ROWS too"]),
        # Retired, then sent again: the entry goes and the old runs count again.
        (True, [30] * 5 + [0] * 3, _WHY, "", None, ["not in the data", "the locustfile sends"]),
        (True, [30] * 5 + [0] * 3 + [30], "", "", "budgets", []),
    ],
)
def test_the_states_of_a_row(sent, counts, retired, given_up, place, problems):
    """Sent or not, thin or not, retired or not, its budget given up or not: where the
    table puts the row, and which of the checks above fail on it."""
    source = _STEADY_SENT + (_ROW_SENT if sent else "")
    runs = [_rows(count, 300) for count in [*counts, *[0] * (5 - len(counts))]]
    retired = {ROW: retired} if retired else {}
    given_up = {ROW: given_up} if given_up else {}
    pairs = [(_run(n), rows) for n, rows in enumerate(runs)]
    table = pb.derive(pairs, "2026-12-09", retired, given_up)
    assert _place(table, ROW) == place
    found = ["not in the data"] * len(_sent_but_not_in_the_data(source, table, {}))
    found += ["not sent"] * len(_in_the_data_but_not_sent(source, table))
    found += ["stays thin"] * len(pb.rows_that_stay_thin(table))
    recorded = {key for rows in runs for key in rows}
    stale = _stale_retired(source, recorded, retired, {})
    stale += _stale_given_up(source, table, given_up, retired)
    found += [line.removeprefix(f"{ROW}: ") for line in stale]
    assert len(found) == len(problems), found
    for line, start in zip(found, problems, strict=True):
        assert line.startswith(start), found


def test_a_budget_given_up_before_the_table_is_derived_again_says_so():
    table = _derive([_rows(count, 300) for count in _THIN])
    assert _stale_given_up(_ROW_SENT, table, {ROW: _WHY}, {}) == [
        f"{ROW}: the table still budgets it, derive the table again"
    ]


def test_a_stale_retired_entry_is_caught_every_way_on_the_real_locustfile():
    source = LOCUSTFILE.read_text()
    recorded = {key for _, rows, _ in pb.read_store(FIXTURES) for key in rows}
    gone = "DELETE /api/never/sent"
    assert _stale_retired(source, recorded | {gone}, {gone: "removed by #1"}, {}) == []
    assert _stale_retired(source, recorded | {gone}, {gone: ""}, {}) == [f"{gone}: no reason given"]
    assert _stale_retired(source, recorded, {gone: "a typo"}, {}) == [
        f"{gone}: no stored run recorded it"
    ]
    assert _stale_retired(source, recorded | {gone}, {gone: "x"}, {gone: "x"}) == [
        f"{gone}: in NOT_IN_THE_DATA too"
    ]
    for key in ("GET /api/reservations/", "POST /api/v1/webhooks [413 over the body limit]"):
        assert _stale_retired(source, recorded, {key: "x"}, {}) == [
            f"{key}: the locustfile sends it, remove it from RETIRED_ROWS"
        ]


def test_the_oversized_body_rows_are_read_from_the_routes_and_the_name_line():
    source = LOCUSTFILE.read_text()
    assert source.count(_OVERSIZED_NAME_LINE) == 1
    rows = _oversized_rows(source)
    assert len(rows) == 24
    assert ("PUT", "/api/config/settings [413 over the body limit, chunked]") in rows
    changed = source.replace(_OVERSIZED_NAME_LINE, _OVERSIZED_NAME_LINE.replace("413 over", "413,"))
    assert _oversized_rows(changed) == set()


def _real_table() -> dict:
    return json.loads(TABLE_PATH.read_text())


def test_a_new_request_in_the_real_locustfile_fails_until_it_is_in_the_data_or_named():
    source = LOCUSTFILE.read_text()
    old = 'self._auth_get("/api/reservations/")'
    assert source.count(old) == 1
    added = source.replace(old, f'{old}\n        self._auth_get("/api/brand/new")')
    table = _real_table()
    assert _sent_but_not_in_the_data(source, table, pb.NOT_IN_THE_DATA) == []
    assert _sent_but_not_in_the_data(added, table, pb.NOT_IN_THE_DATA) == ["GET /api/brand/new"]
    named = {**pb.NOT_IN_THE_DATA, "GET /api/brand/new": "added before any nightly ran it"}
    assert _sent_but_not_in_the_data(added, table, named) == []
    for section in ("budgets", "waiting_for_runs", "too_few_requests"):
        measured = {**table, section: {**table[section], "GET /api/brand/new": {}}}
        assert _sent_but_not_in_the_data(added, measured, pb.NOT_IN_THE_DATA) == []
        assert _in_the_data_but_not_sent(source, measured) == ["GET /api/brand/new"]


@pytest.mark.parametrize(
    ("new", "sent_not_in_data", "in_data_not_sent"),
    [
        (
            'self._auth_get("/api/reservations/")\n        self._auth_delete("/api/reservations/")',
            ["DELETE /api/reservations/"],
            [],
        ),
        (
            'self._auth_post("/api/reservations/")',
            ["POST /api/reservations/"],
            ["GET /api/reservations/"],
        ),
    ],
    ids=["a-delete-beside-the-get", "the-get-turned-into-a-post"],
)
def test_the_rows_check_compares_the_method_as_well_as_the_name(
    new, sent_not_in_data, in_data_not_sent
):
    source = LOCUSTFILE.read_text()
    old = 'self._auth_get("/api/reservations/")'
    assert source.count(old) == 1
    changed = source.replace(old, new)
    table = _real_table()
    assert _sent_but_not_in_the_data(source, table, pb.NOT_IN_THE_DATA) == []
    assert _in_the_data_but_not_sent(source, table) == []
    assert _sent_but_not_in_the_data(changed, table, pb.NOT_IN_THE_DATA) == sent_not_in_data
    assert _in_the_data_but_not_sent(changed, table) == in_data_not_sent


@pytest.mark.parametrize(
    ("old", "new", "gone"),
    [
        (
            'name="/api/inventory/devices [config load device]"',
            'name="/api/inventory/devices [config device]"',
            "POST /api/inventory/devices [config load device]",
        ),
        (
            'name = "/api/inventory/devices/[id] [config load device]"',
            'name = "/api/inventory/devices/[id] [config device]"',
            "DELETE /api/inventory/devices/[id] [config load device]",
        ),
        (
            '("POST", "/api/v1/webhooks"),\n',
            "",
            "POST /api/v1/webhooks [413 over the body limit, chunked]",
        ),
    ],
    ids=["module-call-name", "function-local-name", "oversized-route"],
)
def test_a_row_of_the_data_the_real_locustfile_stops_sending_is_caught(old, new, gone):
    source = LOCUSTFILE.read_text()
    assert source.count(old) == 1
    table = _real_table()
    assert _in_the_data_but_not_sent(source, table) == []
    assert gone in _in_the_data_but_not_sent(source.replace(old, new), table)


def test_a_stale_not_in_the_data_entry_is_caught_every_way():
    source, table = LOCUSTFILE.read_text(), _real_table()
    key = next(iter(pb.NOT_IN_THE_DATA))
    for section in ("budgets", "waiting_for_runs", "too_few_requests"):
        measured = {**table, section: {**table[section], key: {}}}
        assert _stale_not_in_the_data(source, measured, pb.NOT_IN_THE_DATA) == [
            f"{key}: in the data now, remove it from NOT_IN_THE_DATA"
        ]
    gone = {"DELETE /api/never/sent": "a reason"}
    assert _stale_not_in_the_data(source, table, gone) == [
        "DELETE /api/never/sent: the locustfile no longer sends it"
    ]
    assert _stale_not_in_the_data(source, table, {key: " "}) == [f"{key}: no reason given"]
