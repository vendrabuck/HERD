"""The locust load test's per-endpoint p95 budgets (issue #1305).

`tests/load/p95_budgets.py` reads locust stats, derives the budget table
`tests/load/p95_budgets.json`, and judges a run against it; the locustfile's
`--p95-budgets` option and `quitting` listener apply it when `make test-load` runs.
These tests pin, without a stack:

- the judging rules, row by row (under, at, and over the budget, a budgeted row with
  no requests or missing, a row with no budget, a known row with too few requests);
- the derivation rules (the margin, the floor, the request minimum, rows missing
  from a run) and that the checked-in table is exactly what the derivation gives
  from the five runs it names, whose stats are kept under
  `tests/unit/fixtures/load_p95/` (the `log_excerpt` of each run's nightly log);
- reading a log (the last locust run only, which must have exited 0) and a stats
  CSV, and fetching a run through a fake `gh` (refused unless a successful Nightly
  run; the artifact's CSV first, the log second);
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
- that every budgeted row of the table is a row some request of the locustfile
  produces, so a renamed budgeted request fails here and not only at the next nightly
  (how the scan reads a row, and its limits, are in the comment above those tests).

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
        "too_few_requests": {key: {"requests": [1] * pb.RUNS} for key in too_few},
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


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([6, 6, 7, 6, 4], pb.FLOOR_MS),
        ([166, 166, 166, 166, 166], pb.FLOOR_MS),
        ([167, 167, 167, 167, 167], 251),
        ([201, 1, 1, 500, 900], 302),
        ([640, 630, 620, 530, 520], 930),
    ],
    ids=["tiny", "just-under-the-floor", "just-over-the-floor", "rounded-up", "login"],
)
def test_a_budget_is_the_margin_times_the_median_but_never_below_the_floor(values, expected):
    assert (pb.MARGIN, pb.FLOOR_MS) == (1.5, 250)
    assert pb.budget_ms(values) == expected


def _runs(per_run: list[dict[str, Row]]) -> dict[str, dict[str, Row]]:
    return {str(100 + n): rows for n, rows in enumerate(per_run)}


def test_derive_budgets_rows_with_enough_requests_in_every_run_and_lists_the_rest():
    many, few, partial = "GET /many", "GET /few", "GET /partial"
    per_run = []
    for n in range(pb.RUNS):
        rows = {
            many: Row(pb.MIN_REQUESTS + n, [300, 100, 200, 500, 400][n]),
            few: Row(pb.MIN_REQUESTS - 1 if n == 3 else 50, 10),
        }
        if n:
            rows[partial] = Row(100, 10)
        per_run.append(rows)
    runs = _runs(per_run)
    table = pb.derive(runs, {i: "run log" for i in runs}, "2026-12-05")
    assert table["budgets"] == {
        many: {
            "requests": [21, 22, 23, 24, 25],
            "p95_ms": [300, 100, 200, 500, 400],
            "median_ms": 300,
            "budget_ms": 450,
        }
    }
    assert table["too_few_requests"] == {few: {"requests": [50, 50, 50, 20, 50]}}
    assert [run["id"] for run in table["runs"]] == list(runs)
    assert (table["margin"], table["floor_ms"], table["min_requests"]) == (1.5, 250, 21)
    assert json.loads(pb.dump_table(table)) == table


@pytest.mark.parametrize("count", [4, 6])
def test_derive_refuses_any_other_number_of_runs(count):
    runs = _runs([{KEY: Row(30, 10)}] * count)
    with pytest.raises(ValueError, match=f"exactly 5 runs, not {count}"):
        pb.derive(runs, {i: "x" for i in runs}, "2026-12-05")


def _fixture_runs(table: dict) -> dict[str, dict[str, Row]]:
    runs = {}
    for run in table["runs"]:
        paths = [FIXTURES / f"{run['id']}.{ext}" for ext in ("csv", "txt")]
        found = [path for path in paths if path.is_file()]
        assert len(found) == 1, f"keep the stats of run {run['id']} under {FIXTURES}"
        runs[run["id"]] = pb.parse_stats(found[0].read_text())
    return runs


def test_the_checked_in_table_is_what_the_derivation_gives_from_its_five_runs():
    table = json.loads(TABLE_PATH.read_text())
    runs = _fixture_runs(table)
    sources = {run["id"]: run["source"] for run in table["runs"]}
    again = pb.derive(runs, sources, table["derived_on"])
    assert again == table
    assert TABLE_PATH.read_text() == pb.dump_table(again)
    assert sorted(path.stem for path in FIXTURES.iterdir()) == sorted(runs)


def test_the_checked_in_table_loads_and_its_own_runs_pass_it():
    table = pb.load_table(TABLE_PATH)
    assert len(table["budgets"]) >= 5
    assert "POST /api/auth/login" in table["budgets"]
    for rows in _fixture_runs(table).values():
        verdict = pb.evaluate(table, rows)
        assert not verdict.failed, verdict.failure_lines()


@pytest.mark.parametrize(
    "text",
    ['{"budgets": {}}', '{"budgets": {"GET /x": {"budget_ms": "150"}}}', "[]", "not json"],
)
def test_load_table_refuses_a_table_without_whole_ms_budgets(tmp_path, text):
    path = tmp_path / "t.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        pb.load_table(path)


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


def test_log_excerpt_keeps_exactly_what_parse_log_reads():
    text = "\n".join(_PREFIX + line for line in ["a", *_locust_tail(0, _LOAD_ROWS), "after"])
    excerpt = pb.log_excerpt(text)
    assert pb.parse_log(excerpt) == pb.parse_log(text)
    assert excerpt.splitlines()[0].endswith("Shutting down (exit code 0)")
    assert excerpt.splitlines()[-1].split()[-13] == "Aggregated"
    assert "after" not in excerpt and "req/s" not in excerpt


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
    assert pb.parse_stats(text) == {
        "GET /api/cabling/topologies [search, owner, sort]": Row(22, 21)
    }
    with pytest.raises(ValueError, match="not a locust stats CSV"):
        pb.parse_stats_csv("a,b\n1,2\n")


class FakeGh:
    def __init__(self, info: dict, csv_text: str | None, log: str):
        self.info, self.csv_text, self.log, self.calls = info, csv_text, log, []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args[:3])
        if args[:2] == ["run", "download"]:
            if self.csv_text is None:
                raise RuntimeError("no artifact")
            Path(args[args.index("--dir") + 1], pb.STATS_CSV).write_text(self.csv_text)
            return ""
        if "--json" in args:
            return json.dumps(self.info)
        return self.log


GREEN = {"conclusion": "success", "workflowName": "Nightly"}
LOG = "\n".join(_locust_tail(0, _LOAD_ROWS))


@pytest.mark.parametrize(
    "info",
    [
        {"conclusion": "failure", "workflowName": "Nightly"},
        {"conclusion": "success", "workflowName": "CI"},
    ],
    ids=["red-nightly", "green-ci"],
)
def test_fetch_run_refuses_anything_but_a_successful_nightly(info):
    gh = FakeGh(info, None, LOG)
    with pytest.raises(RuntimeError, match="not a successful 'Nightly' run"):
        pb.fetch_run("1", gh)
    assert gh.calls == [["run", "view", "1"]]


def test_fetch_run_reads_the_artifact_csv_first_and_the_log_otherwise():
    csv_text = "Type,Name,Request Count,95%\nPOST,/api/auth/login,100,600\n,Aggregated,100,600\n"
    rows, source, name, kept = pb.fetch_run("7", FakeGh(GREEN, csv_text, LOG))
    assert (rows, source, name, kept) == (
        {"POST /api/auth/login": Row(100, 600)},
        "nightly-load-stats/load_stats.csv",
        "7.csv",
        csv_text,
    )
    rows, source, name, kept = pb.fetch_run("7", FakeGh(GREEN, None, LOG))
    assert (rows, source, name) == (pb.parse_log(LOG), "run log", "7.txt")
    assert kept == pb.log_excerpt(LOG)


def test_main_writes_the_table_and_keeps_what_it_read(tmp_path):
    out, keep = tmp_path / "table.json", tmp_path / "kept"
    saved = tmp_path / "saved.txt"
    saved.write_text(LOG)
    ids = ["1", "2", "3", "4", "5"]
    code = pb.main(
        [
            *ids,
            "--source",
            f"5={saved}",
            "--out",
            str(out),
            "--save-dir",
            str(keep),
            "--date",
            "2026-12-05",
        ],
        gh=FakeGh(GREEN, None, LOG),
    )
    assert code == 0
    table = json.loads(out.read_text())
    assert table["derived_on"] == "2026-12-05"
    assert table["runs"][4] == {"id": "5", "source": "saved file saved.txt"}
    assert sorted(path.name for path in keep.iterdir()) == ["1.txt", "2.txt", "3.txt", "4.txt"]
    assert table["budgets"]["POST /api/auth/login"]["budget_ms"] == 960


def test_main_dates_the_table_with_the_utc_day_when_no_date_is_given(tmp_path):
    from datetime import datetime, timedelta, timezone

    def clock(tz):
        # 23:30 on Dec 4 in UTC-8 is Dec 5 in UTC: the table must say Dec 5.
        local = datetime(2026, 12, 4, 23, 30, tzinfo=timezone(timedelta(hours=-8)))
        return local.astimezone(tz)

    out = tmp_path / "t.json"
    code = pb.main(
        ["1", "2", "3", "4", "5", "--out", str(out)], gh=FakeGh(GREEN, None, LOG), clock=clock
    )
    assert code == 0
    assert json.loads(out.read_text())["derived_on"] == "2026-12-05"


@pytest.mark.parametrize(
    "argv",
    [["1", "2", "3", "4"], ["1", "2", "3", "4", "4"], ["1", "2", "3", "4", "5", "--source", "9=x"]],
    ids=["four-runs", "repeated-run", "source-for-another-run"],
)
def test_main_refuses_a_bad_command_line(argv, tmp_path):
    with pytest.raises(SystemExit) as exit_info:
        pb.main([*argv, "--out", str(tmp_path / "t.json")], gh=FakeGh(GREEN, None, LOG))
    assert exit_info.value.code == 2
    assert not (tmp_path / "t.json").exists()


def test_main_reports_a_refused_run_and_writes_nothing(tmp_path, capsys):
    out = tmp_path / "t.json"
    code = pb.main(["1", "2", "3", "4", "5", "--out", str(out)], gh=FakeGh({}, None, LOG))
    assert code == 1
    assert "not a successful 'Nightly' run" in capsys.readouterr().err
    assert not out.exists()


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
    assert green["messages"][1][1].startswith("p95 budgets: 7 budgeted, 7 within, 0 over")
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


# --- Every budgeted row is one the locustfile produces ------------------------------
#
# Load runs in no per-PR CI job, so a budgeted request renamed in the locustfile would
# pass every unit test and fail only the next nightly or gate ("recorded no
# requests"). This scan reads the stats rows the locustfile can produce and fails when
# a budgeted row is not among them. A request's row is `METHOD name`, where:
#
# - the method is the requester's (`_auth_get` is GET, `client.post` is POST), or, for
#   `client.request(method, ...)`, its first argument when that is a constant, and any
#   method when it is not;
# - the name is its `name=` keyword when that is a string constant or a module-level
#   string constant (`NAME = "..."` at the top of the file); else, with no `name=`, its
#   path (a constant or a module-level constant) plus, for a `params=` dict whose keys
#   and values are all constants, `?` and the query requests builds from it;
# - a `<x>.request_meta["name"] = <constant>` assignment (how `_login_limited` records
#   a 429 under LOGIN_LIMITED_NAME) produces that name under any method.
#
# Limits: a request whose name or path is computed (an f-string, a parameter, a local
# variable, a call) produces no row the scan can read, so a budgeted row produced only
# that way fails the scan even though the run would record it; give such a request a
# constant `name=`. The scan does not know whether the code that sends a request runs
# (a task that returns early, a class left out of the run): it proves the row can be
# produced, not that the run produces it. Only the budgeted rows are checked; a renamed
# `too_few_requests` row passes as a row with no budget.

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


def _produced_rows(source: str) -> set[tuple[str | None, str]]:
    """(method, name) for every stats row the source can produce; method None is any."""
    from urllib.parse import urlencode

    tree = ast.parse(source)
    strings = _module_strings(tree)
    rows: set[tuple[str | None, str]] = set()
    for node in ast.walk(tree):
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
