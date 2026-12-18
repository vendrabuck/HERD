"""Summary of a `make everything` run: each phase, its tests, the load figures, the time.

Two modes, stdlib only, run as `python3 -I scripts/gate_summary.py ...` (never through
`uv run`, which syncs the environment before the gate's own `uv lock --check`). It
needs Python 3.10 or newer (`zip(..., strict=True)` and the one-argument
`traceback.format_exception`); the Makefile runs the host's `python3`.

- `run [--drain-seconds N] -- <command...>` runs the gate as one child process
  (`make everything-withsummary` runs `run -- $(SUBMAKE) everything`) in a new
  session of its own, so it leads its own process group. It passes every byte of the
  child's merged stdout and stderr through to its own stdout unchanged and in order,
  as each chunk arrives (a partial line is not held back), and splits the same bytes
  into lines for the parser. When the child exits it prints the summary after the
  gate's last byte and exits with the child's status: the child's own exit code, or
  128 plus N when the child died by signal N. The child gets the runner's
  environment and stdin unchanged.

  Signals: SIGINT, SIGTERM, and SIGQUIT delivered to the runner are sent on to the
  gate's whole process group (`os.killpg`), and SIGHUP is sent on as SIGTERM. The
  stack line traps HUP as it traps INT and TERM (issue #1999), so a SIGHUP sent on
  as itself would tear the stack down too; sent as SIGTERM, a SIGTERM that follows
  it is a repeat (below) and cannot cut short the teardown the hangup started. So
  every process of the gate gets the signal at once; on SIGINT or SIGTERM the stack
  line's trap tears the gate stack down, and SIGQUIT, which it does not trap, ends
  the gate with no teardown (under dash, make's /bin/sh on Ubuntu), as it ends a
  plain `make everything` when Ctrl-\\ sends it to the terminal's foreground group.
  The runner keeps passing output through until the child exits. Each signal is sent
  on once: a repeat of a signal already sent (a group signal reaches the runner
  directly and again through the outer make, which passes SIGTERM to its children)
  is not sent again, so it cannot interrupt the teardown the first one started; a different
  signal is sent on, so a SIGTERM after a SIGINT cuts short the teardown the SIGINT
  started (the stack line's trap, run for the SIGTERM, and then its EXIT trap run it
  again). A signal that arrives after the child exited is not sent on. The summary
  names the first signal the runner received and sent on (or, when it sent none, the
  signal that killed the gate).

  The gate runs in a session of its own, not only a process group, because a
  background process group on the user's terminal is stopped by SIGTTOU when it
  changes the terminal's modes (locust's headless run does, when its stdin is a
  terminal); a terminal that is not the gate's controlling terminal stops nothing. A
  Ctrl-C in the terminal reaches the runner (and the outer make), never the gate
  directly, and the runner sends it on. A SIGKILL to the runner cannot be sent on:
  the outer make (under `make everything-withsummary`) exits at once, while the
  gate keeps running in its own session with nobody reading its output, until its
  next process to write fails or dies at that write (a shell or make dies of
  SIGPIPE; Python, pytest among it, ignores SIGPIPE and fails with an EPIPE error).
  No teardown completes, and the gate stack is left up.

  Once the child has exited, the runner waits at most `--drain-seconds` (default
  30) for the rest of its output: a process the gate left behind that still holds
  the output pipe must not keep a finished gate from reporting.

  The exit status is the gate's whatever happens to the runner's own output: a
  closed stdout or stderr, or a full disk, loses that output but changes no status.
- `summarize <log>` reads the log of a plain `make everything` (or
  `make everything-noload`) run and prints the same summary, with times shown as
  `not recorded`. It exits 0, or 1 when the log cannot be read or the summary cannot
  be written. The verdict comes from the log: passed when the closing `everything
  complete` header is in it; INTERRUPTED (with the signal named) when the LAST of the
  `***` lines of the gate target and the top-level `make: ***` lines after the last
  phase header reads `Hangup`, `Interrupt`, `Quit`, `Killed`, or `Terminated` (each
  also with ` (core dumped)` after it), or `Error 129`, `Error 130`, `Error 131`,
  `Error 137`, or `Error 143` (128 plus the signal); FAILED when it reads anything
  else; otherwise INCOMPLETE (the log ends inside a phase). A signal does not always
  leave a signal on that line: when it reaches a make while that make waits for a
  child, GNU make can find the child already reaped, print `make[N]: *** wait: No
  child processes.  Stop.`, and stop with status 2, so the makes above it report
  `Error 2`; when the gate's own make is the one, it prints no line for the gate at
  all. Such a summary stays FAILED, or INCOMPLETE when no line of the gate's is left,
  since no line of the gate's own make names a signal. It adds MAKE_LOST_CHILD_NOTE,
  a line (after the head, the failing target, and the first failures) saying that
  make printed that line and that the gate was probably interrupted, when the phase
  holds make's line outside pytest's captured output and the gate's exit line (the
  last gate-level line but the wrapper's) reads `Error <n>` or is not there at all
  (the log of a plain run then ends with no such line, and a wrapper log's only one
  is the outer make's). Its limit: the line is make's text, not proof of a signal, so
  a phase whose own tool printed it outside captured output gets the note too when
  that phase then failed with `Error <n>`, or when the log ends inside that phase (a
  gate still running, or killed by SIGKILL, say). In `run` mode a signal the runner
  sent on makes the summary INTERRUPTED whatever status the gate ended with. In the
  log of `make everything-withsummary`, the outer make's `everything-withsummary` line,
  printed after the summary with the runner's exit status, is not one of those
  lines (a log in which it is the only one reads FAILED). A log that holds more than
  one run (a second run appended with `>>`) is summarized for its LAST run, which
  the summary says: a header equal to the first phase's, seen after the first
  phase, starts the parse over.

The summary only reports. In `run` mode the exit status is always the gate's: a
summary that cannot be built prints a one-line notice (its traceback goes to stderr),
and a phase with no results found is marked in the table, never turned into a failure.

Where results come from, phase by phase (the phase is the last header from
GATE_HEADERS seen before the line). Test results are read only in a phase that
expects them: pytest lines in a phase marked pytest, vitest lines in a phase marked
vitest; the totals line is the sum of the rows.

- pytest: each terminal summary line, in either of pytest's two forms: with `=`
  separators (`==== 1 failed, 365 passed, 7 skipped in 648.00s (0:10:47) ====`,
  any kind of count accepted) or, from a `-q` run, without them (`5 passed in
  0.10s`), which is read only when every comma-separated part is `<number> <kind>`
  for a kind in _PYTEST_QUIET_KINDS (passed, failed, error, errors, skipped,
  deselected, xfailed, xpassed, warning, warnings, and pytest-rerunfailures' rerun)
  and the line ends in ` in <duration>`. Each such line is one session's result. A
  line of that `-q` shape refused only for an unlisted kind (pytest-subtests' `2
  subtests passed`, say) is noted on its phase as a result line not read. `error`
  and `errors` count as errors; other kinds (`deselected`, `xfailed`, `xpassed`,
  anything new) are shown as notes. A `test session starts` line with no result
  line after it in the phase is reported as a session with no result line. The
  `FAILED` and `ERROR` lines of a `short test summary info` block are kept (the
  failing phase shows the first ten).

  Captured output: pytest's FAILURES, ERRORS, XFAILURES, PASSES, and XPASSES
  sections show the tests' captured output, so nothing in them is read: no result
  line, no `FAILED` line, no phase header, nothing else the summary looks for. A
  section runs to the next `short test summary info`, `warnings summary`, or `tests
  coverage` header, or to a make error line (make prints one only after the step
  has exited), whichever comes first outside a pytest session nested in the
  output. A nested session runs from its `test session starts` to its own result
  line, nested to any depth; a `-q` session prints no `test session starts`, so its
  report is taken as nested from a captured-section header that is not later in
  pytest's order (ERRORS, FAILURES, XFAILURES, PASSES, XPASSES; each at most once
  per session) than the current section's, to its result line.
- vitest: the `Tests  N failed | M passed | K skipped (T)` line.
- seeded e2e: the number of entries in the `exempt (seeded_skip_ok):` block and the
  count in the `HERD_E2E_REQUIRE_NO_SKIP=1: N test(s) skipped on a seeded stack:`
  line (both from tests/e2e/conftest.py), each summed over the phase.
- locust: after `Shutting down (exit code N)`, the `Aggregated` row of the request
  table (requests, failures, req/s, and the max response time) and the `Aggregated`
  row of `Response time percentiles (approximated)` (median, p95, p99); the periodic
  tables printed during the run are ignored. The version, user count, and run time
  come from locust's own `Starting Locust`, the first `Ramping to N users`, and `Run
  time limit set to N seconds` log lines. The p95 budget summary is the text after
  `p95 budgets: ` on the last such line the locustfile logged before `Shutting down`
  (issue #1305; only `make test-load` judges budgets, so the OIDC sign-in load has
  none) and is shown after the load figures.
- the failing make target: the `make[N]: *** [Makefile:LINE: target] Error N` lines
  after the failing phase's header, innermost first, without the gate target itself.
  The chain is the first such line and each line after it whose level is one less
  (its caller); a later line that does not continue the chain (the trap's teardown
  failing too) is listed separately as having failed afterwards. When the gate
  target's own line is there (not the wrapper's), a line at its level or above it is
  not read as a step: make prints a step's line one level or more below the make
  that ran it. When the only such line is the gate target's own, a recipe line of
  the gate itself failed, and that line is named.

ANSI colour codes are removed before any line is read. Every reader reports "not
found" rather than zero when its line is missing.

GATE_HEADERS is the one ordered list of the `=== ... ===` headers the `everything`
recipe echoes; tests/unit/test_gate_summary_wiring.py fails when it and the recipe
differ. A header that matches no entry at or after the current position (a sub-step
such as `Tearing down ephemeral gate stack`, or a pytest separator that happens to
read `=== ... ===`) starts nothing, so a sub-step is never named as the failed phase.

Limits: a header printed by anything other than the recipe's own `echo` outside
captured output is matched only if its text equals a GATE_HEADERS entry at or after
the current position; a pytest summary line printed by a test run with capturing off
(`-s`) counts. Captured output that no closing header follows hides every line after
it up to the next make error line outside a nested session: the session's own
result line after a captured section of a session run with `-rN` (no short test
summary), so that session reads as having no result line and every later pytest
session of that phase is neither counted nor noted, and, in a log cut inside
captured output and appended to, the appended run. A nested session cut off before
its result line takes the outer session's result line as its own, and the outer
session reads as having no result line. A `-q` session whose report starts with a
section header later in pytest's order than the current one (FAILURES inside the
outer ERRORS section) is not taken as nested: its `short test summary info` header
ends the section, and its `FAILED` lines and result line are read as the outer
session's. A make error line printed inside captured output, outside a nested
session, ends the section there and is read as make's: a gate-level one decides the
verdict only when no later gate-level line but the wrapper's follows it; one at or
above the level of the gate target's own line, when that line is there, is not read
as a step; a deeper one is named as the failing target, ahead of the real step,
which is then listed as having failed afterwards. An appended run whose gate-clean
step fails before the first header is folded into the run before it.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone

PYTEST = "pytest"
VITEST = "vitest"
SEEDED_E2E = "seeded-e2e"
LOCUST = "locust"


@dataclass(frozen=True)
class Header:
    """One `=== title ===` header of the `everything` recipe, in recipe order.

    `title` is spelled as in the Makefile; a `$(...)` or `${...}` make expression in
    it matches any text (the wiring guard refuses a title the shell would expand).
    A plain entry opens a summary row. An entry with `skips` opens the row it names
    with the status `skipped` (EVERYTHING_LOAD=0 prints it in place of the load
    phase's header). The entry with `end` is the closing banner of a green run.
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
    Header("E2E tests (unseeded, empty_stack only)", (PYTEST,)),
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
    Header(
        "Draining purpose classification on the AI mock (each suggestion it makes is dismissed)"
    ),
    Header("Checking no ended reservation waits for purpose classification (still on the AI mock)"),
    Header("Taking the stack off the AI mock (the stack left up uses .env's provider)"),
    Header("Reporting what .env's provider may still classify (a reading, never fails the gate)"),
    Header(
        "everything complete: gate stack left running and seeded at $(GATEWAY_URL_TO_OPEN)",
        end=True,
    ),
)

