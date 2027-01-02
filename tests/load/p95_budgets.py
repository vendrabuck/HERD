"""Per-endpoint p95 latency budgets for `make test-load` (issues #1305, #1739, #2230, #2303,
#2304).

The budget table is `p95_budgets.json`, next to this file. It is derived, never typed
by hand, from the stats of every green nightly on main that carries the
`nightly-load-stats` artifact. Those stats are kept in the store,
`tests/unit/fixtures/load_p95/`: one `<run id>.csv` per run (the artifact's
`load_stats.csv`, byte for byte as downloaded, CRLF line ends included) and
`runs.json`, one record per run: what `gh run list` reported about the run (id,
created and started times, commit, branch, workflow, conclusion, event, attempt),
the repository, what the artifact listing reported about its artifact (id, digest,
created time), and `csv_sha256`, the SHA-256 of the CSV computed when it was
fetched. GitHub's artifact digest is of the zip it serves, not of the CSV in it, so
it names which artifact was read; `csv_sha256` is what `read_store` checks, so a
stored CSV edited after the fetch is refused. Neither proves the fetch itself read
the right file. Refresh the store and the table with

    uv run python tests/load/p95_budgets.py

which lists the green Nightly runs on main of REPOSITORY through the read-only `gh`
CLI, downloads the artifact of each run the store does not hold yet, and derives the
table from every run in the store. A run whose artifact is gone (runs before #1305
have none, and GitHub deletes it after 30 days) is skipped and named; a run already
in the store stays there and counts for good, also after its artifact expires.
`--offline` derives from the store alone. The unit tests derive the table again from
the store and compare it with the checked-in one. docs/LOAD_TESTING.md, "Refreshing the
data", has the steps of a refresh in order; the first is one green nightly on main of
today's locustfile, so that a row whose weight was raised is not taken for a thin one.

Green: a run counts only when `gh` reports it as a run of the `Nightly` workflow on
the `main` branch whose conclusion is `success`, whether the schedule or a dispatch
started it. `gh run list --status success` asks for nothing else, and the derivation
refuses any record in the store that is not green, so a red run's numbers are never
counted. A run's conclusion is its latest attempt's, so a run on attempt 2 or later
is refused unless its artifact was created after that attempt started (an earlier
attempt's artifact was created before it); a run with more than one live artifact of
that name is refused too, since the download could read either. The listing asks for
the newest LIST_LIMIT green runs; when it returns that many and the oldest of them
was created after the newest stored run (or the store is empty), green runs between
the two may be missing, and the refresh fails instead of deriving from a cut list.

The rule, for each stats row (`METHOD name`) any run of the store recorded, except the
rows of RETIRED_ROWS (below). A stored run says one of three things about a row, by its
count of the row's requests:

- MIN_REQUESTS or more: a full run. A row is judged from its full runs alone;
- 1 to MIN_REQUESTS - 1: a thin run, which says nothing about the row's p95 (issue
  #2304). Locust's p95 of n <= 20 requests is the slowest request, so the p95 of a thin
  run is one request's time, not a percentile; from 21 to 40 requests it is the second
  slowest, so the minimum is a floor on what the number means, not a promise that it is
  a stable percentile. The table names the thin runs of a budgeted or waiting row under
  `thin_runs`;
- 0: the run did not record the row. Before the row's first recorded run that says
  nothing (its request was not written yet; the owner's decision of 2026-12-23, issue
  #2230). After it, the run gives no p95 and takes nothing away either: a budgeted row
  keeps its budget, so every later run without the row fails (`evaluate`), the table
  names such runs under `missed_runs`, and the refresh prints them for a budgeted row.

The first of these that holds decides the row:

- it is in BUDGETS_GIVEN_UP, or has no full run: listed under `too_few_requests` and not
  budgeted (a given-up row with its reason, `budget_given_up`);
- it has fewer than MIN_RUNS full runs: listed under `waiting_for_runs` with
  `runs_needed`, how many more it needs, and not budgeted yet;
- else it is budgeted: budget = max(ceil(MARGIN x the worst p95 of its full runs),
  FLOOR_MS), then rounded up to the recording step locust uses at that size (below).

A thin run and a run without the row are kept apart because they mean different things:
1 to 20 requests is chance, a row its task sends too rarely to measure, while a row that
sends 21 or more in a run sends none by chance about once in 10 ** 9 runs (exp(-21),
taking its count as Poisson), so a 0 is a request that was renamed, dropped, or never
ran.

A row that stays thin. Its budget judges no p95 while the runs are thin, only a median
(`evaluate`), so a budgeted row whose newest THIN_RUNS_LIMIT runs are all thin fails the
unit test on the table (`rows_that_stay_thin`), and the refresh prints it. Only the runs
that recorded the row are counted, so a run without it neither ends the row of thin runs
nor adds to it. Two ways out: raise the weight of its task, or give the budget up.
Stored runs do not change, so either way the row goes into BUDGETS_GIVEN_UP with the
reason, unless a run stored since is full, and the table is derived again. An entry
there holds only for a row that stayed thin (`stayed_thin`): one that never had
THIN_RUNS_LIMIT thin runs in a row, or has had that many full ones in a row since, fails
the unit tests. The entry then goes and the budget is back, from all the row's full
runs.

A row whose request was removed. A stored run counts for good, so its rows stay in the
data, and the unit tests fail on a row of the table the locustfile does not send, since
that is also what a renamed or mistyped request looks like. RETIRED_ROWS is how a person
says the request was removed on purpose (issue #2303): `derive` leaves the row out of
the table, the refresh prints it with the budget it had, and no stored CSV changes, so
the other rows lose nothing. If the request is sent again, the unit tests ask for the
entry to be removed, and the row is judged from its old runs as before.

What the rule does not do:

- a run in which a budgeted row is thin passes that row at any p95 while its median is
  within the budget, with a line that says so, and with fewer than MEDIAN_REQUESTS
  requests at any median;
- the thin runs in a row are counted in the store, so nothing is said about them before
  a refresh stores the nightlies, and a red nightly, which is never stored, is not
  counted;
- a row that never had MIN_RUNS full runs has no budget to give up, so no test fails on
  its thin runs: `too_few_requests` and `waiting_for_runs` list it;
- a row with no budget that stops being recorded fails no run: it has no budget to
  fail. Only the unit tests see it, when the locustfile no longer sends the row;
- the count moves only when the store does: however many nightlies recorded a new row,
  a run reports it as not judged until a refresh has stored MIN_RUNS full ones and its
  table is merged;
- which run was a row's first is read from the store alone. A row whose earlier runs
  were never stored (red, or their artifact expired) starts at the first stored one.

Locust's recording steps (`locust.stats.bucket_response_time`): before it computes a
percentile, locust rounds each response time with Python's `round` (a tie goes to
the even neighbour), to the nearest 1 ms below 100 ms, the nearest 10 ms from 100 to
under 1000 ms, the nearest 100 ms from 1000 to under 10000 ms, and the nearest
1000 ms from 10000 ms up; the percentile is then held between the run's fastest and
slowest single request. `recording_step_ms` mirrors those steps and `recorded_ms`
the rounding, and the unit tests compare `recorded_ms` with locust's own function, so
a locust upgrade that changes them fails there. A budget that is not a recordable
value judges like the next recordable value below it (with 790 ms as the worst,
1185 ms passes only what locust records as 1100 ms); rounded up to the step, a run
whose p95 is exactly MARGIN times the worst green p95 records at most the budget and
passes, and the next recorded value above the budget fails.

A budget must fail on a regression and never on noise. The worst green p95 is noise
the stack has already shown it makes on a GitHub runner, so the budget sits MARGIN
times above it: a run fails only when the row is half as slow again as the slowest
green run ever measured. MARGIN is the owner's decision (2026-12-08, issue #1739; it
replaced 1.5 x the median). FLOOR_MS is from issue #1305: 40 green nightly runs,
some on branches, judged against the first table, left two rows within 7 percent of
150 ms; docs/LOAD_TESTING.md, "p95 latency budgets", gives the numbers. With the
worst value as the base, adding a green run can only keep or raise a budget, never
lower it.

Order and ties: the runs are ordered by the time each was created (`created_at`),
equal times by the run id as a number; a row's `worst_run` is the first run in that
order with the worst p95.

MIN_RUNS is the fewest runs the table is derived from. One run is one draw of a
noisy number: if the green runs' p95 values of a row are exchangeable, the chance
that the next green run is slower than the worst of n is 1 / (n + 1), so a table from
one run is beaten by every other run half the time, and from five runs at most one
time in six; MARGIN covers how far past the worst such a run lands. The argument is
about one row's values, so the same number is the fewest full runs of its own a row
needs. THIN_RUNS_LIMIT is the same number by issue #2304's proposal.

How a run is judged (`evaluate`), from the stats locust keeps for the whole run:

- a budgeted row with MIN_REQUESTS or more requests whose p95 is above its budget fails
  the run, named with its p95 and its budget; a p95 equal to the budget passes;
- a budgeted row with MEDIAN_REQUESTS to MIN_REQUESTS - 1 requests whose median is above
  its budget fails the run, named with its median and its budget; a median equal to the
  budget passes. Locust's median of an even count is the slower of the two in the middle,
  so the row fails once at least half of its requests are over: 3 of 5, 10 of 20. A locust
  user waits for each answer, so a slow request is sent less often: 3 seconds added to the
  unread count took it from 34 requests to 19, and without this rule that run passed.
  MEDIAN_REQUESTS is 5 so that one or two slow requests never fail a thin row;
- any other budgeted row with 1 to MIN_REQUESTS - 1 requests is not judged: it passes at
  any p95, is reported on its own line, and is counted apart from the rows within budget;
- a budgeted row that recorded no requests fails the run, so a renamed or dropped
  task cannot pass unnoticed;
- a row that is not in the table at all (a new task, a renamed request), or that waits
  for runs, passes and is reported on its own line as having no budget, with how many
  runs it still needs;
- a row listed under `too_few_requests` passes and is only listed in the verdict file.

Standard library only, so the unit tests import it without locust.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

MARGIN = 1.5
FLOOR_MS = 250
MIN_REQUESTS = 21
MEDIAN_REQUESTS = 5
MIN_RUNS = 5
THIN_RUNS_LIMIT = 5
PERCENT = 0.95
MEDIAN = 0.5

# Locust's recording steps (module docstring), as powers of ten: (below this many ms,
# round to 10 ** this many ms), and the power for everything above the last bound.
RECORDING_STEPS = ((100, 0), (1000, 1), (10_000, 2))
TOP_RECORDING_POWER = 3

BUDGET_FILE = Path(__file__).with_name("p95_budgets.json")
STORE_DIR = Path(__file__).resolve().parents[1] / "unit" / "fixtures" / "load_p95"
MANIFEST = "runs.json"
REPOSITORY = "vendrabuck/HERD"
NIGHTLY_WORKFLOW = "Nightly"
NIGHTLY_WORKFLOW_FILE = "nightly.yml"
MAIN_BRANCH = "main"
GREEN_CONCLUSION = "success"
STATS_ARTIFACT = "nightly-load-stats"
STATS_CSV = "load_stats.csv"
LIST_LIMIT = 200

_SLOW_DRIVERS_ONLY = (
    "SlowDriverCaller runs alone, only under `make test-load-slow-drivers` (issue #2386), which "
    "judges itself; no nightly records it"
)
_DEVICE_PLANS_ONLY = (
    "DevicePlanner runs alone, only under `make test-load-device-plans` (issues #2592 and "
    "#2608), which judges itself; no nightly records it"
)
_ASSISTANT_TURNS_ONLY = (
    "AssistantCrowd runs alone, only under `make test-load-assistant-turns` (issue #2557), "
    "which judges itself; no nightly records it"
)
_IMPORT_REHEARSALS_ONLY = (
    "ImportRehearser runs alone, only under `make test-load-import-rehearsals` (issue #2610), "
    "which judges itself; no nightly records it"
)

# Rows the locustfile can send that no run in the store recorded, each with the reason.
# tests/unit/test_load_p95_budgets.py fails on a row the locustfile sends that is
# neither in the table nor here, on an entry here that the table holds, and on an
# entry here the locustfile no longer sends. A pull request that adds a request adds
# its row here; the first refresh after a nightly recorded it moves it into the table
# (budgeted once MIN_RUNS stored runs recorded it with at least MIN_REQUESTS requests
# each), and the test then asks for the entry to be removed.
NOT_IN_THE_DATA = {
    "POST /api/reservations/availability": (
        "added by issue #1939 after the stored runs; the next green nightlies record it"
    ),
    "DELETE /api/reservations/[id] [config load device release]": (
        "DeviceConfigUser sends it only when a ReservationUser booked its device before "
        "on_stop, which no green run in the store did"
    ),
    "GET /api/reservations/ [all, start]": (
        "ReservationUser's start reads it once since issue #1944, after every run in the store"
    ),
    "GET /api/reservations/[id]/activity": (
        "ReservationUser's activity read, added by issue #1944 after every run in the store"
    ),
    "GET /api/reservations/ [all, 500]": (
        "ReservationUser's 500-row admin list, added by issue #1946 after every run in the store"
    ),
    "GET /api/reservations/reports/utilization [year]": (
        "ReservationUser's year-long report, added by issue #1946 after every run in the store"
    ),
    "GET /api/cabling/topologies [ids of a page]": (
        "ReservationUser's read of a list page's topology names, added by issue #2140 after "
        "every run in the store"
    ),
    "GET /api/cabling/connections [one device's cables]": (
        "ACLChecker's read, as a regular user, of one device's cables with the name at each "
        "end, added by issue #2154 after every run in the store"
    ),
    "POST /api/inventory/devices/batch [names a page lacks]": (
        "ACLChecker's batch read of the device names a regular user's page lacks, added by "
        "issue #2141 after every run in the store"
    ),
    "GET /api/inventory/devices?limit=500": (
        "ReservationEditor's start reads its device pool once since issue #2230, after every "
        "run in the store"
    ),
    "PATCH /api/reservations/[id] [edit devices]": (
        "ReservationEditor's change of a booking's device set, added by issue #2230 after "
        "every run in the store"
    ),
    "PATCH /api/reservations/[id] [edit end time]": (
        "ReservationEditor's later end time, added by issue #2230 after every run in the store"
    ),
    "PATCH /api/reservations/[id] [edit refused]": (
        "ReservationEditor's edits refused because another user holds the device, added by "
        "issue #2230 after every run in the store; most runs have none"
    ),
    "POST /api/inventory [slow driver setup]": _SLOW_DRIVERS_ONLY,
    "DELETE /api/inventory [slow driver setup]": _SLOW_DRIVERS_ONLY,
    "POST /api/execution/execute [slow driver call]": _SLOW_DRIVERS_ONLY,
    "GET /api/execution/runs [beside slow driver calls]": _SLOW_DRIVERS_ONLY,
    "POST /api/inventory [device plan setup]": _DEVICE_PLANS_ONLY,
    "GET /api/inventory [device plan setup]": _DEVICE_PLANS_ONLY,
    "DELETE /api/inventory [device plan setup]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans [slow draft]": _DEVICE_PLANS_ONLY,
    "GET /api/ai/quota [beside slow drafts]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans [50 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [50 devices]": _DEVICE_PLANS_ONLY,
    "GET /api/inventory/devices [beside a plan confirm]": _DEVICE_PLANS_ONLY,
    "GET /api/ai/admin/plans [100 plans of 500 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/table [500 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [500 devices]": _DEVICE_PLANS_ONLY,
    "GET /api/inventory/devices [beside a table of 500]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/template [60 fields]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [a template]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/devices [50 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [a template and 50 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/table [500 devices on a planned template]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [a template and 500 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/groups [5 groups of 500 devices]": _DEVICE_PLANS_ONLY,
    "POST /api/ai/admin/plans/[id]/confirm [a template, 500 devices, and 5 groups]": (
        _DEVICE_PLANS_ONLY
    ),
    "GET /api [assistant turn setup]": _ASSISTANT_TURNS_ONLY,
    "POST /api [assistant turn setup]": _ASSISTANT_TURNS_ONLY,
    "PUT /api [assistant turn setup]": _ASSISTANT_TURNS_ONLY,
    "DELETE /api [assistant turn setup]": _ASSISTANT_TURNS_ONLY,
    "POST /api/ai/reservations/[id]/assistant [slow answer]": _ASSISTANT_TURNS_ONLY,
    "GET /api/ai/quota [beside slow turns]": _ASSISTANT_TURNS_ONLY,
    "POST /api/inventory [import rehearsal setup]": _IMPORT_REHEARSALS_ONLY,
    "GET /api/inventory [import rehearsal setup]": _IMPORT_REHEARSALS_ONLY,
    "DELETE /api/inventory [import rehearsal setup]": _IMPORT_REHEARSALS_ONLY,
    "POST /api/inventory/import/rehearsal [50 devices]": _IMPORT_REHEARSALS_ONLY,
    "GET /api/inventory/devices [beside a rehearsal]": _IMPORT_REHEARSALS_ONLY,
}

# Rows that stored runs recorded and whose request was removed on purpose, each with why
# it is gone and the issue number (issue #2303). The table leaves them out; the store
# keeps their runs. To retire a row, name it here and derive the table again
# (`--offline` is enough), in the pull request that removes the request, or in the first
# refresh that brings the row in when no stored run had recorded it by then. The unit
# tests fail on an entry whose row the locustfile still sends, that no stored run
# recorded, that NOT_IN_THE_DATA names too, or that has no reason.
RETIRED_ROWS: dict[str, str] = {}

# Rows the locustfile sends whose budget is given up because their runs stay thin, each
# with the reason: the row is meant to be rare, or its weight was raised in a named
# issue and the stored runs do not show it yet (issue #2304, module docstring). The unit
# tests fail on an entry whose row the locustfile does not send, that has fewer than
# MIN_RUNS full runs (it has no budget to give up), that did not stay thin or is full
# again (`stayed_thin`), that RETIRED_ROWS names too, or that has no reason. Derive the
# table again (`--offline`) after a change here.
BUDGETS_GIVEN_UP: dict[str, str] = {}

_LOG_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_SHUTDOWN = re.compile(r"Shutting down \(exit code (\d+)\)")
_PERCENTILE_HEADER = "Response time percentiles (approximated)"
_PERCENTILE_COLUMNS = 11  # 50% to 100%, as locust prints them
_MEDIAN_COLUMN = 0
_P95_COLUMN = 5


@dataclass(frozen=True)
class Row:
    """One locust stats row: its request count, its p95 in milliseconds, and its median.
    The median is None only for a stats CSV without a `50%` value; `evaluate` then has no
    median to judge a thin row on, which a live run (`observed`) never lacks."""

    requests: int
    p95_ms: int
    median_ms: int | None = None


@dataclass(frozen=True)
class Artifact:
    """One `nightly-load-stats` artifact as the repository's artifact listing reports
    it."""

    id: int
    run_id: str
    digest: str | None
    created_at: str | None


@dataclass(frozen=True)
class Run:
    """One workflow run as `gh run list` reports it, and, once its stats are stored,
    the repository, its artifact's id, digest and creation time, and the SHA-256 of
    its CSV as fetched."""

    id: str
    created_at: str
    started_at: str
    head_sha: str
    branch: str
    workflow: str
    conclusion: str
    event: str
    attempt: int
    repository: str | None = None
    artifact_id: int | None = None
    artifact_digest: str | None = None
    artifact_created_at: str | None = None
    csv_sha256: str | None = None

    def not_green(self) -> str | None:
        """Why this run is not a green main nightly, or None when it is one."""
        wanted = (NIGHTLY_WORKFLOW, MAIN_BRANCH, GREEN_CONCLUSION)
        if (self.workflow, self.branch, self.conclusion) == wanted:
            return None
        return (
            f"run {self.id} is a {self.conclusion!r} run of {self.workflow!r} on "
            f"{self.branch!r}, not a {GREEN_CONCLUSION!r} {NIGHTLY_WORKFLOW!r} run on "
            f"{MAIN_BRANCH!r}"
        )

    def artifact_problem(self, artifacts: Sequence[Artifact]) -> str | None:
        """Why the run's live artifacts cannot be taken as its green attempt's, or None
        when exactly one is and it can (module docstring)."""
        if len(artifacts) != 1:
            ids = sorted(a.id for a in artifacts)
            return (
                f"run {self.id} has {len(artifacts)} live {STATS_ARTIFACT} artifacts "
                f"{ids}, so which one the download reads cannot be told"
            )
        if self.attempt <= 1:
            return None
        made = artifacts[0].created_at
        if not made or not self.started_at:
            return (
                f"run {self.id} is on attempt {self.attempt} and gh reports no creation "
                f"time for its artifact or no start time for that attempt, so which "
                "attempt made the artifact cannot be told"
            )
        if made <= self.started_at:
            return (
                f"run {self.id} is on attempt {self.attempt}, which started at "
                f"{self.started_at}, and its artifact was created at {made}, so an "
                "earlier attempt may have made it"
            )
        return None

    @classmethod
    def from_gh(cls, record: Mapping) -> Run:
        """A run from one record of `gh run list --json` (RUN_FIELDS)."""
        return cls(
            id=str(record["databaseId"]),
            created_at=record["createdAt"],
            started_at=record["startedAt"],
            head_sha=record["headSha"],
            branch=record["headBranch"],
            workflow=record["workflowName"],
            conclusion=record["conclusion"],
            event=record["event"],
            attempt=int(record["attempt"]),
        )


RUN_FIELDS = (
    "databaseId,createdAt,startedAt,headSha,headBranch,workflowName,conclusion,event,attempt"
)


def start_order(run: Run) -> tuple[str, int]:
    """The key that orders runs by the time each was created, equal times by the id
    as a number."""
    return run.created_at, int(run.id)


# --- Reading locust stats ----------------------------------------------------------


def parse_log(text: str) -> dict[str, Row]:
    """The rows of the percentile table locust printed after the LAST `Shutting down`
    line of `text` (a `gh run view --log` dump or a plain console log), keyed
    `METHOD name`. ValueError when there is no such table or that run did not exit 0.
    For reading a log by hand; the derivation reads only the artifact's CSV."""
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
            requests=int(numbers[-1]),
            p95_ms=int(numbers[_P95_COLUMN]),
            median_ms=int(numbers[_MEDIAN_COLUMN]),
        )
        end += 1
    if not rows:
        raise ValueError("the percentile table after the last `Shutting down` line is empty")
    return rows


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
            median = record.get("50%")
            rows[f"{record['Type']} {record['Name']}"] = Row(
                requests, int(record["95%"]), int(median) if median else None
            )
    if not rows:
        raise ValueError("the stats CSV holds no request row")
    return rows


