"""Summary of a `make everything` run: each phase, its tests, the load figures, the time.

Two modes, stdlib only, run as `python3 -I scripts/gate_summary.py ...` (never through
`uv run`, which syncs the environment before the gate's own `uv lock --check`):

- `run [--drain-seconds N] -- <command...>` runs the gate as one child process
  (`make everything-withsummary` runs `run -- $(SUBMAKE) everything`), passes every
  byte of its merged stdout and stderr through to stdout unchanged and in order,
  flushing each line, and parses the same lines as they pass. When the child exits it
  prints the summary after the gate's last line and exits with the child's status:
  the child's own exit code, or 128 plus N when the child died by signal N. The child
  gets the runner's environment and stdin unchanged. SIGINT and SIGTERM delivered to
  the runner are forwarded to the child, and the runner keeps passing output through
  until the child exits, so a trapped teardown still reaches the log. Once the child
  has exited, the runner waits at most `--drain-seconds` (default 30) for the rest of
  its output: a process the gate left behind that still holds the output pipe must
  not keep a finished gate from reporting.
- `summarize <log>` reads the log of a plain `make everything` (or
  `make everything-noload`) run and prints the same summary, with times shown as
  `not recorded`. The verdict comes from the log: passed when the closing
  `everything complete` header is in it; FAILED when a `make: ***` line or a `***`
  line for the gate target follows the last phase header; INTERRUPTED when such a
  line reads `Interrupt`, `Terminated`, or `Killed`; otherwise INCOMPLETE (the log
  ends inside a phase).

The summary only reports. In `run` mode the exit status is always the gate's: a
summary that cannot be built prints a one-line notice (its traceback goes to stderr),
and a phase with no results found is marked in the table, never turned into a failure.

Where results come from, phase by phase (the phase is the last header from
GATE_HEADERS seen before the line):

- pytest: each terminal summary line (`==== 1 failed, 365 passed, 7 skipped in
  648.00s (0:10:47) ====`), summed per phase; `error` and `errors` count as errors,
  and other kinds (`deselected`, `xfailed`, `xpassed`, anything new) are shown as
  notes. A `test session starts` line with no summary line after it in the phase is
  reported as a session with no result line. The `FAILED` and `ERROR` lines of a
  `short test summary info` block are kept (the failing phase shows the first ten).
- vitest: the `Tests  N failed | M passed | K skipped (T)` line.
- seeded e2e: the number of entries in the `exempt (seeded_skip_ok):` block and the
  count in the `HERD_E2E_REQUIRE_NO_SKIP=1: N test(s) skipped on a seeded stack:`
  line (both from tests/e2e/conftest.py).
- locust: after `Shutting down (exit code N)`, the `Aggregated` row of the request
  table and the `Aggregated` row of `Response time percentiles (approximated)`; the
  periodic tables printed during the run are ignored. The version, user count, and
  run time come from locust's own `Starting Locust`, `Ramping to N users`, and `Run
  time limit set to N seconds` log lines.
- the failing make target: the `make[N]: *** [Makefile:LINE: target] Error N` lines
  after the failing phase's header, innermost first, without the gate target itself.

Every reader reports "not found" rather than zero when its line is missing.

GATE_HEADERS is the one ordered list of the `=== ... ===` headers the `everything`
recipe echoes; tests/unit/test_gate_summary_wiring.py fails when it and the recipe
differ. A header that matches no entry at or after the current position (a sub-step
such as `Tearing down ephemeral gate stack`, or a pytest separator that happens to
read `=== ... ===`) starts nothing, so a sub-step is never named as the failed phase.

Limits: a pytest run under `-q` prints its summary line without the `=` separators,
and that form is not read (the phase then reads `no test results found`); a header
printed by anything other than the recipe's own `echo` is matched only if its text
equals a GATE_HEADERS entry at or after the current position.
"""

from __future__ import annotations

import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime

PYTEST = "pytest"
VITEST = "vitest"
SEEDED_E2E = "seeded-e2e"
LOCUST = "locust"