# The row for the gate's `gate-clean` prerequisite, which prints no header.
GATE_CLEAN_TITLE = "gate-clean (before the first phase)"
# The wrapper's target. In the log of `make everything-withsummary` its outer make
# prints its `***` line after the summary, with the runner's exit status, which on a
# SIGQUIT or on a signal that follows another differs from how the gate's line reads.
WRAPPER_TARGET = "everything-withsummary"
# The targets whose `***` line is the gate's own failure, not a failing step in it.
GATE_TARGETS = frozenset({"everything", "everything-noload", WRAPPER_TARGET})
FIRST_FAILURES_SHOWN = 10
DEFAULT_DRAIN_SECONDS = 30.0
FORWARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# A hangup is sent on as SIGTERM. The gate's stack line traps HUP as it traps INT and
# TERM (issue #1999; before that a SIGHUP killed its shell with no teardown), so either
# would tear the stack down; as SIGTERM, a SIGTERM that follows the hangup is a repeat
# of a signal already sent, is not sent on, and cannot cut short the teardown the
# hangup started.
SENT_AS = {signal.SIGHUP: signal.SIGTERM}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HEADER = re.compile(r"^=== (.+) ===$")
_PYTEST_SUMMARY = re.compile(
    r"^(?P<left>=+ )?(?P<body>.+?) in (?P<secs>\d+(?:\.\d+)?)s"
    r"(?: \(\d+:\d\d:\d\d\))?(?P<right> =+)?$"
)
_PYTEST_PART = re.compile(r"^(\d+) ([a-z][a-z ]*)$")
# The kinds a `-q` summary line (no `=` separators) may hold; anything else is not one.
_PYTEST_QUIET_KINDS = frozenset(
    {
        "passed",
        "failed",
        "error",
        "errors",
        "skipped",
        "deselected",
        "xfailed",
        "xpassed",
        "warning",
        "warnings",
        "rerun",
    }
)
_PYTEST_SESSION_START = re.compile(r"^=+ test session starts =+$")
_PYTEST_SHORT_SUMMARY = re.compile(r"^=+ short test summary info =+$")
# pytest's sections that show a test's captured output, in the order one session
# prints them (each at most once), and the headers that end them.
_CAPTURED_SECTIONS = ("ERRORS", "FAILURES", "XFAILURES", "PASSES", "XPASSES")
_PYTEST_CAPTURED_SECTION = re.compile(r"^=+ (ERRORS|FAILURES|XFAILURES|PASSES|XPASSES) =+$")
_PYTEST_SECTION_END = re.compile(
    r"^=+ (?:short test summary info|warnings summary|tests coverage) =+$"
)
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
_LOCUST_BUDGETS = re.compile(r"p95 budgets: (\d+ budgeted, .+)$")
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
# How make reports a recipe killed by a signal: the signal's own text when make saw
# the signal kill its child (followed by ` (core dumped)` when the kernel says so),
# `Error 128+N` when a shell died of it after a trap ran.
_SIGNAL_REASONS = {"Hangup": 1, "Interrupt": 2, "Quit": 3, "Killed": 9, "Terminated": 15}
_SIGNAL_STATUSES = {
    "Error 129": 1,
    "Error 130": 2,
    "Error 131": 3,
    "Error 137": 9,
    "Error 143": 15,
}
_CORE_DUMPED = " (core dumped)"
# What GNU make (4.3 at least) prints, at any make level, when a signal reaches it while
# it waits for a child and the wait finds the child already reaped: it stops with
# status 2 instead of dying by the signal, so the lines above it read `Error 2`, not
# a signal, and a gate's own make that ends so prints no line for the gate. A summary
# that reads FAILED or INCOMPLETE says so in MAKE_LOST_CHILD_NOTE.
_MAKE_LOST_CHILD = re.compile(r"^make(?:\[\d+\])?: \*\*\* wait: No child processes\.  Stop\.$")
_ERROR_STATUS = re.compile(r"^Error \d+$")
MAKE_LOST_CHILD_NOTE = (
    "Note: make printed `*** wait: No child processes.  Stop.`, which GNU make prints "
    "when a signal reaches it while it waits for a child, so the gate was probably "
    "interrupted; no line of the gate's own make names a signal."
)


