"""Per-endpoint p95 latency budgets for `make test-load` (issue #1305).

The budget table is `p95_budgets.json`, next to this file. It is derived, never typed
by hand: run this file with five green nightly run ids and it reads each run's locust
stats, then writes the table with the run ids and the date.

    uv run python tests/load/p95_budgets.py 47543791190 47494446751 ...

For each run it reads, through the read-only `gh` CLI, the `load_stats.csv` of the
run's `nightly-load-stats` artifact, or, for a run older than that artifact, the
final `Response time percentiles (approximated)` table the run's log prints after the
last `Shutting down (exit code 0)` line (the nightly's `make test-load` step is its
last locust run). A run that is not a successful `Nightly` run is refused, and so is
a log whose last locust run did not exit 0. `--source RUN_ID=PATH` reads a saved log
or stats CSV instead of fetching that run, and `--save-dir DIR` keeps what was read of
each fetched run (`<id>.csv`, or `<id>.txt`, the log excerpt `log_excerpt` returns).
The unit tests derive the table again from the five runs' files kept under
`tests/unit/fixtures/load_p95/` and compare it with the checked-in one, so a new
derivation saves its runs there with `--save-dir` and removes the old files.

The rule, for each stats row (`METHOD name`) present in all five runs:

- a row with at least MIN_REQUESTS requests in every run is budgeted:
  budget = max(ceil(MARGIN x the median of its five p95 values), FLOOR_MS);
- a row with fewer requests in any run is listed under `too_few_requests` and not
  budgeted. Locust's p95 of n <= 20 requests is the slowest request, so the p95 of a
  smaller row is one request's time, not a percentile; from 21 to 40 requests it is
  the second slowest, so the minimum is a floor on what the number means, not a
  promise that it is a stable percentile;
- a row missing from any of the five runs is not in the table at all.

MARGIN is the owner's decision (2026-11-28). MIN_REQUESTS comes from the five runs the
first table was derived from, and FLOOR_MS from 40 green nightlies judged against it
(150 ms left two rows within 7 percent of failing; at 250 ms the slowest single
request of every row at the floor stays at or under it); docs/LOAD_TESTING.md, "p95
latency budgets", gives the numbers.

How a run is judged (`evaluate`), from the stats locust keeps for the whole run:

- a budgeted row whose p95 is above its budget fails the run, named with its p95 and
  its budget; a p95 equal to the budget passes;
- a budgeted row that recorded no requests fails the run, so a renamed or dropped
  task cannot pass unnoticed;
- a row that is not in the table at all (a new task, a renamed request) passes and is
  reported on its own line as having no budget;
- a row listed under `too_few_requests` passes and is only counted.

Standard library only, so the unit tests import it without locust.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MARGIN = 1.5
FLOOR_MS = 250
MIN_REQUESTS = 21
RUNS = 5
PERCENT = 0.95

BUDGET_FILE = Path(__file__).with_name("p95_budgets.json")
NIGHTLY_WORKFLOW = "Nightly"
STATS_ARTIFACT = "nightly-load-stats"
STATS_CSV = "load_stats.csv"

_LOG_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_SHUTDOWN = re.compile(r"Shutting down \(exit code (\d+)\)")
_PERCENTILE_HEADER = "Response time percentiles (approximated)"
_PERCENTILE_COLUMNS = 11  # 50% to 100%, as locust prints them
_P95_COLUMN = 5


@dataclass(frozen=True)
class Row:
    """One locust stats row: its request count and its p95 in milliseconds."""

    requests: int
    p95_ms: int


# --- Reading locust stats ----------------------------------------------------------


def _final_table(text: str) -> tuple[list[str], tuple[int, int, int], dict[str, Row]]:
    """The log's lines as given; the indexes of the last `Shutting down` line, of the
    percentile table's header after it, and of the separator that ends the table's
    rows; and those rows. A line's `gh run view --log` prefix is ignored."""
    lines = [_LOG_PREFIX.sub("", raw) for raw in text.splitlines()]
    shutdowns = [i for i, line in enumerate(lines) if _SHUTDOWN.search(line)]
    if not shutdowns:
        raise ValueError("no `Shutting down (exit code N)` line: no finished locust run")
    last = shutdowns[-1]
    code = int(_SHUTDOWN.search(lines[last]).group(1))
    if code != 0:
        raise ValueError(f"the last locust run exited {code}, not 0")
    try:
        header = next(i for i in range(last, len(lines)) if lines[i].strip() == _PERCENTILE_HEADER)
    except StopIteration:
        raise ValueError("no percentile table after the last `Shutting down` line") from None
    rows: dict[str, Row] = {}
    # The header line, a line naming the columns, a dashed separator, the rows, and
    # another separator before the Aggregated row.
    end = header + 3
    while end < len(lines) and lines[end].strip() and not lines[end].startswith("-"):
        line = lines[end]
        words = line.split()
        numbers = words[-(_PERCENTILE_COLUMNS + 1) :]
        if len(words) < 2 + len(numbers) or not all(w.isdigit() for w in numbers):
            raise ValueError(f"unreadable percentile row: {line!r}")
        name = " ".join(words[1 : -len(numbers)])
        rows[f"{words[0]} {name}"] = Row(
            requests=int(numbers[-1]), p95_ms=int(numbers[_P95_COLUMN])
        )
        end += 1
    if not rows:
        raise ValueError("the percentile table after the last `Shutting down` line is empty")
    return text.splitlines(), (last, header, end), rows