@dataclass(frozen=True)
class Header:
    """One `=== title ===` header of the `everything` recipe, in recipe order.

    `title` is spelled as in the Makefile; a `$(...)` make expression in it matches
    any text. A plain entry opens a summary row. An entry with `skips` opens the row
    it names with the status `skipped` (EVERYTHING_LOAD=0 prints it in place of the
    load phase's header). The entry with `end` is the closing banner of a green run.
    """

    title: str
    expects: tuple[str, ...] = ()
    load_label: str | None = None
    load_skip_prefix: str | None = None
    skips: str | None = None
    end: bool = False


LOAD_TITLE = "Load / stress tests"

GATE_HEADERS: tuple[Header, ...] = (
    Header("Checking uv.lock is in sync (fails instead of rewriting it)"),
    Header("Installing Python dependencies"),
    Header("Installing frontend dependencies"),
    Header("Checking Python formatting (fail on dirty)"),
    Header("Linting Python"),
    Header("Checking herd-common's declared dependencies import on their own"),
    Header("Linting frontend"),
    Header("Backend tests with coverage ($(words $(SERVICES)) services)", (PYTEST,)),
    Header("Live LDAP auth tests", (PYTEST,)),
    Header("Live OIDC auth tests", (PYTEST,)),
    Header("NOS lab dialect tests (real SR Linux and FRR, no stack)", (PYTEST,)),
    Header("Frontend tests with coverage", (VITEST,)),
    Header("Frontend tests in a non-UTC time zone", (VITEST,)),
    Header("Building frontend"),
    Header("Checking package-lock.json is in sync"),
    Header("Building Docker images"),
    Header("Checking the ai-orchestrator image matches uv.lock"),
    Header("Starting ephemeral stack for integration + e2e + load"),
    Header("Contract tests", (PYTEST,)),
    Header("Integration tests", (PYTEST,)),
    Header("E2E tests", (PYTEST,)),
    Header("LDAP-mode stack tests (gate auth switched to LDAP)", (PYTEST,)),
    Header(
        "OIDC-mode stack tests (gate auth switched to OIDC)",
        (PYTEST, LOCUST),
        load_label="OIDC sign-in load",
        # The sub-header _gate-oidc-stack-tests prints when OIDC_STACK_LOAD is 0.
        load_skip_prefix="Skipping the OIDC sign-in load",
    ),
    Header("Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres)", (PYTEST,)),
    Header("Seeding gate stack"),
    Header("E2E tests (seeded, no skips allowed)", (PYTEST, SEEDED_E2E)),
    Header(LOAD_TITLE, (LOCUST,), load_label="Load"),
    Header("Skipping load tests (EVERYTHING_LOAD=0)", skips=LOAD_TITLE),
    Header("Taking the stack off the AI mock (the stack left up uses .env's provider)"),
    Header("everything complete: gate stack left running and seeded at $(GATEWAY_URL)", end=True),
)