def title_pattern(title: str) -> re.Pattern[str]:
    """A full-match pattern for a header title: literal text, with each `$(...)` or
    `${...}` make expression (nesting allowed) matching any non-empty text."""
    parts: list[str] = []
    i = 0
    while i < len(title):
        if title.startswith(("$(", "${"), i):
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


def signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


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
    budgets: str | None = None


@dataclass
class MakeError:
    level: int | None
    file: str
    line: int
    target: str
    reason: str

    def describe(self) -> str:
        return f"{self.target} ({self.file}:{self.line}, {self.reason})"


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
    pytest_session_open: bool = False
    pytest_no_result: int = 0
    pytest_unread: int = 0
    vitest_counts: dict[str, int] = field(default_factory=dict)
    vitest_runs: int = 0
    exempt: int | None = None
    non_exempt: int | None = None
    locust: list[LocustRun] = field(default_factory=list)
    load_skipped: bool = False
    make_errors: list[MakeError] = field(default_factory=list)
    lost_child: bool = False
    failures: list[str] = field(default_factory=list)

    @property
    def sessions_without_result(self) -> int:
        return self.pytest_no_result + int(self.pytest_session_open)


class GateParser:
    """Reads the gate's output one line at a time and files each result under the
    phase it was printed in. `feed` takes the line and, in `run` mode, the monotonic
    time it arrived."""

    def __init__(self, headers: tuple[Header, ...] = GATE_HEADERS, started_at: float | None = None):
        self.headers = headers
        self.patterns = [title_pattern(h.title) for h in headers]
        self.runs = 1
        self._reset(started_at)

    def _reset(self, started_at: float | None) -> None:
        headers = self.headers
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
        self._in_captured = False
        # How many pytest sessions printed inside captured output are still open, and
        # the place in _CAPTURED_SECTIONS of the captured section being read.
        self._nested = 0
        self._section = 0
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
        if self._in_captured and self._swallow_captured(text):
            return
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
        if VITEST in self.row.expects:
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
        elif _MAKE_LOST_CHILD.match(text):
            self.row.lost_child = True

    def _open_phase(self, title: str, at: float | None) -> bool:
        if self._position > 0 and self.patterns[0].fullmatch(title):
            # The first phase again: a second run appended to the same log.
            self.runs += 1
            self._reset(None)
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

    def _swallow_captured(self, text: str) -> bool:
        """Inside a captured-output section: whether the line is that output (True),
        or ends the section and is read as usual (False). A pytest session printed
        in the output, from its `test session starts` to its own result line, is
        output whatever it holds, nested to any depth; so is a `-q` session's report
        (it prints no `test session starts`), from a captured section header that is
        not later in pytest's order than the current section, to its result line.
        Outside such a session the section ends at a header that ends it, or at a
        make error line."""
        if self._nested:
            if _PYTEST_SESSION_START.match(text):
                self._nested += 1
            elif parse_pytest_summary(text) is not None:
                self._nested -= 1
            return True
        if _PYTEST_SESSION_START.match(text):
            self._nested = 1
            return True
        section = _PYTEST_CAPTURED_SECTION.match(text)
        if section:
            order = _CAPTURED_SECTIONS.index(section.group(1))
            if order <= self._section:
                self._nested = 1
            self._section = max(self._section, order)
            return True
        if _MAKE_ERROR.match(text):
            self._in_captured = False
            return False
        return not _PYTEST_SECTION_END.match(text)

    def _read_pytest(self, text: str) -> None:
        row = self.row
        if _PYTEST_SESSION_START.match(text):
            row.pytest_no_result += int(row.pytest_session_open)
            row.pytest_session_open = True
            self._in_short_summary = False
            return
        section = _PYTEST_CAPTURED_SECTION.match(text)
        if section:
            self._in_captured = True
            self._section = _CAPTURED_SECTIONS.index(section.group(1))
            self._in_short_summary = False
            return
        if _PYTEST_SECTION_END.match(text):
            self._in_captured = False
            self._in_short_summary = bool(_PYTEST_SHORT_SUMMARY.match(text))
            return
        counts = parse_pytest_summary(text)
        if counts is not None:
            if PYTEST in row.expects:
                row.pytest_sessions += 1
                row.pytest_session_open = False
                for kind, number in counts.items():
                    row.pytest_counts[kind] = row.pytest_counts.get(kind, 0) + number
            self._in_short_summary = False
            return
        if PYTEST in row.expects and quiet_line_refused(text):
            row.pytest_unread += 1
            return
        if self._in_short_summary:
            failure = _PYTEST_FAILURE.match(text)
            if failure:
                nodeid = failure.group(2).split(" - ", 1)[0]
                row.failures.append(f"{failure.group(1)} {nodeid}")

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
        elif not self._locust_final and (budgets := _LOCUST_BUDGETS.search(text)):
            run.budgets = budgets.group(1).strip()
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
    one. Either form: `=` separators on both sides around `N kind` parts joined by
    `, ` (or `no tests ran`) and ` in <seconds>s`; or the `-q` form with no
    separators, where every part must name a kind pytest prints."""
    match = _PYTEST_SUMMARY.match(text)
    if not match or bool(match["left"]) != bool(match["right"]):
        return None
    quiet = not match["left"]
    body = match["body"]
    if body == "no tests ran":
        return {}
    counts: dict[str, int] = {}
    for part in body.split(", "):
        piece = _PYTEST_PART.match(part)
        if not piece or (quiet and piece.group(2) not in _PYTEST_QUIET_KINDS):
            return None
        kind = piece.group(2)
        kind = {"error": "errors", "warning": "warnings"}.get(kind, kind)
        counts[kind] = counts.get(kind, 0) + int(piece.group(1))
    return counts


def quiet_line_refused(text: str) -> bool:
    """Whether a line has the `-q` result line's shape (no `=` separators, every part
    `<number> <kind>`, ending in ` in <seconds>s`) but was refused for a kind that is
    not in _PYTEST_QUIET_KINDS, such as pytest-subtests' `2 subtests passed`."""
    match = _PYTEST_SUMMARY.match(text)
    if not match or match["left"] or match["right"]:
        return False
    parts = [_PYTEST_PART.match(part) for part in match["body"].split(", ")]
    return all(parts) and any(part.group(2) not in _PYTEST_QUIET_KINDS for part in parts)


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
    `signal` the first signal the runner sent on to it (or the signal that killed
    it), if any; the times are monotonic seconds and UTC datetimes. In `summarize`
    mode all of them are None."""

    exit_status: int | None = None
    signal: int | None = None
    started_at: float | None = None
    ended_at: float | None = None
    wall_start: datetime | None = None
    wall_end: datetime | None = None


def _gate_errors(row: Row) -> list[MakeError]:
    return [e for e in row.make_errors if e.target in GATE_TARGETS or e.level is None]


def _signal_in_log(row: Row) -> int | None:
    """The signal the gate's exit line names, if any. That line is the LAST gate-level
    line but the wrapper's: a failing test can print a line of the same shape in its
    captured output, and make prints the gate's own line only once the gate's recipe
    has ended, after what its tests printed."""
    errors = [e for e in _gate_errors(row) if e.target != WRAPPER_TARGET]
    if not errors:
        return None
    reason = errors[-1].reason.strip().removesuffix(_CORE_DUMPED)
    if reason in _SIGNAL_REASONS:
        return _SIGNAL_REASONS[reason]
    return _SIGNAL_STATUSES.get(reason)


def _lost_child_note(row: Row) -> bool:
    """Whether a FAILED or INCOMPLETE summary carries MAKE_LOST_CHILD_NOTE: the phase
    holds make's `wait: No child processes` line and the gate's exit line (the last
    gate-level line but the wrapper's) reads `Error <n>` or is not there."""
    if not row.lost_child:
        return False
    errors = [e for e in _gate_errors(row) if e.target != WRAPPER_TARGET]
    return not errors or bool(_ERROR_STATUS.match(errors[-1].reason))


def verdict(parser: GateParser, outcome: Outcome) -> tuple[str, int | None]:
    """(`passed`, `FAILED`, `INTERRUPTED`, or `INCOMPLETE`; the signal, if any)."""
    if outcome.signal is not None:
        return "INTERRUPTED", outcome.signal
    if outcome.exit_status is not None:
        return ("passed" if outcome.exit_status == 0 else "FAILED"), None
    if parser.end_seen:
        return "passed", None
    logged = _signal_in_log(parser.row)
    if logged is not None:
        return "INTERRUPTED", logged
    if _gate_errors(parser.row):
        return "FAILED", None
    return "INCOMPLETE", None


def _hms(seconds: float) -> str:
    whole = max(int(round(seconds)), 0)
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def _status(index: int, row: Row, parser: GateParser, result: str) -> str:
    last = parser.current
    if not row.started:
        return "not run"
    if row.opened_as_skipped:
        return "skipped"
    if index < last or (result == "passed" and index == last):
        return "ok"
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
    if row.pytest_sessions:
        found = True
        for kind, number in row.pytest_counts.items():
            totals[kind] = totals.get(kind, 0) + number
        if row.pytest_sessions > 1:
            notes.append(f"{row.pytest_sessions} pytest sessions")
    if row.vitest_runs:
        found = True
        for kind, number in row.vitest_counts.items():
            totals[kind] = totals.get(kind, 0) + number
        if row.vitest_runs > 1:
            notes.append(f"{row.vitest_runs} vitest runs")
    if row.sessions_without_result:
        notes.append(f"{row.sessions_without_result} pytest session(s) with no result line")
    if row.pytest_unread:
        notes.append(f"{row.pytest_unread} -q result line(s) not read (unknown kind)")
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
        text += f"percentiles not found, max {req['max']} ms"
    else:
        p = run.percentiles
        text += f"median {p['50']} ms, p95 {p['95']} ms, p99 {p['99']} ms, max {req['max']} ms"
    if run.budgets is not None:
        text += f"; p95 budgets: {run.budgets}"
    if run.exit_code:
        text += f" (locust exit code {run.exit_code})"
    return text


def failure_chain(row: Row) -> tuple[list[MakeError], list[MakeError]]:
    """(the failing step and its callers, innermost first; the step failures after
    that chain, such as a failed teardown). With no step failure, the gate target's
    own first failure is the chain: a recipe line of the gate itself failed. A step's
    line comes from a make below the gate's, so when the gate target's own line is
    there (the wrapper's aside), a line at its level or above it is no step (a failing
    test can print one in its captured output)."""
    own = [e for e in row.make_errors if e.target in GATE_TARGETS]
    steps = [e for e in row.make_errors if e.target not in GATE_TARGETS]
    gate = [e for e in own if e.target != WRAPPER_TARGET]
    if gate:
        steps = [e for e in steps if (e.level or 0) > (gate[-1].level or 0)]
    if not steps:
        return own[:1], []
    chain = [steps[0]]
    for error in steps[1:]:
        if (error.level or 0) != (chain[-1].level or 0) - 1:
            break
        chain.append(error)
    return chain, steps[len(chain) :]


def render(parser: GateParser, outcome: Outcome) -> str:
    """The summary block, ending in a newline."""
    result, signum = verdict(parser, outcome)
    last = parser.rows[parser.current]
    last_name = f'"{last.seen_title or last.title}"'
    chain, afterwards = failure_chain(last)
    if last.opened_as_skipped and result != "passed":
        # The skipped phase itself ran nothing: name the step that failed after it.
        step = chain[-1].target if chain else "a step with no header"
        last_name = f'"{step}" (after the skipped "{last.title}")'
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
        head = f"everything FAILED in {last_name}{after}{status_note}"
    elif result == "INTERRUPTED":
        what = ""
        if signum is not None:
            what = f"signal {signum}, {signal_name(signum)}"
            if outcome.exit_status is not None and signum in SENT_AS:
                what += f", sent to the gate as {signal_name(SENT_AS[signum])}"
            what = f" ({what})"
        head = f"everything INTERRUPTED{what} during {last_name}{after}{status_note}"
    else:
        head = f"everything INCOMPLETE: the log ends during {last_name}{status_note}"
    lines = ["", f"=== Gate summary: {head} ==="]
    if parser.runs > 1:
        lines.append(
            f"The log holds {parser.runs} runs of the gate, one appended after another; "
            "this summary is of the last one."
        )
    if result in ("FAILED", "INTERRUPTED"):
        if chain:
            lines.append("Failing target: " + ", called from ".join(e.describe() for e in chain))
        if afterwards:
            lines.append("Failed afterwards: " + "; ".join(e.describe() for e in afterwards))
        if last.failures:
            lines.append("First failures:")
            lines.extend(f"  {f}" for f in last.failures[:FIRST_FAILURES_SHOWN])
            if len(last.failures) > FIRST_FAILURES_SHOWN:
                lines.append(f"  ... and {len(last.failures) - FIRST_FAILURES_SHOWN} more")
    if result in ("FAILED", "INCOMPLETE") and _lost_child_note(last):
        lines.append(MAKE_LOST_CHILD_NOTE)
    lines.append("")

    times = _row_times(parser, outcome)
    table = [("Phase", "Status", "Time", "Passed", "Failed", "Errors", "Skipped", "Notes")]
    statuses = []
    totals = dict.fromkeys(_COUNT_KINDS, 0)
    missing = sessions = vitest_runs = 0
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
            if cells[0]:
                sessions += row.pytest_sessions
                vitest_runs += row.vitest_runs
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


# --- Output that never decides the exit status -------------------------------------


def write_all(fd: int, data: bytes) -> None:
    """Write all of `data` to a file descriptor, unbuffered: nothing is left in a
    buffer for the interpreter to flush (and fail on) at exit. Raises OSError."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _say(fd: int, text: str) -> bool:
    """Write text to fd; False, and nothing raised, when the write fails."""
    try:
        write_all(fd, text.encode("utf-8", errors="replace"))
    except OSError:
        return False
    return True


def utc_now() -> datetime:
    # timezone.utc, not datetime.UTC, which needs Python 3.11.
    return datetime.now(timezone.utc)


# --- The two modes ----------------------------------------------------------------


def summarize(path: str, out_fd: int = 1) -> int:
    parser = GateParser()
    with open(path, "rb") as log:
        for raw in log:
            parser.feed(raw.decode("utf-8", errors="replace"))
    return 0 if _say(out_fd, render(parser, Outcome())) else 1


def run(
    command: list[str],
    *,
    out_fd: int = 1,
    err_fd: int = 2,
    clock=time.monotonic,
    wall=utc_now,
    drain_seconds: float = DEFAULT_DRAIN_SECONDS,
) -> int:
    """Run the gate, pass its output through, print the summary, and return the
    gate's exit status (128 plus N when it died by signal N)."""
    received: list[int] = []
    gate: dict = {"proc": None, "reaped": False, "sent": []}

    def send_on(signum: int) -> None:
        proc = gate["proc"]
        sent_as = SENT_AS.get(signum, signum)
        if proc is None or gate["reaped"] or sent_as in gate["sent"]:
            return
        gate["sent"].append(sent_as)
        gate["first"] = gate.get("first", signum)
        try:
            # The gate leads its own session and process group (pgid == pid).
            os.killpg(proc.pid, sent_as)
        except (ProcessLookupError, PermissionError):
            pass

    def on_signal(signum, _frame):
        received.append(signum)
        send_on(signum)

    previous = {s: signal.signal(s, on_signal) for s in FORWARDED_SIGNALS}
    try:
        started_at, wall_start = clock(), wall()
        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            _say(err_fd, f"gate_summary: could not start {command!r}: {error}\n")
            return 126 if isinstance(error, PermissionError) else 127
        gate["proc"] = proc
        # A signal that arrived before the child existed is sent on now.
        for signum in list(received):
            send_on(signum)
        parser = GateParser(started_at=started_at)
        lock = threading.Lock()
        state = {"stop": False, "write_failed": False, "parse_error": None}

        def feed(lines: list[bytes], at: float) -> None:
            if state["parse_error"] is not None:
                return
            try:
                for line in lines:
                    parser.feed(line.decode("utf-8", errors="replace"), at)
            except Exception as error:  # the summary must never stop the passthrough
                state["parse_error"] = error

        def pump() -> None:
            source = proc.stdout.fileno()
            partial = b""
            while True:
                try:
                    chunk = os.read(source, 65536)
                except OSError:
                    chunk = b""
                with lock:
                    if state["stop"]:
                        return
                    if not chunk:
                        if partial:
                            feed([partial], clock())
                        return
                    if not state["write_failed"]:
                        try:
                            write_all(out_fd, chunk)
                        except OSError:
                            state["write_failed"] = True
                    *lines, partial = (partial + chunk).split(b"\n")
                    feed(lines, clock())

        reader = threading.Thread(target=pump, name="gate-output", daemon=True)
        reader.start()
        # Wait for the gate to exit without reaping it, and stop sending signals on
        # before the reap: until then the gate's pid, and with it the process group
        # id, cannot name another process, so no signal handled in between reaches
        # a group that is not the gate's.
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
        gate["reaped"] = True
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
                    signal=gate.get("first", -returncode if returncode < 0 else None),
                    started_at=started_at,
                    ended_at=ended_at,
                    wall_start=wall_start,
                    wall_end=wall_end,
                )
                text = notice + render(parser, outcome)
            except Exception as error:
                text = (
                    f"\n=== Gate summary could not be built ({type(error).__name__}); "
                    f"the gate's exit status {status} stands ===\n"
                )
                _say(err_fd, "".join(traceback.format_exception(error)))
            _say(out_fd, text)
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
                _say(2, USAGE)
                return 2
            rest = rest[2:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if not rest:
            _say(2, USAGE)
            return 2
        return run(rest, drain_seconds=drain)
    if argv[:1] == ["summarize"] and len(argv) == 2:
        try:
            return summarize(argv[1])
        except OSError as error:
            _say(2, f"gate_summary: cannot read {argv[1]}: {error}\n")
            return 1
    _say(2, USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