def parse_log(text: str) -> dict[str, Row]:
    """The rows of the percentile table locust printed after the LAST `Shutting down`
    line of `text` (a `gh run view --log` dump or a plain console log), keyed
    `METHOD name`. ValueError when there is no such table or that run did not exit 0."""
    return _final_table(text)[2]


def log_excerpt(text: str) -> str:
    """The part of a log `parse_log` reads, unchanged: the last `Shutting down` line,
    then the percentile table after it to its Aggregated row."""
    raw, (last, header, end), _ = _final_table(text)
    return "\n".join([raw[last], *raw[header : end + 2]]) + "\n"


def parse_stats_csv(text: str) -> dict[str, Row]:
    """The rows of a locust `--csv` `_stats.csv` file, keyed `METHOD name`; the
    Aggregated row and rows with no requests are left out."""
    rows: dict[str, Row] = {}
    reader = csv.DictReader(io.StringIO(text))
    missing = {"Type", "Name", "Request Count", "95%"} - set(reader.fieldnames or ())
    if missing:
        raise ValueError(f"not a locust stats CSV: no column {sorted(missing)}")
    for record in reader:
        if not record["Type"] and record["Name"] == "Aggregated":
            continue
        requests = int(record["Request Count"])
        if requests:
            rows[f"{record['Type']} {record['Name']}"] = Row(requests, int(record["95%"]))
    if not rows:
        raise ValueError("the stats CSV holds no request row")
    return rows


def parse_stats(text: str) -> dict[str, Row]:
    """A stats CSV (it starts with locust's `Type,Name,` header) or a log."""
    if text.startswith("Type,Name,"):
        return parse_stats_csv(text)
    return parse_log(text)


def observed(entries: Mapping[object, object]) -> dict[str, Row]:
    """The rows of a live locust `RequestStats.entries`, keyed `METHOD name`, with the
    same p95 locust prints (`get_response_time_percentile(0.95)`)."""
    rows = {}
    for entry in entries.values():
        if entry.num_requests:
            rows[f"{entry.method} {entry.name}"] = Row(
                entry.num_requests, int(entry.get_response_time_percentile(PERCENT))
            )
    return rows


# --- Deriving the table ------------------------------------------------------------


def budget_ms(p95_values: Iterable[int]) -> int:
    """MARGIN times the median of the values, rounded up, and never below FLOOR_MS."""
    return max(math.ceil(MARGIN * statistics.median(p95_values)), FLOOR_MS)


def derive(runs: Mapping[str, Mapping[str, Row]], sources: Mapping[str, str], derived_on: str):
    """The budget table for exactly RUNS runs (run id to its rows), in run-id order as
    given. `sources` names where each run's stats were read from."""
    if len(runs) != RUNS:
        raise ValueError(f"the budgets come from exactly {RUNS} runs, not {len(runs)}")
    ids = list(runs)
    common = set.intersection(*(set(runs[i]) for i in ids))
    budgets, too_few = {}, {}
    for key in sorted(common):
        requests = [runs[i][key].requests for i in ids]
        p95 = [runs[i][key].p95_ms for i in ids]
        if min(requests) >= MIN_REQUESTS:
            budgets[key] = {
                "requests": requests,
                "p95_ms": p95,
                "median_ms": int(statistics.median(p95)),
                "budget_ms": budget_ms(p95),
            }
        else:
            too_few[key] = {"requests": requests}
    return {
        "issue": 1305,
        "derived_on": derived_on,
        "rule": (
            f"budget = max(ceil({MARGIN} x median of the {RUNS} p95 values), {FLOOR_MS} ms) "
            f"for a row with at least {MIN_REQUESTS} requests in every run; a run fails "
            "when a budgeted row's p95 is over its budget, whatever its request count in "
            "that run, or when it recorded no requests; a row under too_few_requests or not in "
            "the table at all passes"
        ),
        "margin": MARGIN,
        "floor_ms": FLOOR_MS,
        "min_requests": MIN_REQUESTS,
        "runs": [{"id": i, "source": sources[i]} for i in ids],
        "budgets": budgets,
        "too_few_requests": too_few,
    }


