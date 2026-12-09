"""The locust load test's per-endpoint p95 budgets (issues #1305 and #1739).

`tests/load/p95_budgets.py` reads locust stats, derives the budget table
`tests/load/p95_budgets.json` from every green main nightly kept in its store, and
judges a run against it; the locustfile's `--p95-budgets` option and `quitting`
listener apply it when `make test-load` runs. These tests pin, without a stack:

- the judging rules, row by row (under, at, and over the budget, a budgeted row with
  no requests or missing, a row with no budget, a known row with too few requests);
- the derivation rule: a budget is max(ceil(1.5 x the worst p95), 250 ms), checked
  at its boundaries and for every worst value from 0 to 3000 ms; the request minimum;
  a row missing from a run counting as 0 requests; any number of runs from five up,
  and fewer refused; a slower green run raising a budget and a faster one leaving it;
  a run that is not a green main nightly (red, cancelled, unfinished, another branch,
  another workflow) refused, never counted;
- that every budget of the checked-in table is that rule applied to the p95 values
  the table itself lists, that the table is exactly what the derivation gives from
  every run of the store (`tests/unit/fixtures/load_p95/`: the artifacts'
  `load_stats.csv` files and `runs.json`), that every stored run is green, and that
  every stored run passes the table;
- the store (what it writes it reads back; a listed run without its CSV, a file the
  manifest does not list, or files without a manifest are refused);
- the refresh through a fake `gh`: the run listing asks for green Nightly runs on
  main and drops any other record, only runs with a live artifact are downloaded,
  stored runs stay when their artifact has expired, `--offline` calls no `gh`, and a
  refused refresh writes neither the table nor the store;
- reading a log (the last locust run only, which must have exited 0) and a stats CSV;
- the listener on real locust objects, in a subprocess so gevent's monkey patching
  stays out of this process: the option parses, the p95 it judges is the one locust
  prints and writes to its CSV, a row over its budget or without requests sets the
  exit code to 1, and nothing else ever sets it;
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
- that the table and the locustfile name the same rows, both ways: a row the
  locustfile sends that no stored run recorded fails unless `NOT_IN_THE_DATA` names
  it with a reason, a row of the table (budgeted or not) the locustfile does not send
  fails, and so does a stale `NOT_IN_THE_DATA` entry (how the scan reads a row, and
  its limits, are in the comment above those tests).

What these tests do NOT prove: that a real load run on a real stack stays inside the
budgets. That is the nightly's and the gate's load step (NOT RUN here, no stack).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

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
        (Row(requests=1, p95_ms=2000), True, "over"),
        (Row(requests=0, p95_ms=0), True, "no_requests"),
        (None, True, "no_requests"),
    ],
    ids=["under", "at", "one-ms-over", "one-slow-request", "zero-requests", "missing"],
)
def test_a_budgeted_row_is_judged_on_its_p95(row, failed, bucket):
    rows = {} if row is None else {KEY: row}
    verdict = pb.evaluate(_table({KEY: 150}), rows)
    assert verdict.failed is failed
    buckets = {
        name: [entry[0] for entry in getattr(verdict, name)]
        for name in ("within", "over", "no_requests", "no_budget", "too_few")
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
        "p95 budgets: 2 budgeted, 0 within, 1 over, 1 without requests; 0 rows with no budget"
    )


def test_a_row_with_no_budget_passes_and_is_reported_on_its_own_line():
    new = "POST /api/reservations/ [create several]"
    verdict = pb.evaluate(_table({KEY: 150}), {KEY: Row(80, 40), new: Row(12, 5000)})
    assert not verdict.failed
    assert verdict.note_lines() == [
        "p95 no budget: POST /api/reservations/ [create several]: p95 5000 ms over 12 "
        "requests; not in tests/load/p95_budgets.json, so not judged"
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
        _table({KEY: 150, "GET /a": 150, "GET /b": 150}, too_few=("GET /c",)),
        {KEY: Row(83, 2100), "GET /a": Row(30, 20), "GET /new": Row(3, 7), "GET /c": Row(2, 9)},
    )
    lines = verdict.table().splitlines()
    assert lines[0] == verdict.summary()
    assert lines[2].split() == ["verdict", "requests", "p95", "ms", "budget", "row"]
    assert [line.split()[:4] for line in lines[3:]] == [
        ["OVER", "83", "2100", "150"],
        ["NO", "REQUESTS", "0", "0"],
        ["within", "30", "20", "150"],
        ["no", "budget", "3", "7"],
        ["too", "few", "2", "9"],
    ]


# --- Deriving the table ------------------------------------------------------------


def _ceil_margin(worst: int) -> int:
    """1.5 x worst rounded up to a whole ms, in integers (not the module's float)."""
    return -(-3 * worst // 2)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([6, 9, 4, 5, 4], pb.FLOOR_MS),
        ([166, 166, 166, 166, 166], pb.FLOOR_MS),
        ([1, 1, 1, 1, 167], 251),
        ([201, 1, 1, 1, 1], 302),
        ([550, 520, 660, 560, 450, 550, 570, 470, 790, 640, 540, 560, 680, 550, 560], 1185),
    ],
    ids=["tiny", "just-under-the-floor", "worst-alone-over-the-floor", "rounded-up", "login"],
)
def test_a_budget_is_the_margin_times_the_worst_value_rounded_up_never_below_the_floor(
    values, expected
):
    assert (pb.MARGIN, pb.FLOOR_MS) == (1.5, 250)
    assert pb.budget_ms(values) == expected