# The row for the gate's `gate-clean` prerequisite, which prints no header.
GATE_CLEAN_TITLE = "gate-clean (before the first phase)"
# The targets whose `***` line is the gate's own failure, not a failing step in it.
GATE_TARGETS = frozenset({"everything", "everything-noload", "everything-withsummary"})
FIRST_FAILURES_SHOWN = 10
DEFAULT_DRAIN_SECONDS = 30.0

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HEADER = re.compile(r"^=== (.+) ===$")
_PYTEST_SUMMARY = re.compile(
    r"^(?P<left>=+ )?(?P<body>.+?) in (?P<secs>\d+(?:\.\d+)?)s"
    r"(?: \(\d+:\d\d:\d\d\))?(?P<right> =+)?$"
)
_PYTEST_PART = re.compile(r"^(\d+) ([a-z][a-z ]*)$")
_PYTEST_SESSION_START = re.compile(r"^=+ test session starts =+$")
_PYTEST_SHORT_SUMMARY = re.compile(r"^=+ short test summary info =+$")
_PYTEST_FAILURE = re.compile(r"^(FAILED|ERROR) (.+)$")
_VITEST_TESTS = re.compile(r"^\s*Tests\s{2,}(?P<body>.+?) \((?P<total>\d+)\)\s*$")
_VITEST_PART = re.compile(r"^(\d+) ([a-z][a-z ]*)$")
_EXEMPT_BLOCK = "exempt (seeded_skip_ok):"
_NON_EXEMPT = re.compile(
    r"^HERD_E2E_REQUIRE_NO_SKIP=1: (\d+) test\(s\) skipped on a seeded stack:$"
)
_LOCUST_START = re.compile(r"Starting Locust (\S+)$")
_LOCUST_USERS = re.compile(r"Ramping to (\d+) users")
_LOCUST_RUN_TIME = re.compile(r"Run time limit set to (\d+) seconds")
_LOCUST_SHUTDOWN = re.compile(r"Shutting down \(exit code (\d+)\)")
_LOCUST_REQUESTS = re.compile(
    r"^\s+Aggregated\s+(?P<reqs>\d+)\s+(?P<fails>\d+)\((?P<pct>\d+(?:\.\d+)?)%\)\s+\|"
    r"\s+(?P<avg>\d+)\s+(?P<min>\d+)\s+(?P<max>\d+)\s+(?P<med>\d+)\s+\|"
    r"\s+(?P<rps>\d+(?:\.\d+)?)\s+(?P<fps>\d+(?:\.\d+)?)\s*$"
)
_LOCUST_PERCENTILE_HEADER = "Response time percentiles (approximated)"
_PERCENTILES = ("50", "66", "75", "80", "90", "95", "98", "99", "99.9", "99.99", "100")
_LOCUST_PERCENTILE_ROW = re.compile(
    r"^\s+Aggregated" + r"\s+(\d+)" * (len(_PERCENTILES) + 1) + r"\s*$"
)
_MAKE_ERROR = re.compile(
    r"^make(?:\[(?P<level>\d+)\])?: \*\*\* "
    r"\[(?P<file>[^\]]+?):(?P<line>\d+): (?P<target>[^\]]+)\] (?P<reason>.+)$"
)
_INTERRUPT_REASONS = ("Interrupt", "Terminated", "Killed")


def title_pattern(title: str) -> re.Pattern[str]:
    """A full-match pattern for a header title: literal text, with each `$(...)` or
    `${...}` make expression (nesting allowed) matching any non-empty text and `$$`
    matching one `$`."""
    parts: list[str] = []
    i = 0
    while i < len(title):
        if title.startswith("$$", i):
            parts.append(re.escape("$"))
            i += 2
        elif title.startswith(("$(", "${"), i):
            opener = title[i + 1]
            closer = ")" if opener == "(" else "}"
            depth, j = 0, i + 1
            while j < len(title):
                if title[j] == opener:
                    depth += 1
                elif title[j] == closer:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            parts.append(".+?")
            i = j + 1
        else:
            parts.append(re.escape(title[i]))
            i += 1
    return re.compile("".join(parts))


# --- What one phase printed -----------------------------------------------------------


@dataclass
class LocustRun:
    version: str
    users: int | None = None
    run_time_s: int | None = None
    exit_code: int | None = None
    requests: dict[str, str] | None = None
    percentiles: dict[str, int] | None = None
    awaiting_percentiles: bool = False


@dataclass
class MakeError:
    level: int | None
    file: str
    line: int
    target: str
    reason: str


@dataclass
class Row:
    """One summary row: a phase of the gate (or the gate-clean prerequisite)."""

    title: str
    expects: tuple[str, ...] = ()
    load_label: str | None = None
    load_skip_prefix: str | None = None
    seen_title: str | None = None
    started: bool = False
    started_at: float | None = None
    opened_as_skipped: bool = False
    pytest_counts: dict[str, int] = field(default_factory=dict)
    pytest_sessions: int = 0
    pytest_open_sessions: int = 0
    vitest_counts: dict[str, int] = field(default_factory=dict)
    vitest_runs: int = 0
    exempt: int | None = None
    non_exempt: int | None = None
    locust: list[LocustRun] = field(default_factory=list)
    load_skipped: bool = False
    make_errors: list[MakeError] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