def dump_table(table: Mapping) -> str:
    """The table as JSON with one line per row, for a readable diff."""
    out = ["{"]
    keys = list(table)
    for n, key in enumerate(keys):
        end = "," if n < len(keys) - 1 else ""
        value = table[key]
        if key in ("budgets", "too_few_requests", "runs") and value:
            items = value.items() if isinstance(value, Mapping) else enumerate(value)
            body = [
                (f"    {json.dumps(k)}: " if isinstance(value, Mapping) else "    ") + json.dumps(v)
                for k, v in items
            ]
            opening, closing = ("{", "}") if isinstance(value, Mapping) else ("[", "]")
            out.append(f"  {json.dumps(key)}: {opening}")
            out.append(",\n".join(body))
            out.append(f"  {closing}{end}")
        else:
            out.append(f"  {json.dumps(key)}: {json.dumps(value)}{end}")
    out.append("}")
    return "\n".join(out) + "\n"


def load_table(path: Path) -> dict:
    """The budget table at `path`; ValueError when it is not one."""
    table = json.loads(path.read_text())
    budgets = table.get("budgets") if isinstance(table, dict) else None
    if not isinstance(budgets, dict) or not budgets:
        raise ValueError(f"{path} has no budgets")
    for key, entry in budgets.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("budget_ms"), int):
            raise ValueError(f"{path}: the budget of {key!r} is not a whole number of ms")
    if not isinstance(table.get("too_few_requests", {}), dict):
        raise ValueError(f"{path}: too_few_requests is not a mapping")
    return table


# --- Judging a run -----------------------------------------------------------------


@dataclass
class Verdict:
    within: list[tuple[str, Row, int]] = field(default_factory=list)
    over: list[tuple[str, Row, int]] = field(default_factory=list)
    no_requests: list[tuple[str, int]] = field(default_factory=list)
    no_budget: list[tuple[str, Row]] = field(default_factory=list)
    too_few: list[tuple[str, Row]] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.over or self.no_requests)

    def failure_lines(self) -> list[str]:
        lines = [
            f"p95 over budget: {key}: p95 {row.p95_ms} ms, budget {budget} ms "
            f"({row.requests} requests)"
            for key, row, budget in self.over
        ]
        lines += [
            f"p95 budget row recorded no requests: {key} (budget {budget} ms); "
            "a renamed or dropped task, or one that never ran"
            for key, budget in self.no_requests
        ]
        return lines

    def note_lines(self) -> list[str]:
        return [
            f"p95 no budget: {key}: p95 {row.p95_ms} ms over {row.requests} requests; "
            "not in tests/load/p95_budgets.json, so not judged"
            for key, row in self.no_budget
        ]

    def summary(self) -> str:
        budgeted = len(self.within) + len(self.over) + len(self.no_requests)
        return (
            f"p95 budgets: {budgeted} budgeted, {len(self.within)} within, "
            f"{len(self.over)} over, {len(self.no_requests)} without requests; "
            f"{len(self.no_budget)} rows with no budget"
        )

    def table(self) -> str:
        """Every row, budgeted or not, one per line, for the verdict file."""
        heading = f"{'verdict':<12} {'requests':>8} {'p95 ms':>7} {'budget':>7}  row"
        out = [self.summary(), "", heading]
        rows = [("OVER", key, row, budget) for key, row, budget in self.over]
        rows += [("NO REQUESTS", key, Row(0, 0), budget) for key, budget in self.no_requests]
        rows += [("within", key, row, budget) for key, row, budget in self.within]
        rows += [("no budget", key, row, None) for key, row in self.no_budget]
        rows += [("too few", key, row, None) for key, row in self.too_few]
        for verdict, key, row, budget in rows:
            shown = "-" if budget is None else str(budget)
            out.append(f"{verdict:<12} {row.requests:>8} {row.p95_ms:>7} {shown:>7}  {key}")
        return "\n".join(out) + "\n"