def observed(entries: Mapping[object, object]) -> dict[str, Row]:
    """The rows of a live locust `RequestStats.entries`, keyed `METHOD name`, with the
    same p95 and median locust prints (`get_response_time_percentile`)."""
    rows = {}
    for entry in entries.values():
        if entry.num_requests:
            rows[f"{entry.method} {entry.name}"] = Row(
                entry.num_requests,
                int(entry.get_response_time_percentile(PERCENT)),
                int(entry.get_response_time_percentile(MEDIAN)),
            )
    return rows


# --- Deriving the table ------------------------------------------------------------


def _recording_power(ms: float) -> int:
    for below, power in RECORDING_STEPS:
        if ms < below:
            return power
    return TOP_RECORDING_POWER


def recording_step_ms(ms: float) -> int:
    """The step, in ms, to which locust rounds a response time of `ms` before it
    computes a percentile (RECORDING_STEPS, the module docstring)."""
    return 10 ** _recording_power(ms)


def recorded_ms(ms: float) -> int:
    """The time locust keeps for a response of `ms`: rounded with Python's `round` to
    its recording step, as `locust.stats.bucket_response_time` does."""
    return int(round(ms, -_recording_power(ms)))


def budget_ms(p95_values: Iterable[int]) -> int:
    """MARGIN times the worst (largest) value, rounded up to a whole ms, never below
    FLOOR_MS, then rounded up to the recording step at that size, so the budget is a
    value locust can record and a p95 of MARGIN times the worst, as locust records
    it, is at most the budget."""
    raw = max(math.ceil(MARGIN * max(p95_values)), FLOOR_MS)
    step = recording_step_ms(raw)
    return -(-raw // step) * step


def missed_runs(requests: Sequence[int], run_ids: Sequence[str]) -> list[str]:
    """The runs after a row's first one that did not record it, given its requests in
    each run (0 for a run that did not record it)."""
    first = next(n for n, count in enumerate(requests) if count)
    return [run_ids[n] for n in range(first, len(requests)) if not requests[n]]


def runs_in_a_row(requests: Sequence[int], *, thin: bool) -> int:
    """How many of the row's newest runs in a row are thin, or full when `thin` is false,
    given its requests in each run, oldest first. A run that did not record the row (0)
    is skipped."""
    count = 0
    for n in reversed(requests):
        if n and (n < MIN_REQUESTS) != thin:
            break
        count += bool(n)
    return count


def stayed_thin(requests: Sequence[int]) -> bool:
    """Whether the row's newest THIN_RUNS_LIMIT runs in a row that are alike, all thin or
    all full, are thin ones, given its requests in each run, oldest first. False when no
    THIN_RUNS_LIMIT runs in a row are alike."""
    for end in range(len(requests), 0, -1):
        for thin in (True, False):
            if runs_in_a_row(requests[:end], thin=thin) >= THIN_RUNS_LIMIT:
                return thin
    return False


def rows_that_stay_thin(table: Mapping) -> dict[str, int]:
    """Each budgeted row whose newest THIN_RUNS_LIMIT or more runs are all thin, with how
    many are."""
    counts = {
        key: runs_in_a_row(entry["requests"], thin=True) for key, entry in table["budgets"].items()
    }
    return {key: count for key, count in counts.items() if count >= THIN_RUNS_LIMIT}


def derive(
    runs: Sequence[tuple[Run, Mapping[str, Row]]],
    derived_on: str,
    retired: Mapping[str, str] | None = None,
    given_up: Mapping[str, str] | None = None,
) -> dict:
    """The budget table for the given runs (each with its stats rows), in start_order.
    Each row is judged from the runs that recorded it with at least MIN_REQUESTS requests
    (module docstring); in its lists, one value per run of the table, a run that did not
    record it has 0 requests, and every run with fewer than MIN_REQUESTS a null p95.
    `retired` and `given_up` are RETIRED_ROWS and BUDGETS_GIVEN_UP unless given.
    ValueError when there are fewer than MIN_RUNS runs, a run is given twice, or a
    run is not a green main nightly."""
    retired = RETIRED_ROWS if retired is None else retired
    given_up = BUDGETS_GIVEN_UP if given_up is None else given_up
    if len(runs) < MIN_RUNS:
        raise ValueError(f"the budgets come from at least {MIN_RUNS} green runs, not {len(runs)}")
    ids = [run.id for run, _ in runs]
    if len(set(ids)) != len(ids):
        raise ValueError(f"a run is given twice: {sorted(ids)}")
    for run, _ in runs:
        reason = run.not_green()
        if reason:
            raise ValueError(f"{reason}; only green runs count")
    ordered = sorted(runs, key=lambda pair: start_order(pair[0]))
    run_ids = [run.id for run, _ in ordered]
    keys = {key for _, rows in ordered for key, row in rows.items() if row.requests}
    budgets, waiting, too_few = {}, {}, {}
    for key in sorted(keys - set(retired)):
        found = [rows.get(key) for _, rows in ordered]
        requests = [row.requests if row else 0 for row in found]
        p95 = [row.p95_ms if row and row.requests >= MIN_REQUESTS else None for row in found]
        full = [ms for ms in p95 if ms is not None]
        thin = [run_ids[n] for n, count in enumerate(requests) if 0 < count < MIN_REQUESTS]
        if key in given_up:
            too_few[key] = {"requests": requests, "budget_given_up": given_up[key]}
        elif not full:
            too_few[key] = {"requests": requests}
        elif len(full) < MIN_RUNS:
            waiting[key] = {"requests": requests, "runs_needed": MIN_RUNS - len(full)}
            if thin:
                waiting[key]["thin_runs"] = thin
        else:
            worst = max(full)
            budgets[key] = {
                "requests": requests,
                "p95_ms": p95,
                "worst_ms": worst,
                "worst_run": run_ids[p95.index(worst)],
                "budget_ms": budget_ms([worst]),
            }
            missed = missed_runs(requests, run_ids)
            if missed:
                budgets[key]["missed_runs"] = missed
            if thin:
                budgets[key]["thin_runs"] = thin
    return {
        "issue": 1739,
        "derived_on": derived_on,
        "rule": (
            f"budget = max(ceil({MARGIN} x the worst p95 of every green main nightly with "
            f"the {STATS_ARTIFACT} artifact), {FLOOR_MS} ms), rounded up to locust's "
            "recording step at that size (1 ms below 100 ms, 10 ms below 1000 ms, 100 ms "
            f"below 10000 ms, 1000 ms from there up), for a row that at least {MIN_RUNS} "
            f"runs recorded with at least {MIN_REQUESTS} requests each; a run with fewer "
            "(thin_runs) or none (missed_runs) gives the row no p95 and takes no budget "
            "away; a run fails when a budgeted row recorded no requests, or recorded at "
            f"least {MIN_REQUESTS} and its p95 is over its budget, or {MEDIAN_REQUESTS} to "
            f"{MIN_REQUESTS - 1} and its median is; any other budgeted row with 1 to "
            f"{MIN_REQUESTS - 1} requests in the run is not judged; a row under "
            "waiting_for_runs or too_few_requests or not in the table at all passes"
        ),
        "margin": MARGIN,
        "floor_ms": FLOOR_MS,
        "min_requests": MIN_REQUESTS,
        "min_runs": MIN_RUNS,
        "stats": f"{STATS_ARTIFACT}/{STATS_CSV}",
        "runs": [
            {"id": run.id, "created_at": run.created_at, "head_sha": run.head_sha}
            for run, _ in ordered
        ],
        "budgets": budgets,
        "waiting_for_runs": waiting,
        "too_few_requests": too_few,
    }


def dump_table(table: Mapping) -> str:
    """The table as JSON with one line per row, for a readable diff."""
    out = ["{"]
    keys = list(table)
    for n, key in enumerate(keys):
        end = "," if n < len(keys) - 1 else ""
        value = table[key]
        if key in ("budgets", "waiting_for_runs", "too_few_requests", "runs") and value:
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
    for section in ("waiting_for_runs", "too_few_requests"):
        if not isinstance(table.get(section, {}), dict):
            raise ValueError(f"{path}: {section} is not a mapping")
    return table


# --- Judging a run -----------------------------------------------------------------


@dataclass
class Verdict:
    within: list[tuple[str, Row, int]] = field(default_factory=list)
    over: list[tuple[str, Row, int]] = field(default_factory=list)
    # A budgeted row with 1 to MIN_REQUESTS - 1 requests in the run, unless its median is
    # over the budget, which puts it in `over`.
    not_judged: list[tuple[str, Row, int]] = field(default_factory=list)
    no_requests: list[tuple[str, int]] = field(default_factory=list)
    # Each with why it has none, for its note line.
    no_budget: list[tuple[str, Row, str]] = field(default_factory=list)
    too_few: list[tuple[str, Row]] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.over or self.no_requests)

    def failure_lines(self) -> list[str]:
        lines = [
            f"p95 over budget: {key}: p95 {row.p95_ms} ms, budget {budget} ms "
            f"({row.requests} requests)"
            if row.requests >= MIN_REQUESTS
            else f"median over budget: {key}: median {row.median_ms} ms, budget {budget} ms "
            f"({row.requests} requests, {MIN_REQUESTS} needed for a p95)"
            for key, row, budget in self.over
        ]
        lines += [
            f"p95 budget row recorded no requests: {key} (budget {budget} ms); "
            "a renamed or dropped task, or one that never ran"
            for key, budget in self.no_requests
        ]
        return lines

    def note_lines(self) -> list[str]:
        lines = [
            f"p95 not judged: {key}: {row.requests} requests, {MIN_REQUESTS} needed"
            for key, row, _ in self.not_judged
        ]
        return lines + [
            f"p95 no budget: {key}: p95 {row.p95_ms} ms over {row.requests} requests; "
            f"not judged: {reason}"
            for key, row, reason in self.no_budget
        ]

    def summary(self) -> str:
        budgeted = sum(map(len, (self.within, self.over, self.no_requests, self.not_judged)))
        return (
            f"p95 budgets: {budgeted} budgeted, {len(self.within)} within, "
            f"{len(self.over)} over, {len(self.no_requests)} without requests; "
            f"{len(self.not_judged)} not judged (under {MIN_REQUESTS} requests); "
            f"{len(self.no_budget)} rows with no budget"
        )

    def table(self) -> str:
        """Every row, budgeted or not, one per line, for the verdict file."""
        heading = f"{'verdict':<12} {'requests':>8} {'p95 ms':>7} {'budget':>7}  row"
        out = [self.summary(), "", heading]
        rows = [("OVER", key, row, budget) for key, row, budget in self.over]
        rows += [("NO REQUESTS", key, Row(0, 0), budget) for key, budget in self.no_requests]
        rows += [("not judged", key, row, budget) for key, row, budget in self.not_judged]
        rows += [("within", key, row, budget) for key, row, budget in self.within]
        rows += [("no budget", key, row, None) for key, row, _ in self.no_budget]
        rows += [("too few", key, row, None) for key, row in self.too_few]
        for verdict, key, row, budget in rows:
            shown = "-" if budget is None else str(budget)
            out.append(f"{verdict:<12} {row.requests:>8} {row.p95_ms:>7} {shown:>7}  {key}")
        return "\n".join(out) + "\n"