def test_every_budget_is_at_least_the_margin_times_the_worst_and_less_than_a_ms_over():
    for worst in range(0, 3001):
        budget = pb.budget_ms([0, worst // 2, worst])
        assert budget >= 1.5 * worst
        assert budget == max(_ceil_margin(worst), pb.FLOOR_MS), worst


def _run(n: int, **changes) -> pb.Run:
    fields = {
        "id": str(1000 + n),
        "created_at": f"2026-12-01T{n:02d}:00:00Z",
        "head_sha": f"{n:040x}",
        "branch": "main",
        "workflow": "Nightly",
        "conclusion": "success",
    }
    return pb.Run(**{**fields, **changes})


def _derive(per_run: list[dict[str, Row]], changes: dict[int, dict] | None = None) -> dict:
    changes = changes or {}
    pairs = [(_run(n, **changes.get(n, {})), rows) for n, rows in enumerate(per_run)]
    return pb.derive(pairs, "2026-12-09")


def test_derive_budgets_rows_with_enough_requests_in_every_run_and_lists_the_rest():
    many, few, partial = "GET /many", "GET /few", "GET /partial"
    per_run = []
    for n in range(6):
        rows = {
            many: Row(pb.MIN_REQUESTS + n, [300, 100, 200, 500, 400, 450][n]),
            few: Row(pb.MIN_REQUESTS - 1 if n == 3 else 50, 10),
        }
        if n:
            rows[partial] = Row(100, 10)
        per_run.append(rows)
    table = _derive(per_run)
    assert table["budgets"] == {
        many: {
            "requests": [21, 22, 23, 24, 25, 26],
            "p95_ms": [300, 100, 200, 500, 400, 450],
            "worst_ms": 500,
            "worst_run": "1003",
            "budget_ms": 750,
        }
    }
    assert table["too_few_requests"] == {
        few: {"requests": [50, 50, 50, 20, 50, 50]},
        partial: {"requests": [0, 100, 100, 100, 100, 100]},
    }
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


def test_derive_orders_the_runs_by_their_start_time():
    pairs = [(_run(n), {KEY: Row(30, 10 * (n + 1))}) for n in range(5)]
    table = pb.derive(list(reversed(pairs)), "2026-12-09")
    assert [run["id"] for run in table["runs"]] == ["1000", "1001", "1002", "1003", "1004"]
    assert table["budgets"][KEY]["p95_ms"] == [10, 20, 30, 40, 50]


def test_every_budget_of_the_checked_in_table_is_the_rule_applied_to_its_own_data():
    table = json.loads(TABLE_PATH.read_text())
    ids = [run["id"] for run in table["runs"]]
    assert len(ids) >= pb.MIN_RUNS and len(set(ids)) == len(ids)
    assert (table["margin"], table["floor_ms"], table["min_requests"]) == (1.5, 250, 21)
    assert table["budgets"]
    for key, entry in table["budgets"].items():
        assert len(entry["p95_ms"]) == len(entry["requests"]) == len(ids), key
        assert min(entry["requests"]) >= table["min_requests"], key
        worst = max(entry["p95_ms"])
        assert entry["worst_ms"] == worst, key
        assert entry["worst_run"] == ids[entry["p95_ms"].index(worst)], key
        assert entry["budget_ms"] >= 1.5 * worst, key
        assert entry["budget_ms"] == max(_ceil_margin(worst), table["floor_ms"]), key
    for key, entry in table["too_few_requests"].items():
        assert len(entry["requests"]) == len(ids), key
        assert min(entry["requests"]) < table["min_requests"], key
    assert not set(table["budgets"]) & set(table["too_few_requests"])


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


def test_the_checked_in_table_loads_and_every_stored_run_passes_it():
    table = pb.load_table(TABLE_PATH)
    assert "POST /api/auth/login" in table["budgets"]
    for run, rows, _ in pb.read_store(FIXTURES):
        verdict = pb.evaluate(table, rows)
        assert not verdict.failed, (run.id, verdict.failure_lines())


@pytest.mark.parametrize(
    "text",
    ['{"budgets": {}}', '{"budgets": {"GET /x": {"budget_ms": "150"}}}', "[]", "not json"],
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
        out.append((_run(n), rows, _csv(rows)))
    return out


def test_the_store_reads_back_what_it_wrote(tmp_path):
    runs = _stored(5)
    pb.write_store(tmp_path, list(reversed(runs)))
    assert pb.read_store(tmp_path) == runs
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["runs.json", *(f"{1000 + n}.csv" for n in range(5))]
    )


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
        "POST /api/auth/login": Row(109, 640),
        "GET /api/cabling/topologies [search, owner, sort]": Row(22, 21),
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
        "GET /api/cabling/topologies [search, owner, sort]": Row(22, 21)
    }
    with pytest.raises(ValueError, match="not a locust stats CSV"):
        pb.parse_stats_csv("a,b\n1,2\n")


def _record(n: int, **changes) -> dict:
    run = _run(n)
    record = {
        "databaseId": int(run.id),
        "createdAt": run.created_at,
        "headSha": run.head_sha,
        "headBranch": run.branch,
        "workflowName": run.workflow,
        "conclusion": run.conclusion,
    }
    return {**record, **changes}


class FakeGh:
    """`gh` for the refresh: the run listing, the live artifacts, and each download."""

    def __init__(self, listed: list[dict], live: dict[str, str | None]):
        self.listed, self.live, self.calls = listed, live, []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:2] == ["run", "list"]:
            return json.dumps(self.listed)
        if args[0] == "api":
            return "".join(f"{run_id}\n" for run_id in sorted(self.live))
        if args[:2] == ["run", "download"]:
            text = self.live[args[2]]
            if text is not None:
                Path(args[args.index("--dir") + 1], pb.STATS_CSV).write_text(text)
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
        _record(4),
    ]
    gh = FakeGh(listed, {})
    green, refused = pb.list_green_runs(gh)
    assert gh.calls == [
        [
            "run",
            "list",
            "--workflow",
            "nightly.yml",
            "--branch",
            "main",
            "--status",
            "success",
            "--limit",
            "200",
            "--json",
            "databaseId,createdAt,headSha,headBranch,workflowName,conclusion",
        ]
    ]
    assert [run.id for run in green] == ["1000", "1004"]
    assert green[0] == _run(0)
    assert [line.split(" is ")[0] for line in refused] == ["run 1001", "run 1002", "run 1003"]
    assert all(line.endswith(": not counted") for line in refused)