def evaluate(table: Mapping, rows: Mapping[str, Row]) -> Verdict:
    """Judge one run's rows against the table (see the module docstring)."""
    verdict = Verdict()
    budgets = table["budgets"]
    known_small = table.get("too_few_requests", {})
    for key in sorted(budgets):
        budget = budgets[key]["budget_ms"]
        row = rows.get(key)
        if row is None or row.requests == 0:
            verdict.no_requests.append((key, budget))
        elif row.p95_ms > budget:
            verdict.over.append((key, row, budget))
        else:
            verdict.within.append((key, row, budget))
    for key in sorted(set(rows) - set(budgets)):
        if rows[key].requests == 0:
            continue
        if key in known_small:
            verdict.too_few.append((key, rows[key]))
        else:
            verdict.no_budget.append((key, rows[key]))
    return verdict


# --- The derivation command --------------------------------------------------------


def _run_gh(args: list[str]) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def fetch_run(
    run_id: str, gh: Callable[[list[str]], str] = _run_gh
) -> tuple[dict[str, Row], str, str, str]:
    """One nightly run's rows, where they came from, and a file name and text to keep
    them under: the stats artifact's CSV when the run has one, else the excerpt of the
    run's log that was read. RuntimeError when the run is not a successful Nightly run."""
    info = json.loads(gh(["run", "view", run_id, "--json", "conclusion,workflowName"]))
    if info.get("workflowName") != NIGHTLY_WORKFLOW or info.get("conclusion") != "success":
        raise RuntimeError(
            f"run {run_id} is a {info.get('conclusion')!r} run of {info.get('workflowName')!r}, "
            f"not a successful {NIGHTLY_WORKFLOW!r} run"
        )
    with tempfile.TemporaryDirectory() as tmp:
        try:
            gh(["run", "download", run_id, "--name", STATS_ARTIFACT, "--dir", tmp])
        except RuntimeError:
            pass
        stats = Path(tmp) / STATS_CSV
        if stats.is_file():
            text = stats.read_text()
            return parse_stats_csv(text), f"{STATS_ARTIFACT}/{STATS_CSV}", f"{run_id}.csv", text
    log = gh(["run", "view", run_id, "--log"])
    return parse_log(log), "run log", f"{run_id}.txt", log_excerpt(log)


def main(
    argv: list[str] | None = None,
    gh: Callable[[list[str]], str] = _run_gh,
    clock: Callable[[timezone], datetime] = datetime.now,
) -> int:
    """The derivation command; `gh` and `clock` are replaceable for the tests."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("runs", nargs="+", help=f"{RUNS} green nightly run ids")
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="RUN_ID=PATH",
        help=(
            "read this run's stats from a saved log or stats CSV instead of fetching it; "
            "nothing then checks that the run was a successful Nightly run (a saved log's "
            "last locust run must still have exited 0; a CSV is not checked at all)"
        ),
    )
    parser.add_argument("--out", type=Path, default=BUDGET_FILE, help="where to write the table")
    parser.add_argument("--date", help="the derivation date (default: today, UTC)")
    parser.add_argument(
        "--save-dir",
        type=Path,
        help="also keep each fetched run's stats here (<id>.csv, or <id>.txt: the log excerpt)",
    )
    args = parser.parse_args(argv)
    if len(args.runs) != RUNS or len(set(args.runs)) != RUNS:
        parser.error(f"give exactly {RUNS} different run ids")
    saved = {}
    for item in args.source:
        run_id, sep, path = item.partition("=")
        if not sep or run_id not in args.runs:
            parser.error(f"--source {item!r} does not name one of the run ids as RUN_ID=PATH")
        saved[run_id] = Path(path)
    runs, sources = {}, {}
    try:
        for run_id in args.runs:
            if run_id in saved:
                runs[run_id] = parse_stats(saved[run_id].read_text())
                sources[run_id] = f"saved file {saved[run_id].name}"
            else:
                runs[run_id], sources[run_id], name, text = fetch_run(run_id, gh)
                if args.save_dir is not None:
                    args.save_dir.mkdir(parents=True, exist_ok=True)
                    (args.save_dir / name).write_text(text)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    derived_on = args.date or clock(timezone.utc).date().isoformat()
    table = derive(runs, sources, derived_on)
    args.out.write_text(dump_table(table))
    print(f"wrote {args.out}: {len(table['budgets'])} budgeted rows")
    for key, entry in table["budgets"].items():
        print(
            f"  {key}: p95 {entry['p95_ms']} median {entry['median_ms']} "
            f"budget {entry['budget_ms']} ms"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