def _why_no_budget(recorded: int) -> str:
    """Why a row that `recorded` stored runs recorded with enough requests has no budget
    yet."""
    return (
        f"tests/load/p95_budgets.json holds {recorded} of the {MIN_RUNS} green runs a budget "
        f"needs that recorded it with at least {MIN_REQUESTS} requests, so it needs "
        f"{MIN_RUNS - recorded} more"
    )


def evaluate(table: Mapping, rows: Mapping[str, Row]) -> Verdict:
    """Judge one run's rows against the table (see the module docstring)."""
    verdict = Verdict()
    budgets = table["budgets"]
    known_small = table.get("too_few_requests", {})
    waiting = table.get("waiting_for_runs", {})
    for key in sorted(budgets):
        budget = budgets[key]["budget_ms"]
        row = rows.get(key)
        if row is None or row.requests == 0:
            verdict.no_requests.append((key, budget))
        elif row.requests < MIN_REQUESTS:
            slow = row.requests >= MEDIAN_REQUESTS and (row.median_ms or 0) > budget
            (verdict.over if slow else verdict.not_judged).append((key, row, budget))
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
            needed = waiting[key]["runs_needed"] if key in waiting else MIN_RUNS
            verdict.no_budget.append((key, rows[key], _why_no_budget(MIN_RUNS - needed)))
    return verdict