def test_live_artifact_runs_lists_the_unexpired_stats_artifacts_in_one_call():
    gh = FakeGh([], {"7": None, "9": None})
    assert pb.live_artifact_runs(gh) == {"7", "9"}
    assert gh.calls == [
        [
            "api",
            "--paginate",
            "repos/{owner}/{repo}/actions/artifacts?name=nightly-load-stats&per_page=100",
            "--jq",
            ".artifacts[] | select(.expired | not) | .workflow_run.id",
        ]
    ]


def test_fetch_stats_refuses_an_artifact_without_the_stats_csv():
    with pytest.raises(RuntimeError, match="run 7: the nightly-load-stats artifact has no"):
        pb.fetch_stats("7", FakeGh([], {"7": None}))
    assert pb.fetch_stats("8", FakeGh([], {"8": "x"})) == "x"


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
    assert "5 green runs (5 new)" in printed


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


@pytest.fixture(scope="module")
def listener_results(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("listener")
    table = json.loads(TABLE_PATH.read_text())
    at_budget = _requests_at(table, lambda key, entry: entry["budget_ms"])
    over = _requests_at(
        table, lambda key, entry: 2000 if key == "GET /api/inventory/devices" else 5
    )
    budgets = ["--p95-budgets", str(TABLE_PATH)]
    spec = {
        "load_dir": str(LOAD_DIR),
        "locustfile": str(LOCUSTFILE),
        "cases": [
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
                "requests": [r for r in at_budget if r[1] != "/api/reservations/"],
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
        and text.startswith("p95 budget row recorded no requests: GET /api/reservations/")
        for level, text in dropped["messages"]
    )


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


# --- Stable stats row names --------------------------------------------------------

_REQUESTERS = {"_auth_get", "_auth_post", "_auth_put", "_auth_delete", "_auth_patch"}
_CLIENT_METHODS = {"get", "post", "put", "delete", "patch", "request"}


def _is_request(call: ast.Call) -> bool:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr in _REQUESTERS:
        return True
    target = func.value
    return func.attr in _CLIENT_METHODS and (
        (isinstance(target, ast.Attribute) and target.attr == "client")
        or (isinstance(target, ast.Name) and target.id == "client")
    )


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
# budgeted or not, that it does not send, and on an entry of `NOT_IN_THE_DATA` that the
# table holds or the locustfile does not send. A request's row is `METHOD name`, where:
#
# - the method is the requester's (`_auth_get` is GET, `client.post` is POST), or, for
#   `client.request(method, ...)`, its first argument when that is a constant, and any
#   method when it is not;
# - the name is its `name=` keyword when that is a string constant, a module-level
#   string constant (`NAME = "..."` at the top of the file), or a name the function
#   holding the call assigns one string constant and nothing else; else, with no
#   `name=`, its path (read the same way) plus, for a `params=` dict whose keys and
#   values are all constants, `?` and the query requests builds from it;
# - a `<x>.request_meta["name"] = <constant>` assignment (how `_login_limited` records
#   a 429 under LOGIN_LIMITED_NAME) produces that name under any method;
# - `OversizedBodySender` names its request with an f-string over
#   `OVERSIZED_BODY_ROUTES`, which the scan cannot read: the tests read that tuple (a
#   literal) and build the two names of each route, but only while the locustfile holds
#   that exact f-string line, so a changed name template fails every such row.
#
# Limits: a request whose name or path is computed any other way (another f-string, a
# parameter, a call) produces no row the scan can read, so a row sent only that way
# fails the reverse test even though the run records it; give such a request a
# constant `name=`. Requests sent through `_expect` (the OIDC sign-in chain, which runs
# only in its own phase, writes `oidc_stats.csv`, and is not in the data) are not read.
# The scan does not know whether the code that sends a request runs (a task that
# returns early, a class left out of the run): it proves a row can be sent, not that a
# run sends it, which is why a row no green run recorded is named in `NOT_IN_THE_DATA`
# with its reason.

_METHOD_OF = {
    "_auth_get": "GET",
    "_auth_post": "POST",
    "_auth_put": "PUT",
    "_auth_delete": "DELETE",
    "_auth_patch": "PATCH",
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


def _produced_rows(source: str) -> set[tuple[str | None, str]]:
    """(method, name) for every stats row the source can produce; method None is any."""
    from urllib.parse import urlencode

    tree = ast.parse(source)
    module = _module_strings(tree)
    scope = _function_scopes(tree, module)
    rows: set[tuple[str | None, str]] = set()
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
            continue
        if not (isinstance(node, ast.Call) and _is_request(node)):
            continue
        attr = node.func.attr
        args = list(node.args)
        if attr == "request":
            method = _string(args.pop(0), {}) if args else None
            method = method.upper() if method else None
        else:
            method = _METHOD_OF.get(attr, attr.upper())
        keywords = {k.arg: k.value for k in node.keywords}
        if "name" in keywords:
            name = _string(keywords["name"], strings)
        else:
            name = _string(args[0] if args else keywords.get("url"), strings)
            params = keywords.get("params")
            if name is not None and params is not None:
                if isinstance(params, ast.Dict) and all(
                    isinstance(k, ast.Constant) and isinstance(v, ast.Constant)
                    for k, v in zip(params.keys, params.values, strict=True)
                ):
                    query = urlencode(
                        [
                            (k.value, v.value)
                            for k, v in zip(params.keys, params.values, strict=True)
                        ]
                    )
                    name = f"{name}?{query}"
                else:
                    name = None
        if name is not None:
            rows.add((method, name))
    return rows


def _budgeted_rows_not_produced(source: str, keys) -> list[str]:
    rows = _produced_rows(source)
    missing = []
    for key in keys:
        method, name = key.split(" ", 1)
        if (method, name) not in rows and (None, name) not in rows:
            missing.append(key)
    return missing


def _not_produced_message(missing: list[str]) -> str:
    return (
        f"budgeted p95 row(s) {missing} of tests/load/p95_budgets.json are produced by no "
        "request in tests/load/locustfile.py, so the next load run would fail them as "
        "'recorded no requests': rename the request back, or derive the table again "
        '(docs/LOAD_TESTING.md, "Deriving the table again")'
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
    keys = json.loads(TABLE_PATH.read_text())["budgets"]
    assert _budgeted_rows_not_produced(renamed, keys) == ["GET /api/reservations/"]
    assert "rename the request back, or derive the table again" in _not_produced_message(
        ["GET /api/reservations/"]
    )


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
        ('client.request(method, "/api/x", name="/api/x")', "PUT /api/x", True),
        ('client.request(method, "/api/x", name=n)', "PUT /api/x", False),
        ('L = "/api/l [429]"\nresp.request_meta["name"] = L', "POST /api/l [429]", True),
        ('resp.request_meta["name"] = "/api/l [429]"', "GET /api/l [429]", True),
        ('resp.request_meta["other"] = "/api/l [429]"', "GET /api/l [429]", False),
        ("self.client.get(path, headers=h, **kwargs)", "GET /api/x", False),
    ],
)
def test_the_produced_row_scan_reads_exactly_the_rows_a_request_names(snippet, key, produced):
    assert (_budgeted_rows_not_produced(snippet, [key]) == []) is produced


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


def _sent_but_not_in_the_data(source: str, table: dict, not_in_data) -> list[str]:
    known = set(table["budgets"]) | set(table["too_few_requests"]) | set(not_in_data)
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
    keys = sorted(set(table["budgets"]) | set(table["too_few_requests"]))
    return [key for key in keys if not _sends(rows, key)]


def test_every_row_the_locustfile_sends_is_in_the_data_or_named_as_not_in_it():
    table = json.loads(TABLE_PATH.read_text())
    missing = _sent_but_not_in_the_data(LOCUSTFILE.read_text(), table, pb.NOT_IN_THE_DATA)
    assert missing == [], (
        f"rows {missing} are sent by tests/load/locustfile.py but no run of the store "
        "recorded them: refresh the store and the table once the nightlies ran them "
        '(docs/LOAD_TESTING.md, "Refreshing the data"), and until then name each in '
        "NOT_IN_THE_DATA in tests/load/p95_budgets.py with the reason"
    )


def test_every_row_of_the_data_is_one_the_locustfile_sends():
    missing = _in_the_data_but_not_sent(LOCUSTFILE.read_text(), json.loads(TABLE_PATH.read_text()))
    assert missing == [], (
        f"rows {missing} of tests/load/p95_budgets.json are sent by no request of "
        "tests/load/locustfile.py: rename the request back, or remove the runs that "
        "recorded the old name from the store and derive the table again"
    )


def _stale_not_in_the_data(source: str, table: dict, not_in_data) -> list[str]:
    rows = _sent_rows(source)
    data = set(table["budgets"]) | set(table["too_few_requests"])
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
    measured = {
        **table,
        "too_few_requests": {**table["too_few_requests"], "GET /api/brand/new": {}},
    }
    assert _sent_but_not_in_the_data(added, measured, pb.NOT_IN_THE_DATA) == []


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
    measured = {**table, "too_few_requests": {**table["too_few_requests"], key: {}}}
    assert _stale_not_in_the_data(source, measured, pb.NOT_IN_THE_DATA) == [
        f"{key}: in the data now, remove it from NOT_IN_THE_DATA"
    ]
    gone = {"DELETE /api/never/sent": "a reason"}
    assert _stale_not_in_the_data(source, table, gone) == [
        "DELETE /api/never/sent: the locustfile no longer sends it"
    ]
    assert _stale_not_in_the_data(source, table, {key: " "}) == [f"{key}: no reason given"]