class GateParser:
    """Reads the gate's output one line at a time and files each result under the
    phase it was printed in. `feed` takes the line and, in `run` mode, the monotonic
    time it arrived."""

    def __init__(self, headers: tuple[Header, ...] = GATE_HEADERS, started_at: float | None = None):
        self.headers = headers
        self.patterns = [title_pattern(h.title) for h in headers]
        self.rows: list[Row] = [Row(GATE_CLEAN_TITLE, started=True, started_at=started_at)]
        self._row_of_header: dict[int, int] = {}
        for index, header in enumerate(headers):
            if header.skips is None and not header.end:
                self._row_of_header[index] = len(self.rows)
                self.rows.append(
                    Row(
                        header.title,
                        header.expects,
                        header.load_label,
                        header.load_skip_prefix,
                    )
                )
        for index, header in enumerate(headers):
            if header.skips is not None:
                target = next(i for i, h in enumerate(headers) if h.title == header.skips)
                self._row_of_header[index] = self._row_of_header[target]
        self.current = 0
        self._position = 0
        self.end_seen = False
        self.ended_at: float | None = None
        self._in_short_summary = False
        self._in_exempt_block = False
        self._locust: LocustRun | None = None
        self._locust_final = False

    @property
    def row(self) -> Row:
        return self.rows[self.current]

    def feed(self, line: str, at: float | None = None) -> None:
        text = _ANSI.sub("", line.rstrip("\n").rstrip("\r"))
        if self._in_exempt_block:
            if text.startswith("  "):
                self.row.exempt = (self.row.exempt or 0) + 1
                return
            self._in_exempt_block = False
        header = _HEADER.match(text)
        if header and self._open_phase(header.group(1), at):
            return
        if (
            header
            and self.row.load_skip_prefix
            and header.group(1).startswith(self.row.load_skip_prefix)
        ):
            self.row.load_skipped = True
            return
        self._read_pytest(text)
        self._read_vitest(text)
        self._read_seeded(text)
        self._read_locust(text)
        error = _MAKE_ERROR.match(text)
        if error:
            self.row.make_errors.append(
                MakeError(
                    int(error["level"]) if error["level"] else None,
                    error["file"],
                    int(error["line"]),
                    error["target"],
                    error["reason"],
                )
            )

    def _open_phase(self, title: str, at: float | None) -> bool:
        for index in range(self._position, len(self.headers)):
            if self.patterns[index].fullmatch(title):
                break
        else:
            return False
        self._position = index + 1
        self._in_short_summary = False
        self._locust = None
        if self.headers[index].end:
            self.end_seen = True
            self.ended_at = at
            return True
        self.current = self._row_of_header[index]
        row = self.row
        row.started = True
        row.started_at = at
        row.opened_as_skipped = self.headers[index].skips is not None
        # A skip header opens the row it skips, which keeps its own title.
        row.seen_title = None if row.opened_as_skipped else title
        return True

    def _read_pytest(self, text: str) -> None:
        if _PYTEST_SESSION_START.match(text):
            self.row.pytest_open_sessions += 1
            return
        if _PYTEST_SHORT_SUMMARY.match(text):
            self._in_short_summary = True
            return
        counts = parse_pytest_summary(text)
        if counts is not None:
            row = self.row
            row.pytest_sessions += 1
            row.pytest_open_sessions = max(row.pytest_open_sessions - 1, 0)
            for kind, number in counts.items():
                row.pytest_counts[kind] = row.pytest_counts.get(kind, 0) + number
            self._in_short_summary = False
            return
        if self._in_short_summary:
            failure = _PYTEST_FAILURE.match(text)
            if failure:
                nodeid = failure.group(2).split(" - ", 1)[0]
                self.row.failures.append(f"{failure.group(1)} {nodeid}")

    def _read_vitest(self, text: str) -> None:
        counts = parse_vitest_tests_line(text)
        if counts is not None:
            row = self.row
            row.vitest_runs += 1
            for kind, number in counts.items():
                row.vitest_counts[kind] = row.vitest_counts.get(kind, 0) + number

    def _read_seeded(self, text: str) -> None:
        if text == _EXEMPT_BLOCK:
            self._in_exempt_block = True
            self.row.exempt = self.row.exempt or 0
            return
        non_exempt = _NON_EXEMPT.match(text)
        if non_exempt:
            self.row.non_exempt = (self.row.non_exempt or 0) + int(non_exempt.group(1))

    def _read_locust(self, text: str) -> None:
        start = _LOCUST_START.search(text)
        if start:
            self._locust = LocustRun(start.group(1))
            self._locust_final = False
            self.row.locust.append(self._locust)
            return
        run = self._locust
        if run is None:
            return
        if (users := _LOCUST_USERS.search(text)) and run.users is None:
            run.users = int(users.group(1))
        elif (limit := _LOCUST_RUN_TIME.search(text)) and run.run_time_s is None:
            run.run_time_s = int(limit.group(1))
        elif shutdown := _LOCUST_SHUTDOWN.search(text):
            run.exit_code = int(shutdown.group(1))
            self._locust_final = True
        elif self._locust_final:
            if run.requests is None:
                requests = _LOCUST_REQUESTS.match(text)
                if requests:
                    run.requests = requests.groupdict()
            elif text.strip() == _LOCUST_PERCENTILE_HEADER:
                run.awaiting_percentiles = True
            elif run.awaiting_percentiles and run.percentiles is None:
                row = _LOCUST_PERCENTILE_ROW.match(text)
                if row:
                    numbers = [int(n) for n in row.groups()]
                    run.percentiles = dict(zip((*_PERCENTILES, "reqs"), numbers, strict=True))
                    self._locust = None