# --- The store of runs -------------------------------------------------------------


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_store(store: Path) -> list[tuple[Run, dict[str, Row], bytes]]:
    """Every run of the store with its rows and its CSV bytes; an empty list when the
    store does not exist or is empty. ValueError when a listed run has no CSV, a CSV's
    SHA-256 is not the `csv_sha256` its record holds (where it holds one), or the
    store holds a file the manifest does not list (a store without a manifest lists
    none)."""
    manifest = store / MANIFEST
    runs = []
    if not manifest.is_file():
        stray = sorted(path.name for path in store.iterdir()) if store.is_dir() else []
        if stray:
            raise ValueError(f"{store} holds files but no {MANIFEST}: {stray}")
        return []
    for record in json.loads(manifest.read_text()):
        run = Run(**record)
        path = store / f"{run.id}.csv"
        if not path.is_file():
            raise ValueError(f"{store}: run {run.id} is listed in {MANIFEST} but has no CSV")
        data = path.read_bytes()
        if run.csv_sha256 is not None and sha256_hex(data) != run.csv_sha256:
            raise ValueError(
                f"{store}: {path.name} has SHA-256 {sha256_hex(data)}, but {MANIFEST} "
                f"records {run.csv_sha256} from the fetch: the file changed after it was "
                "fetched"
            )
        runs.append((run, parse_stats_csv(data.decode("utf-8")), data))
    expected = {MANIFEST, *(f"{run.id}.csv" for run, _, _ in runs)}
    stray = sorted(path.name for path in store.iterdir() if path.name not in expected)
    if stray:
        raise ValueError(f"{store} holds files {MANIFEST} does not list: {stray}")
    return runs


def write_store(store: Path, runs: Sequence[tuple[Run, Mapping[str, Row], bytes]]) -> None:
    """Write every run's CSV bytes unchanged and the manifest, in start_order."""
    store.mkdir(parents=True, exist_ok=True)
    ordered = sorted(runs, key=lambda item: start_order(item[0]))
    for run, _, data in ordered:
        (store / f"{run.id}.csv").write_bytes(data)
    records = [asdict(run) for run, _, _ in ordered]
    (store / MANIFEST).write_text(
        "[\n" + ",\n".join(f"  {json.dumps(r)}" for r in records) + "\n]\n"
    )


# --- Reading GitHub (read-only) ----------------------------------------------------


def _run_gh(args: list[str]) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def list_green_runs(
    gh: Callable[[list[str]], str] = _run_gh, newest_stored: Run | None = None
) -> tuple[list[Run], list[str]]:
    """The green Nightly runs on main of REPOSITORY, and a line for each listed run
    that is not green (never counted). RuntimeError when the listing returns
    LIST_LIMIT records and the oldest of them was created after `newest_stored` (or
    the store is empty): runs older than the listing may then be missing from both."""
    listed = json.loads(
        gh(
            [
                "run",
                "list",
                "--repo",
                REPOSITORY,
                "--workflow",
                NIGHTLY_WORKFLOW_FILE,
                "--branch",
                MAIN_BRANCH,
                "--status",
                GREEN_CONCLUSION,
                "--limit",
                str(LIST_LIMIT),
                "--json",
                RUN_FIELDS,
            ]
        )
    )
    runs = [Run.from_gh(record) for record in listed]
    if len(runs) >= LIST_LIMIT:
        oldest = min(runs, key=start_order)
        if newest_stored is None or start_order(oldest) > start_order(newest_stored):
            stored = (
                "the store holds no run"
                if newest_stored is None
                else f"the newest stored run, {newest_stored.id}, was created at "
                f"{newest_stored.created_at}"
            )
            raise RuntimeError(
                f"gh run list returned {len(runs)} runs, the limit LIST_LIMIT, and the "
                f"oldest of them, {oldest.id}, was created at {oldest.created_at}, while "
                f"{stored}: green runs between the two may be missing; raise LIST_LIMIT"
            )
    green, refused = [], []
    for run in runs:
        reason = run.not_green()
        if reason:
            refused.append(f"{reason}: not counted")
        else:
            green.append(run)
    return green, refused