def parse_pytest_summary(text: str) -> dict[str, int] | None:
    """The counts of one pytest terminal summary line, or None when the line is not
    one: `=` separators on both sides, then `N kind` parts joined by `, ` (or `no
    tests ran`), then ` in <seconds>s`."""
    match = _PYTEST_SUMMARY.match(text)
    if not match or bool(match["left"]) != bool(match["right"]) or not match["left"]:
        return None
    body = match["body"]
    if body == "no tests ran":
        return {}
    counts: dict[str, int] = {}
    for part in body.split(", "):
        piece = _PYTEST_PART.match(part)
        if not piece:
            return None
        kind = piece.group(2)
        kind = {"error": "errors", "warning": "warnings"}.get(kind, kind)
        counts[kind] = counts.get(kind, 0) + int(piece.group(1))
    return counts


def parse_vitest_tests_line(text: str) -> dict[str, int] | None:
    """The counts of vitest's summary `Tests` line, or None when the line is not one."""
    match = _VITEST_TESTS.match(text)
    if not match:
        return None
    counts: dict[str, int] = {}
    for part in match["body"].split(" | "):
        piece = _VITEST_PART.match(part.strip())
        if not piece:
            return None
        counts[piece.group(2)] = counts.get(piece.group(2), 0) + int(piece.group(1))
    return counts