def live_artifacts(gh: Callable[[list[str]], str] = _run_gh) -> dict[str, list[Artifact]]:
    """The unexpired `nightly-load-stats` artifacts of REPOSITORY by run id, in one
    paginated listing of the repository's artifacts of that name."""
    listed = gh(
        [
            "api",
            "--paginate",
            f"repos/{REPOSITORY}/actions/artifacts?name={STATS_ARTIFACT}&per_page=100",
            "--jq",
            ".artifacts[] | select(.expired | not) | "
            "{id, run_id: .workflow_run.id, digest, created_at} | @json",
        ]
    )
    found: dict[str, list[Artifact]] = {}
    for line in listed.splitlines():
        if line.strip():
            record = json.loads(line)
            artifact = Artifact(
                id=int(record["id"]),
                run_id=str(record["run_id"]),
                digest=record.get("digest"),
                created_at=record.get("created_at"),
            )
            found.setdefault(artifact.run_id, []).append(artifact)
    return found


def fetch_stats(run_id: str, gh: Callable[[list[str]], str] = _run_gh) -> bytes:
    """The bytes of the `load_stats.csv` of the run's `nightly-load-stats` artifact.
    RuntimeError when it cannot be downloaded or holds no load_stats.csv."""
    with tempfile.TemporaryDirectory() as tmp:
        gh(
            [
                "run",
                "download",
                run_id,
                "--repo",
                REPOSITORY,
                "--name",
                STATS_ARTIFACT,
                "--dir",
                tmp,
            ]
        )
        stats = Path(tmp) / STATS_CSV
        if not stats.is_file():
            raise RuntimeError(f"run {run_id}: the {STATS_ARTIFACT} artifact has no {STATS_CSV}")
        return stats.read_bytes()


# --- The derivation command --------------------------------------------------------


def _budgets_before(path: Path) -> dict[str, int]:
    """The budget of each row of the table a refresh is about to replace; none when there
    is no readable table there."""
    try:
        return {key: entry["budget_ms"] for key, entry in load_table(path)["budgets"].items()}
    except (OSError, ValueError):
        return {}


def change_lines(
    before: Mapping[str, int],
    table: Mapping,
    recorded: Iterable[str],
    retired: Mapping[str, str] | None = None,
) -> list[str]:
    """What a refresh must say beside the budgets, given the budgets of the table before,
    the new table, and the rows the stored runs recorded: each retired row with the
    budget it had; each row whose budget is given up, the same way; each other budget of
    the table before that the new one does not hold; each budgeted row whose runs stay
    thin or that some later run did not record; and each row that waits for runs."""
    retired = RETIRED_ROWS if retired is None else retired
    recorded = set(recorded)

    def had(key: str) -> str:
        return f"had a budget of {before[key]} ms" if key in before else "had no budget"

    lines = []
    for key, reason in sorted(retired.items()):
        unknown = "" if key in recorded else "; NO STORED RUN RECORDED IT, so nothing was retired"
        lines.append(f"  RETIRED: {key}: {had(key)} in the table before: {reason}{unknown}")
    given_up = {
        key: entry["budget_given_up"]
        for key, entry in table["too_few_requests"].items()
        if "budget_given_up" in entry
    }
    for key, reason in given_up.items():
        lines.append(f"  BUDGET GIVEN UP: {key}: {had(key)} in the table before: {reason}")
    for key in sorted(set(before) - set(table["budgets"]) - set(retired) - set(given_up)):
        lines.append(
            f"  LOST ITS BUDGET of {before[key]} ms: {key}: fewer than {MIN_RUNS} stored runs "
            f"recorded it with at least {MIN_REQUESTS} requests"
        )
    for key, count in rows_that_stay_thin(table).items():
        lines.append(
            f"  STAYS THIN: {key}: its newest {count} runs recorded fewer than {MIN_REQUESTS} "
            f"requests of it, and {THIN_RUNS_LIMIT} in a row fail the unit tests: raise its "
            "weight or give its budget up, name it in BUDGETS_GIVEN_UP with the reason, and "
            "derive the table again (--offline)"
        )
    for key, entry in table["budgets"].items():
        if entry.get("missed_runs"):
            lines.append(
                f"  NOT RECORDED: {key}: run(s) {', '.join(entry['missed_runs'])} did not record "
                "it after an earlier run did; it keeps its budget, so a run without it fails"
            )
    for key, entry in table["waiting_for_runs"].items():
        lines.append(f"  {key}: no budget yet, {entry['runs_needed']} more runs needed")
    return lines