# --- The verdict and the summary text -----------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """How the gate ended. In `run` mode `exit_status` is the child's status and
    `signal` the signal the runner received, if any; the times are monotonic seconds
    and UTC datetimes. In `summarize` mode all of them are None."""

    exit_status: int | None = None
    signal: int | None = None
    started_at: float | None = None
    ended_at: float | None = None
    wall_start: datetime | None = None
    wall_end: datetime | None = None


def _last_started(parser: GateParser) -> int:
    return parser.current


def verdict(parser: GateParser, outcome: Outcome) -> str:
    """`passed`, `FAILED`, `INTERRUPTED`, or `INCOMPLETE`."""
    if outcome.signal is not None:
        return "INTERRUPTED"
    if outcome.exit_status is not None:
        return "passed" if outcome.exit_status == 0 else "FAILED"
    if parser.end_seen:
        return "passed"
    gate_errors = [e for e in parser.row.make_errors if e.target in GATE_TARGETS or e.level is None]
    if any(e.reason.startswith(_INTERRUPT_REASONS) for e in gate_errors):
        return "INTERRUPTED"
    if gate_errors:
        return "FAILED"
    return "INCOMPLETE"


def _hms(seconds: float) -> str:
    whole = max(int(round(seconds)), 0)
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def _status(index: int, row: Row, parser: GateParser, result: str) -> str:
    last = _last_started(parser)
    if not row.started:
        return "not run"
    if index < last or (result == "passed" and index == last):
        return "skipped" if row.opened_as_skipped else "ok"
    return {"FAILED": "FAILED", "INTERRUPTED": "INTERRUPTED", "INCOMPLETE": "incomplete"}.get(
        result, "ok"
    )


def _row_times(parser: GateParser, outcome: Outcome) -> list[str]:
    started = [(row.started_at, i) for i, row in enumerate(parser.rows) if row.started]
    if outcome.ended_at is None or any(at is None for at, _ in started):
        return ["not recorded" if row.started else "" for row in parser.rows]
    started.sort()
    times = [""] * len(parser.rows)
    for position, (at, index) in enumerate(started):
        end = started[position + 1][0] if position + 1 < len(started) else outcome.ended_at
        if position + 1 == len(started) and parser.end_seen and parser.ended_at is not None:
            # The last phase ends at the closing banner, not at the process exit.
            end = parser.ended_at
        times[index] = _hms(end - at)
    return times


_COUNT_KINDS = ("passed", "failed", "errors", "skipped")


def _counts(row: Row, status: str) -> tuple[list[str] | None, list[str]]:
    """(the four count cells, or None for "not found"; the notes) for one row."""
    notes: list[str] = []
    if not row.started or not (set(row.expects) & {PYTEST, VITEST}):
        return [""] * 4, notes
    totals: dict[str, int] = {}
    found = False
    if PYTEST in row.expects and row.pytest_sessions:
        found = True
        for kind, number in row.pytest_counts.items():
            totals[kind] = totals.get(kind, 0) + number
        if row.pytest_sessions > 1:
            notes.append(f"{row.pytest_sessions} pytest sessions")
    if VITEST in row.expects and row.vitest_runs:
        found = True
        for kind, number in row.vitest_counts.items():
            totals[kind] = totals.get(kind, 0) + number
    if row.pytest_open_sessions:
        notes.append(f"{row.pytest_open_sessions} pytest session(s) with no result line")
    if not found:
        notes.insert(
            0, "no test results found" if status in ("ok", "skipped") else "counts not found"
        )
        return None, notes
    for kind, number in totals.items():
        if kind not in _COUNT_KINDS:
            notes.append(f"{number} {kind}")
    if SEEDED_E2E in row.expects:
        if row.exempt is not None:
            notes.append(f"{row.exempt} exempt (seeded_skip_ok)")
        if row.non_exempt is not None:
            notes.append(f"{row.non_exempt} non-exempt skip(s)")
    return [str(totals.get(kind, 0)) for kind in _COUNT_KINDS], notes


def _load_line(row: Row, status: str) -> str:
    label = row.load_label
    if status == "not run":
        return f"{label}: not run"
    if status == "skipped" or row.load_skipped:
        return f"{label}: skipped"
    if not row.locust:
        return f"{label}: load figures not found"
    run = row.locust[-1]
    if run.requests is None:
        return f"{label}: load figures not found (locust {run.version})"
    shape = [f"locust {run.version}"]
    if run.users is not None:
        shape.append(f"{run.users} users")
    if run.run_time_s is not None:
        shape.append(f"{run.run_time_s} s")
    req = run.requests
    text = (
        f"{label} ({', '.join(shape)}): {req['reqs']} requests, {req['fails']} failures "
        f"({req['pct']}%), {req['rps']} req/s; "
    )
    if run.percentiles is None:
        text += "percentiles not found"
    else:
        p = run.percentiles
        text += f"median {p['50']} ms, p95 {p['95']} ms, p99 {p['99']} ms, max {p['100']} ms"
    if run.exit_code:
        text += f" (locust exit code {run.exit_code})"
    return text


def _failure_chain(row: Row) -> str | None:
    steps = [e for e in row.make_errors if e.target not in GATE_TARGETS]
    if not steps:
        return None
    described = [f"{e.target} ({e.file}:{e.line}, {e.reason})" for e in steps]
    return "Failing target: " + ", called from ".join(described)


def render(parser: GateParser, outcome: Outcome) -> str:
    """The summary block, ending in a newline."""
    result = verdict(parser, outcome)
    last = parser.rows[_last_started(parser)]
    last_name = last.seen_title or last.title
    recorded = outcome.started_at is not None and outcome.ended_at is not None
    total = _hms(outcome.ended_at - outcome.started_at) if recorded else None
    after = f" after {total}" if total else ""
    status_note = (
        f" (exit {outcome.exit_status})"
        if outcome.exit_status is not None
        else " (summarized from a log; times and exit status not recorded)"
    )
    if result == "passed":
        head = f"everything passed{' in ' + total if total else ''}{status_note}"
    elif result == "FAILED":
        head = f'everything FAILED in "{last_name}"{after}{status_note}'
    elif result == "INTERRUPTED":
        what = f" (signal {outcome.signal})" if outcome.signal is not None else ""
        head = f'everything INTERRUPTED{what} during "{last_name}"{after}{status_note}'
    else:
        head = f'everything INCOMPLETE: the log ends during "{last_name}"{status_note}'
    lines = ["", f"=== Gate summary: {head} ==="]
    if result in ("FAILED", "INTERRUPTED"):
        chain = _failure_chain(last)
        if chain:
            lines.append(chain)
        if last.failures:
            lines.append("First failures:")
            lines.extend(f"  {f}" for f in last.failures[:FIRST_FAILURES_SHOWN])
            if len(last.failures) > FIRST_FAILURES_SHOWN:
                lines.append(f"  ... and {len(last.failures) - FIRST_FAILURES_SHOWN} more")
    lines.append("")

    times = _row_times(parser, outcome)
    table = [("Phase", "Status", "Time", "Passed", "Failed", "Errors", "Skipped", "Notes")]
    statuses = []
    totals = dict.fromkeys(_COUNT_KINDS, 0)
    missing = 0
    for index, row in enumerate(parser.rows):
        status = _status(index, row, parser, result)
        statuses.append(status)
        cells, notes = _counts(row, status)
        if cells is None:
            missing += 1
            cells = ["not found", "", "", ""]
        else:
            for kind, cell in zip(_COUNT_KINDS, cells, strict=True):
                totals[kind] += int(cell) if cell else 0
        table.append((row.seen_title or row.title, status, times[index], *cells, "; ".join(notes)))
    widths = [max(len(r[c]) for r in table) for c in range(7)]
    for r in table:
        left = [r[0].ljust(widths[0]), r[1].ljust(widths[1]), r[2].rjust(widths[2])]
        nums = [r[c].rjust(widths[c]) for c in range(3, 7)]
        lines.append("  ".join([*left, *nums, r[7]]).rstrip())
    lines.append("")

    for index, row in enumerate(parser.rows):
        if row.load_label:
            lines.append(_load_line(row, statuses[index]))
    sessions = sum(r.pytest_sessions for r in parser.rows)
    vitest_runs = sum(r.vitest_runs for r in parser.rows)
    executions = (
        f"Test executions: {totals['passed']} passed, {totals['failed']} failed, "
        f"{totals['errors']} errors, {totals['skipped']} skipped across {sessions} pytest "
        f"sessions and {vitest_runs} vitest runs"
    )
    if missing:
        executions += f" (no counts for {missing} phase(s) that run tests)"
    lines.append(executions)
    if recorded and outcome.wall_start and outcome.wall_end:
        fmt = "%Y-%m-%d %H:%M:%S UTC"
        lines.append(
            f"Started {outcome.wall_start.strftime(fmt)}, ended {outcome.wall_end.strftime(fmt)}, "
            f"total {total}"
        )
    else:
        lines.append("Start, end, and total time: not recorded (summarized from a log)")
    return "\n".join(lines) + "\n"


# --- The two modes ----------------------------------------------------------------


def summarize(path: str, out) -> int:
    parser = GateParser()
    with open(path, "rb") as log:
        for raw in log:
            parser.feed(raw.decode("utf-8", errors="replace"))
    out.write(render(parser, Outcome()))
    return 0


def run(
    command: list[str],
    *,
    out=None,
    clock=time.monotonic,
    wall=lambda: datetime.now(UTC),
    drain_seconds: float = DEFAULT_DRAIN_SECONDS,
) -> int:
    """Run the gate, pass its output through, print the summary, and return the
    gate's exit status (128 plus N when it died by signal N)."""
    out = out if out is not None else sys.stdout.buffer
    received: list[int] = []
    child: list[subprocess.Popen] = []

    def forward(signum, _frame):
        received.append(signum)
        if child:
            try:
                child[0].send_signal(signum)
            except ProcessLookupError:
                pass

    previous = {s: signal.signal(s, forward) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        started_at, wall_start = clock(), wall()
        try:
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as error:
            print(f"gate_summary: could not start {command!r}: {error}", file=sys.stderr)
            return 126 if isinstance(error, PermissionError) else 127
        child.append(proc)
        # A signal that arrived before the child existed is passed on now.
        for signum in list(received):
            try:
                proc.send_signal(signum)
            except ProcessLookupError:
                pass
        parser = GateParser(started_at=started_at)
        lock = threading.Lock()
        state = {"stop": False, "write_failed": False, "parse_error": None}

        def pump() -> None:
            for raw in iter(proc.stdout.readline, b""):
                with lock:
                    if state["stop"]:
                        return
                    if not state["write_failed"]:
                        try:
                            out.write(raw)
                            out.flush()
                        except OSError:
                            state["write_failed"] = True
                    if state["parse_error"] is None:
                        try:
                            parser.feed(raw.decode("utf-8", errors="replace"), clock())
                        except Exception as error:  # the summary must never stop the passthrough
                            state["parse_error"] = error

        reader = threading.Thread(target=pump, name="gate-output", daemon=True)
        reader.start()
        returncode = proc.wait()
        ended_at, wall_end = clock(), wall()
        reader.join(drain_seconds)
        status = returncode if returncode >= 0 else 128 - returncode
        with lock:
            state["stop"] = True
            try:
                notice = ""
                if reader.is_alive():
                    notice = (
                        f"\n(gate output still open {drain_seconds:g} s after the gate exited; "
                        "the summary does not wait for it)\n"
                    )
                if state["parse_error"] is not None:
                    raise state["parse_error"]
                outcome = Outcome(
                    exit_status=status,
                    signal=received[0] if received else None,
                    started_at=started_at,
                    ended_at=ended_at,
                    wall_start=wall_start,
                    wall_end=wall_end,
                )
                text = notice + render(parser, outcome)
                out.write(text.encode())
            except Exception as error:
                notice = (
                    f"\n=== Gate summary could not be built ({type(error).__name__}); "
                    f"the gate's exit status {status} stands ===\n"
                )
                traceback.print_exception(error, file=sys.stderr)
                try:
                    out.write(notice.encode())
                except OSError:
                    pass
            try:
                out.flush()
            except OSError:
                pass
        return status
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


USAGE = (
    "usage: gate_summary.py run [--drain-seconds N] -- <command...>\n"
    "       gate_summary.py summarize <log>\n"
)


def main(argv: list[str]) -> int:
    if argv[:1] == ["run"]:
        rest = argv[1:]
        drain = DEFAULT_DRAIN_SECONDS
        if rest[:1] == ["--drain-seconds"] and len(rest) > 1:
            try:
                drain = float(rest[1])
            except ValueError:
                sys.stderr.write(USAGE)
                return 2
            rest = rest[2:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if not rest:
            sys.stderr.write(USAGE)
            return 2
        return run(rest, drain_seconds=drain)
    if argv[:1] == ["summarize"] and len(argv) == 2:
        try:
            return summarize(argv[1], sys.stdout)
        except OSError as error:
            print(f"gate_summary: cannot read {argv[1]}: {error}", file=sys.stderr)
            return 1
    sys.stderr.write(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