def main(
    argv: list[str] | None = None,
    gh: Callable[[list[str]], str] = _run_gh,
    clock: Callable[[timezone], datetime] = datetime.now,
) -> int:
    """The refresh command; `gh` and `clock` are replaceable for the tests."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--offline", action="store_true", help="derive from the store alone; call no gh"
    )
    parser.add_argument(
        "--store", type=Path, default=STORE_DIR, help="the runs' stats (<id>.csv and runs.json)"
    )
    parser.add_argument("--out", type=Path, default=BUDGET_FILE, help="where to write the table")
    parser.add_argument("--date", help="the derivation date (default: today, UTC)")
    args = parser.parse_args(argv)
    try:
        stored = read_store(args.store)
        added = []
        if not args.offline:
            newest = max((run for run, _, _ in stored), key=start_order, default=None)
            green, refused = list_green_runs(gh, newest)
            for line in refused:
                print(line)
            known = {run.id for run, _, _ in stored}
            live = live_artifacts(gh)
            missing = [run.id for run in green if run.id not in known and run.id not in live]
            if missing:
                print(
                    f"{len(missing)} green runs from {missing[-1]} to {missing[0]} have no live "
                    f"{STATS_ARTIFACT} artifact (none before #1305; GitHub deletes it after "
                    "30 days): not counted"
                )
            for run in green:
                if run.id in known or run.id not in live:
                    continue
                problem = run.artifact_problem(live[run.id])
                if problem:
                    print(f"{problem}: not counted")
                    continue
                artifact = live[run.id][0]
                data = fetch_stats(run.id, gh)
                run = replace(
                    run,
                    repository=REPOSITORY,
                    artifact_id=artifact.id,
                    artifact_digest=artifact.digest,
                    artifact_created_at=artifact.created_at,
                    csv_sha256=sha256_hex(data),
                )
                added.append((run, parse_stats_csv(data.decode("utf-8")), data))
        everything = stored + added
        derived_on = args.date or clock(timezone.utc).date().isoformat()
        table = derive([(run, rows) for run, rows, _ in everything], derived_on)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    before = _budgets_before(args.out)
    write_store(args.store, everything)
    args.out.write_text(dump_table(table))
    new_ids = sorted(run.id for run, _, _ in added)
    print(
        f"wrote {args.out}: {len(table['budgets'])} budgeted rows from "
        f"{len(table['runs'])} green runs ({len(added)} new"
        + (f": {', '.join(new_ids)})" if new_ids else ")")
    )
    for key, entry in table["budgets"].items():
        print(
            f"  {key}: worst p95 {entry['worst_ms']} ms (run {entry['worst_run']}), "
            f"budget {entry['budget_ms']} ms"
        )
    recorded = {key for _, rows, _ in everything for key in rows}
    for line in change_lines(before, table, recorded):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
