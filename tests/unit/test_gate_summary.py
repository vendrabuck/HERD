"""Unit and functional tests for scripts/gate_summary.py, the `make everything` summary.

The script lives under scripts/, not inside a package, so it is loaded by path (and
registered in sys.modules first, which its dataclasses need).

Unit tests run the parser and the summary over recorded gate output: green.txt is cut
from a real green `make everything` log (every phase header, every pytest and vitest
summary line, the seeded e2e exempt block, both locust runs with a periodic table
before each shutdown; its unseeded e2e header renamed to the title the recipe
prints since issue #1307, its counts left as recorded, and the headers of the three
purpose steps around the off step added as the recipe prints them since issue #2076,
with no lines of theirs; `_older_run` takes them out again to stand for a log written
before #2076), and
seeded_e2e_failure_tail.txt from a real red one (a seeded e2e failure, make's error
lines, the trapped teardown). The other cases (a truncated
log, a no-load run, a failure in gate-clean or in a sub-step) are built from those
recorded lines. Times are fed as numbers; no test reads the clock or asserts a
wall-clock bound.

Where the producer of a format can be called, the input comes from it, not from a
copy, so a format change fails here instead of the summary quietly reading `not
found`: the seeded e2e blocks from tests/e2e/conftest.py, pytest's summary line from
an inner pytest run (and a failing test's captured output from an inner run whose
test runs a pytest session of its own, or prints the gate's headers or a make
error line), locust's tables from locust's own formatters (in a subprocess, so
gevent's monkey patching never touches this process), and the p95 budget summary
line from tests/load/p95_budgets.py, which the locustfile logs it with.

Functional tests run the real CLI as a subprocess over a fake gate (passthrough
bytes, exit status, signal forwarding, environment and stdin, a summary that
raises, a gate that leaves its output pipe open), and run the Makefile's real
`everything-withsummary` recipe with real make over a fake `everything` target whose
stack line starts with the `everything` recipe's own traps, read from the Makefile.
The traps' teardown counts run over the same stand-in: a green run starts no
teardown, and a signal that cuts the EXIT trap's teardown short starts it again even
when an earlier teardown had already run to its end; a second SIGTERM, a SIGTERM and
a SIGINT, or a SIGHUP and a SIGTERM, handled inside the signal trap (one trap for INT,
TERM, and HUP; the shell runs the trap again there), before each of its commands or at
its end, each place in turn with `$?` as it is there, or a SIGTERM while it expands its
`case` word, neither leaves a cut teardown unrestarted nor starts a third one; and a
SIGTERM handled at each place of the EXIT trap never tears a green run down.
Then recipes from the Makefile
run under both /bin/sh and /bin/bash: the `everything` and `master` stack lines (from
the line that sets their traps on) and the six other recipes whose shell traps INT,
TERM, and HUP, verbatim, over stubbed steps (a scratch Makefile's match-anything rule,
and `docker` and `uv` stubs first on PATH), pinning that a SIGTERM or a SIGHUP the
recipe's shell handles while any one of its steps runs starts no later step and fails
the recipe, that a group SIGHUP stops every recipe at once and fails it, that a group
SIGQUIT runs no recipe's signal trap, and that a signal handled between any two
commands of the `everything` line's last statement tears the stack down and fails the
run, unless it comes after the last check, where it tears nothing down and the run
passes. The three lab recipes run again with the `docker` stub reporting their lab up:
green, each step failing, and each step signalled start no bring-up and no teardown;
and with a signal at each place of each of their traps, they tear down only a lab
their own run started.

Issue #2046: `HUNG_UP_TERMINAL_TO_NULL` runs with a SIGTERM handled right after each of
its commands in turn, in an EXIT trap and in the TERM trap itself, under both shells,
with stdout and stderr both a file, a pipe, a hung-up pseudo-terminal, a live one, or a
live one in exclusive mode (which no unprivileged reopen can reach), and with one stream a
file and the other a hung-up pseudo-terminal, each way round: a file, a pipe, and a live
terminal keep every line of every run of the trap, and only a hung-up terminal is
pointed at the null device; the stand-in gate with that signal inside its TERM trap keeps both
teardowns' lines. A SIGTERM handled at each place of the cleanup traps of
`check-image-lock` and `scripts/make_certs.sh` leaves no temporary directory.

The gate's parallel backend phase (`_gate-backend-coverage`) runs from the real
Makefile in the repository, with a stub `uv` first on PATH standing in for every suite
and the real scripts/run_bounded.py starting each: the same suites with the same
arguments as `make coverage`, only the phase's suites started through the script, a
failing suite named with every other suite's output whole, a hung suite stopped at its
bound, a GATE_SUITE_SECONDS that is empty or not a whole number above 0 with no leading
zero stopping the phase before any suite starts, a SUITE_SECONDS in the environment
bounding no suite of `coverage-parallel`, `coverage`, or `test-root`, and a SIGTERM or
SIGINT, to make alone or to the group, leaving no process running once make has exited.

After a signal, GNU make can stop with `wait: No child processes` lines and status 2
instead of dying by the signal (see `_lost_its_child`). Which endings run on every
run: the long phase's sub-make ending so, through a stand-in for it (`LOST_CHILD=1`),
and a gate whose own make ends so, through the same stand-in run as the gate itself
under the runner (with the runner's exit status and both readings of its output
pinned). Which do not: real make ending so, at the gate's level or at the outer
make's under `make everything-withsummary`, happens only when the timing falls that
way; the signal tests accept and pin either ending there, but no test here can force
it. Only a preload that holds make's fatal signals blocked during `wait()` (kept
outside the repository) forces real make to end so, the outer make included.

A test of a gate recipe or of the runner sends a signal only once it has seen the state
the signal is meant to meet (issue #2046), and no number of seconds stands for one:
- a long phase: its `sleep` runs;
- a teardown of the stand-in gate: its holder (HOLD) has said, once SIGINT has its
  default action in it as the other signals do, that it is ready
  (`_HeldTeardowns.wait_for_teardown`), so the signal is certain to end it. A command
  line in /proc is no such proof: a SIGINT that reached a holder still starting was
  printed and ignored, and the teardown never ended
  (`test_a_holder_still_starting_is_never_signalled` holds that start open, so a test
  that signals too early fails on every run);
- a stubbed step or suite: it has logged its `hold`, after it set its own signals;
- a process a test holds stopped: its state reads `T`;
- a gate that was reaped: its pid is gone from /proc.
Where the order of two events decides the outcome, the test sees the first before it
causes the second (`_see_signal_handled`): a held step is released only once the recipe's
shell has handled the SIGTERM make sends on, and a held teardown, or what a gate left
behind, only once the runner has handled the signal sent to it, or the stack line's shell
the late one from the gate's make; and after a hangup under the runner the held step is
never released, but ends of the SIGTERM the runner sends on. In the phase with a hung
suite only that suite keeps the bound of one second. A pause that remains (a suite held past
the second a stray SUITE_SECONDS names, output written two seconds after the gate exited)
is a lower bound that only gives a defect time to show: no pause can fail a sound recipe.

Every wait of the tests that signal a gate is on a condition, bounded by `DEADLINE` (a
liveness bound, never a speed bound). A wait that gives up, and a started process still
running after `DEADLINE` (`Started.wait`), report every process of the test still
running, one row each by pid: its parent, state, pending, blocked, ignored, and caught signals, its
voluntary and involuntary context switches, where in the kernel it sleeps (`?` when
that cannot be read), and its command line, each argument cut to its first 80
characters (then `...`) and quoted by `repr` unless it is made only of word characters
and `@%+=:,./-`. The report holds two such samples 1 s apart, so an involuntary count
that rose between them shows a process that is runnable and not getting the
processor, and a process asleep the whole second shows no change. Then, for each
started process, under a header naming it by the `repr` of its arguments cut to 200
characters, come the last 4000 characters of its standard output and, under a header
of its own, of its standard error when that went to a file of its own (not merged
into the standard output) and is not empty; a run whose output goes to a
pseudo-terminal shows none. The report never replaces the wait's own message: an
error while building it is appended as `(report failed: <class>: <message>)`. Issue
#2046: CI runs gave up on a signal test with only the wait's name; the report shows
what each process was doing and how far the run got. (The hang-up check's defect under
dash, above, is proven by its tests; that it is what failed those runs is inferred from
the CI logs and reproduced by delaying make's copy of a group SIGTERM until the trap's
shell ran the check.)
"""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import os
import re
import resource
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

import pytest

from tests.e2e.conftest import format_exempt_block, format_sessionfinish_report, format_skip_block
from tests.unit._signals import _default_signals
from tests.unit.test_pg_live_gate_wiring import recipe_lines

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "gate_summary.py"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gate_summary"
_MAKEFILE = _REPO_ROOT / "Makefile"


def _load():
    spec = importlib.util.spec_from_file_location("gate_summary", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gs = _load()

PATTERNS = [gs.title_pattern(h.title) for h in gs.GATE_HEADERS]
GREEN = (_FIXTURES / "green.txt").read_text().splitlines()
FAILURE_TAIL = (_FIXTURES / "seeded_e2e_failure_tail.txt").read_text().splitlines()

SEEDED = "E2E tests (seeded, no skips allowed)"
UNSEEDED = "E2E tests (unseeded, empty_stack only)"
OIDC_MODE = "OIDC-mode stack tests (gate auth switched to OIDC)"
TAKE_OFF_MOCK = "Taking the stack off the AI mock (the stack left up uses .env's provider)"
DRAIN_PURPOSE = (
    "Draining purpose classification on the AI mock (each suggestion it makes is dismissed)"
)
CHECK_PURPOSE = (
    "Checking no ended reservation waits for purpose classification (still on the AI mock)"
)
REPORT_PURPOSE = (
    "Reporting what .env's provider may still classify (a reading, never fails the gate)"
)
PURPOSE_STEPS = (DRAIN_PURPOSE, CHECK_PURPOSE, REPORT_PURPOSE)
OIDC_LOAD_LINE = (
    "OIDC sign-in load (locust 2.47.0, 5 users, 30 s): 1310 requests, 0 failures (0.00%), "
    "44.59 req/s; median 7 ms, p95 73 ms, p99 80 ms, max 125 ms"
)
LOAD_LINE = (
    "Load (locust 2.47.0, 20 users, 60 s): 798 requests, 0 failures (0.00%), 13.32 req/s; "
    "median 14 ms, p95 220 ms, p99 340 ms, max 577 ms"
)
WALL_START = datetime(2026, 12, 1, 22, 12, 0, tzinfo=timezone.utc)
WALL_END = datetime(2026, 12, 1, 23, 40, 5, tzinfo=timezone.utc)


def header(title: str) -> str:
    return f"=== {title} ==="


def upto(lines: list[str], line: str, *, inclusive: bool = True) -> list[str]:
    """The lines before `line` (and `line` itself when inclusive)."""
    index = lines.index(line)
    return lines[: index + 1] if inclusive else lines[:index]


def parse(lines: list[str], times: dict[str, float] | None = None):
    """Feed lines; a line named in `times` arrives at that time, every other line at
    the time of the last named line before it (0.0 before the first)."""
    parser = gs.GateParser(started_at=0.0 if times is not None else None)
    now = 0.0
    for line in lines:
        if times is not None and line in times:
            now = times[line]
        parser.feed(line + "\n", now if times is not None else None)
    return parser


def summary(lines, outcome=None, times=None) -> str:
    return gs.render(parse(lines, times), outcome or gs.Outcome())


_ROW = re.compile(
    r"^(?P<status>ok|FAILED|INTERRUPTED|skipped|not run|incomplete)"
    r"(?:\s+(?P<time>not recorded|\d+:\d\d:\d\d))?(?:\s+(?P<rest>.*))?$"
)


def _rows(text: str) -> dict[str, tuple[str, str, str]]:
    """Phase title to (status, time, the rest of the row with spaces collapsed)."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("Phase "))
    status_column = lines[start].index("Status")
    rows: dict[str, tuple[str, str, str]] = {}
    for line in lines[start + 1 :]:
        if not line:
            break
        match = _ROW.match(line[status_column:])
        assert match, line
        rest = " ".join((match["rest"] or "").split())
        rows[line[:status_column].rstrip()] = (match["status"], match["time"] or "", rest)
    return rows


def table(text: str) -> dict[str, tuple[str, str, str]]:
    return _rows(text)


def row_status(text: str) -> dict[str, str]:
    return {title: cells[0] for title, cells in _rows(text).items()}


def counts_and_notes(text: str, title: str) -> str:
    """A row's time cell, then its counts and notes, spaces collapsed."""
    _, time_cell, rest = _rows(text)[title]
    return " ".join(part for part in (time_cell, rest) if part)


# --- The green run ------------------------------------------------------------------

GREEN_COUNTS = {
    "Backend tests with coverage (13 services)": "23645 0 0 342 16 pytest sessions",
    "Live LDAP auth tests": "69 0 0 0",
    "Live OIDC auth tests": "11 0 0 0",
    "NOS lab dialect tests (real SR Linux and FRR, no stack)": "28 0 0 0",
    "Frontend tests with coverage": "4011 0 0 0",
    "Frontend tests in a non-UTC time zone": "4011 0 0 0",
    "Contract tests": "12 0 0 0",
    "Integration tests": "347 0 0 21 3 deselected",
    UNSEEDED: "319 0 0 64",
    "LDAP-mode stack tests (gate auth switched to LDAP)": "7 0 0 0",
    OIDC_MODE: "14 0 0 0 2 pytest sessions",
    "Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres)": (
        "260 0 0 0 26 pytest sessions"
    ),
    SEEDED: "376 0 0 7 7 exempt (seeded_skip_ok)",
}


def test_a_green_run_lists_every_phase_ok_with_the_counts_the_log_holds():
    # The expected figures are the hand count of the recorded green run (grep of its
    # 52 pytest summary lines and 2 vitest Tests lines), stated in issue #1664.
    text = summary(GREEN)
    statuses = row_status(text)
    # The rows are the recorded run's phases, listed here rather than read back from
    # the table under test.
    assert list(statuses) == [
        "gate-clean (before the first phase)",
        "Checking uv.lock is in sync (fails instead of rewriting it)",
        "Installing Python dependencies",
        "Installing frontend dependencies",
        "Checking Python formatting (fail on dirty)",
        "Linting Python",
        "Checking herd-common's declared dependencies import on their own",
        "Linting frontend",
        "Backend tests with coverage (13 services)",
        "Live LDAP auth tests",
        "Live OIDC auth tests",
        "NOS lab dialect tests (real SR Linux and FRR, no stack)",
        "Frontend tests with coverage",
        "Frontend tests in a non-UTC time zone",
        "Building frontend",
        "Checking package-lock.json is in sync",
        "Building Docker images",
        "Checking the ai-orchestrator image matches uv.lock",
        "Starting ephemeral stack for integration + e2e + load",
        "Contract tests",
        "Integration tests",
        UNSEEDED,
        "LDAP-mode stack tests (gate auth switched to LDAP)",
        OIDC_MODE,
        "Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres)",
        "Seeding gate stack",
        SEEDED,
        "Load / stress tests",
        DRAIN_PURPOSE,
        CHECK_PURPOSE,
        TAKE_OFF_MOCK,
        REPORT_PURPOSE,
    ]
    assert set(statuses.values()) == {"ok"}
    for title, cells in GREEN_COUNTS.items():
        assert counts_and_notes(text, title) == f"not recorded {cells}", title
    for title in statuses:
        if title not in GREEN_COUNTS:
            assert counts_and_notes(text, title) == "not recorded", title
    lines = text.splitlines()
    assert lines[1] == (
        "=== Gate summary: everything passed (summarized from a log; times and exit "
        "status not recorded) ==="
    )
    assert OIDC_LOAD_LINE in lines
    assert LOAD_LINE in lines
    assert (
        "Test executions: 33110 passed, 0 failed, 0 errors, 434 skipped across 52 pytest "
        "sessions and 2 vitest runs"
    ) in lines
    assert lines[-1] == "Start, end, and total time: not recorded (summarized from a log)"


def test_a_phase_runs_from_its_header_to_the_next_and_the_last_to_the_closing_banner():
    headers = [line for line in GREEN if gs._HEADER.match(line)]
    phase_headers = [
        line
        for line in headers
        if any(p.fullmatch(gs._HEADER.match(line).group(1)) for p in PATTERNS)
    ]
    # Phase k's header arrives at 100 * (k + 1) plus k squared, so every phase has its
    # own length: phase k lasts 100 + 2k + 1 seconds, gate-clean lasts 100.
    times = {line: 100.0 * (k + 1) + k * k for k, line in enumerate(phase_headers)}
    banner = phase_headers[-1]
    outcome = gs.Outcome(
        exit_status=0,
        started_at=0.0,
        ended_at=times[banner] + 7.0,
        wall_start=WALL_START,
        wall_end=WALL_END,
    )
    text = summary(GREEN, outcome, times)
    rows = table(text)
    titles = list(rows)
    assert rows[gs.GATE_CLEAN_TITLE][1] == "0:01:40"
    for k, title in enumerate(titles[1:]):
        # The k-th phase lasts 100 + 2k + 1 seconds; the last one ends at the banner,
        # not at the process exit 7 seconds later.
        assert rows[title][1] == gs._hms(100 + 2 * k + 1), title
    total = gs._hms(times[banner] + 7.0)
    assert text.splitlines()[1] == f"=== Gate summary: everything passed in {total} (exit 0) ==="
    assert text.splitlines()[-1] == (
        f"Started 2026-12-01 22:12:00 UTC, ended 2026-12-01 23:40:05 UTC, total {total}"
    )


# --- A failed run -----------------------------------------------------------------


def _failed_seeded_run() -> list[str]:
    return upto(GREEN, header(SEEDED)) + FAILURE_TAIL


def test_a_failed_phase_is_named_first_with_its_make_target_and_first_failures():
    times = {header(SEEDED): 3000.0}
    outcome = gs.Outcome(exit_status=2, started_at=0.0, ended_at=3650.0)
    text = summary(_failed_seeded_run(), outcome, times)
    lines = text.splitlines()
    assert lines[1] == (
        '=== Gate summary: everything FAILED in "E2E tests (seeded, no skips allowed)" '
        "after 1:00:50 (exit 2) ==="
    )
    assert lines[2] == (
        "Failing target: _test-e2e-run (Makefile:752, Error 1), called from "
        "test-e2e-seeded (Makefile:757, Error 2)"
    )
    assert lines[3:5] == [
        "First failures:",
        "  FAILED tests/e2e/test_purpose_classify_playwright.py::"
        "test_classify_now_matches_the_real_backend_answer",
    ]
    statuses = row_status(text)
    assert statuses[SEEDED] == "FAILED"
    assert statuses["Load / stress tests"] == "not run"
    assert statuses[TAKE_OFF_MOCK] == "not run"
    before = list(statuses)[: list(statuses).index(SEEDED)]
    assert {statuses[t] for t in before} == {"ok"}
    assert counts_and_notes(text, SEEDED) == "0:10:50 365 1 0 7 7 exempt (seeded_skip_ok)"
    assert "Load: not run" in lines
    assert OIDC_LOAD_LINE in lines
    # The trapped teardown's header is a sub-step: never a row, never the failed phase.
    assert "Tearing down" not in text


def test_a_log_of_a_failed_plain_run_reads_as_failed_from_make_s_own_error_line():
    text = summary(_failed_seeded_run())
    assert text.splitlines()[1] == (
        '=== Gate summary: everything FAILED in "E2E tests (seeded, no skips allowed)" '
        "(summarized from a log; times and exit status not recorded) ==="
    )
    assert row_status(text)[SEEDED] == "FAILED"


def test_a_log_cut_before_the_gate_s_error_line_reads_incomplete_not_failed():
    # Without the top-level `make: ***` line the sub-make errors alone do not prove the
    # gate failed (a recipe may tolerate them), so a truncated log reads INCOMPLETE.
    lines = _failed_seeded_run()[:-1]
    text = summary(lines)
    assert text.splitlines()[1].startswith(
        '=== Gate summary: everything INCOMPLETE: the log ends during "E2E tests (seeded'
    )
    assert row_status(text)[SEEDED] == "incomplete"


def test_failures_beyond_ten_are_counted_not_listed():
    lines = upto(GREEN, header("Contract tests"))
    lines += ["=" * 20 + " short test summary info " + "=" * 20]
    lines += [f"FAILED tests/contract/test_x.py::test_{n} - AssertionError: no" for n in range(12)]
    lines += ["=" * 10 + " 12 failed in 1.00s " + "=" * 10]
    text = summary(lines, gs.Outcome(exit_status=2, started_at=0.0, ended_at=1.0), {})
    shown = [line for line in text.splitlines() if line.startswith("  FAILED ")]
    assert shown == [f"  FAILED tests/contract/test_x.py::test_{n}" for n in range(10)]
    assert "  ... and 2 more" in text.splitlines()


def test_a_failure_in_gate_clean_before_any_header_names_gate_clean():
    lines = GREEN[:8] + ["make: *** [Makefile:1731: clean] Error 1"]
    for outcome in (gs.Outcome(exit_status=2, started_at=0.0, ended_at=4.0), gs.Outcome()):
        text = summary(lines, outcome, {} if outcome.exit_status is not None else None)
        assert text.splitlines()[1].startswith(
            '=== Gate summary: everything FAILED in "gate-clean (before the first phase)"'
        )
        assert text.splitlines()[2] == "Failing target: clean (Makefile:1731, Error 1)"
        statuses = row_status(text)
        assert statuses[gs.GATE_CLEAN_TITLE] == "FAILED"
        assert set(list(statuses.values())[1:]) == {"not run"}


def test_a_failure_in_a_sub_step_names_the_phase_not_the_sub_step():
    lines = upto(GREEN, header("OIDC integration tests against the gate stack"))
    lines += [
        "=" * 27 + " short test summary info " + "=" * 28,
        "FAILED tests/integration/test_oidc_auth.py::test_x - assert 401 == 200",
        "=" * 20 + " 1 failed, 10 passed in 6.21s " + "=" * 20,
        "",
        header("Restoring gate auth to local mode"),
        "make[1]: *** [Makefile:1600: _gate-oidc-stack-tests] Error 1",
        "",
        header("Tearing down ephemeral gate stack"),
        "make: *** [Makefile:392: everything] Error 2",
    ]
    text = summary(lines, gs.Outcome(exit_status=2, started_at=0.0, ended_at=9.0), {})
    assert text.splitlines()[1].startswith(f'=== Gate summary: everything FAILED in "{OIDC_MODE}"')
    assert text.splitlines()[2] == "Failing target: _gate-oidc-stack-tests (Makefile:1600, Error 1)"
    assert counts_and_notes(text, OIDC_MODE) == "0:00:09 10 1 0 0"
    assert "OIDC sign-in load: load figures not found" in text.splitlines()


# --- Missing or truncated results -------------------------------------------------


def test_a_pytest_phase_cut_before_its_summary_line_reads_not_found_never_zero():
    lines = upto(GREEN, header(UNSEEDED)) + ["=" * 30 + " test session starts " + "=" * 29]
    interrupted = gs.Outcome(exit_status=143, signal=15, started_at=0.0, ended_at=5.0)
    text = summary(lines, interrupted, {})
    assert text.splitlines()[1] == (
        "=== Gate summary: everything INTERRUPTED (signal 15, SIGTERM) during "
        '"E2E tests (unseeded, empty_stack only)" after '
        "0:00:05 (exit 143) ==="
    )
    assert row_status(text)[UNSEEDED] == "INTERRUPTED"
    assert counts_and_notes(text, UNSEEDED) == (
        "0:00:05 not found counts not found; 1 pytest session(s) with no result line"
    )
    assert "(no counts for 1 phase(s) that run tests)" in text
    logged = summary(lines)
    assert row_status(logged)[UNSEEDED] == "incomplete"
    assert "not found counts not found" in counts_and_notes(logged, UNSEEDED)


def test_a_multi_session_phase_cut_mid_session_says_one_session_has_no_result():
    backend = header("Backend tests with coverage (13 services)")
    start = GREEN.index(backend)
    lines = GREEN[: start + 7] + ["=" * 30 + " test session starts " + "=" * 29]
    text = summary(lines)
    assert counts_and_notes(text, "Backend tests with coverage (13 services)") == (
        "not recorded 3080 0 0 0 3 pytest sessions; 1 pytest session(s) with no result line"
    )


def test_a_green_test_phase_with_no_results_is_flagged_not_failed():
    # The contract phase prints no pytest line at all (a phase killed before its
    # result, or a result format the parser does not know).
    contract = GREEN.index(header("Contract tests"))
    integration = GREEN.index(header("Integration tests"))
    lines = GREEN[: contract + 1] + [""] + GREEN[integration:]
    text = summary(lines, gs.Outcome(exit_status=0, started_at=0.0, ended_at=1.0), {})
    assert row_status(text)["Contract tests"] == "ok"
    assert counts_and_notes(text, "Contract tests") == "0:00:00 not found no test results found"
    assert text.splitlines()[1].startswith("=== Gate summary: everything passed")


def test_a_locust_run_with_only_periodic_tables_reads_load_figures_not_found():
    shutdown = next(line for line in GREEN if "Shutting down (exit code 0)" in line)
    lines = upto(GREEN, shutdown, inclusive=False)
    text = summary(lines, gs.Outcome(exit_status=143, signal=15, started_at=0.0, ended_at=2.0), {})
    assert "OIDC sign-in load: load figures not found (locust 2.47.0)" in text.splitlines()


def test_a_final_table_the_parser_does_not_recognise_reads_load_figures_not_found():
    final = [i for i, line in enumerate(GREEN) if line.strip().startswith("Aggregated")][-2]
    lines = list(GREEN)
    lines[final] = lines[final].replace("|", "!")
    text = summary(lines)
    assert "Load: load figures not found (locust 2.47.0)" in text.splitlines()
    assert OIDC_LOAD_LINE in text.splitlines()


def _budget_summary() -> str:
    """A summary line from its producer, tests/load/p95_budgets.py (stdlib only)."""
    spec = importlib.util.spec_from_file_location(
        "p95_budgets", _REPO_ROOT / "tests" / "load" / "p95_budgets.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    table = {
        "budgets": {"GET /a": {"budget_ms": 150}, "GET /b": {"budget_ms": 150}},
        "too_few_requests": {},
    }
    rows = {
        "GET /a": module.Row(80, 2100),
        "GET /b": module.Row(30, 20),
        "GET /c": module.Row(3, 9),
    }
    return module.evaluate(table, rows).summary()


BUDGET_LINE = _budget_summary()
BUDGETS = BUDGET_LINE.removeprefix("p95 budgets: ")


def _with_budget_line(text: str) -> list[str]:
    """GREEN with `text` logged by the locustfile right before the load run's
    `Shutting down` line (the OIDC run's comes first in the fixture)."""
    shutdown = [i for i, line in enumerate(GREEN) if "Shutting down (exit code 0)" in line][-1]
    logged = f"[2026-12-01 23:39:14,854] host/INFO/locustfile: {text}"
    return GREEN[:shutdown] + [logged] + GREEN[shutdown:]


def test_the_load_line_carries_the_p95_budget_summary_the_locustfile_logged():
    assert BUDGETS.startswith("2 budgeted, 1 within, 1 over, 0 without requests;"), BUDGETS
    lines = _with_budget_line(BUDGET_LINE)
    text = summary(lines).splitlines()
    assert f"{LOAD_LINE}; p95 budgets: {BUDGETS}" in text
    assert OIDC_LOAD_LINE in text


@pytest.mark.parametrize(
    "logged",
    [
        "p95 over budget: GET /api/inventory/devices: p95 2100 ms, budget 150 ms (83 requests)",
        "p95 budgets: cannot read the table p95_budgets.json: no such file",
    ],
)
def test_other_p95_lines_leave_the_load_line_as_it_was(logged):
    assert LOAD_LINE in summary(_with_budget_line(logged)).splitlines()


def test_a_budget_line_after_the_shutdown_line_is_not_read():
    shutdown = [i for i, line in enumerate(GREEN) if "Shutting down (exit code 0)" in line][-1]
    late = f"[2026-12-01 23:39:14,856] host/INFO/locustfile: {BUDGET_LINE}"
    lines = GREEN[: shutdown + 1] + [late] + GREEN[shutdown + 1 :]
    assert LOAD_LINE in summary(lines).splitlines()


def test_a_missing_percentile_table_keeps_the_request_figures():
    title = next(
        i for i, line in enumerate(GREEN) if line == "Response time percentiles (approximated)"
    )
    lines = GREEN[:title] + GREEN[title + 7 :]
    assert "Response time percentiles (approximated)" in lines  # only the load run's remains
    text = summary(lines)
    assert (
        "OIDC sign-in load (locust 2.47.0, 5 users, 30 s): 1310 requests, 0 failures (0.00%), "
        "44.59 req/s; percentiles not found, max 125 ms"
    ) in text.splitlines()


# --- EVERYTHING_LOAD=0 --------------------------------------------------------------


def _older_run() -> list[str]:
    """The recorded green run as a gate before issue #2076 printed it: no purpose step
    headers."""
    dropped = {header(title) for title in PURPOSE_STEPS}
    lines = []
    for line in GREEN:
        if lines and lines[-1] in dropped and line == "":
            lines.pop()
            continue
        lines.append(line)
    assert not dropped & set(lines)
    return lines


def test_a_log_from_before_the_purpose_steps_still_summarizes():
    text = summary(_older_run())
    statuses = row_status(text)
    assert [t for t in statuses if t in PURPOSE_STEPS] == list(PURPOSE_STEPS)
    assert {statuses[t] for t in PURPOSE_STEPS} == {"not run"}
    assert {s for t, s in statuses.items() if t not in PURPOSE_STEPS} == {"ok"}
    assert statuses[TAKE_OFF_MOCK] == "ok"
    for title, cells in GREEN_COUNTS.items():
        assert counts_and_notes(text, title) == f"not recorded {cells}", title
    assert text.splitlines()[1] == (
        "=== Gate summary: everything passed (summarized from a log; times and exit "
        "status not recorded) ==="
    )
    assert LOAD_LINE in text.splitlines()


def _no_load_run() -> list[str]:
    oidc_load = GREEN.index(header("OIDC sign-in load (locust OidcLoginUser, 30 s)"))
    oidc_e2e = GREEN.index(header("OIDC browser e2e against the gate stack"))
    load = GREEN.index(header("Load / stress tests"))
    drain = GREEN.index(header(DRAIN_PURPOSE))
    return (
        GREEN[:oidc_load]
        + [header("Skipping the OIDC sign-in load (OIDC_STACK_LOAD=0)"), ""]
        + GREEN[oidc_e2e:load]
        + [header("Skipping load tests (EVERYTHING_LOAD=0)"), ""]
        + GREEN[drain:]
    )


def test_a_no_load_run_shows_both_load_runs_skipped():
    times = {header("Skipping load tests (EVERYTHING_LOAD=0)"): 10.0, header(DRAIN_PURPOSE): 13.0}
    text = summary(_no_load_run(), gs.Outcome(exit_status=0, started_at=0.0, ended_at=20.0), times)
    statuses = row_status(text)
    assert statuses["Load / stress tests"] == "skipped"
    assert table(text)["Load / stress tests"][1] == "0:00:03"
    assert set(statuses.values()) == {"ok", "skipped"}
    assert "Load: skipped" in text.splitlines()
    assert "OIDC sign-in load: skipped" in text.splitlines()
    assert text.splitlines()[1].startswith("=== Gate summary: everything passed in ")


# --- Line readers -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "counts"),
    [
        ("=== 1 error in 0.10s ===", {"errors": 1}),
        ("== 2 errors in 0.10s ===", {"errors": 2}),
        (
            "= 1 failed, 2 passed, 1 xfailed, 1 xpassed in 1.00s =",
            {"failed": 1, "passed": 2, "xfailed": 1, "xpassed": 1},
        ),
        ("==== 3 passed, 1 warning in 2.00s ====", {"passed": 3, "warnings": 1}),
        ("==== 3 passed, 2 warnings in 2.00s ====", {"passed": 3, "warnings": 2}),
        ("==== 2 passed, 1 subtests passed in 2.00s ====", {"passed": 2, "subtests passed": 1}),
        ("=== no tests ran in 0.01s ===", {}),
        (
            "=== 1 failed, 365 passed, 7 skipped, 3 deselected in 648.00s (0:10:47) ===",
            {"failed": 1, "passed": 365, "skipped": 7, "deselected": 3},
        ),
    ],
)
def test_pytest_summary_lines_are_read_kind_by_kind(line, counts):
    assert gs.parse_pytest_summary(line) == counts


@pytest.mark.parametrize(
    "line",
    [
        "=== 5 passed in 0.10s",
        "5 passed in 0.10s ===",
        "=== Contract tests ===",
        "=== short test summary info ===",
        "added 1234 packages, and audited 1235 packages in 12s",
        "=== 5 passed, lots skipped in 1.00s ===",
    ],
)
def test_lines_that_are_not_a_pytest_summary_are_not_read_as_one(line):
    assert gs.parse_pytest_summary(line) is None


@pytest.mark.parametrize(
    ("line", "counts"),
    [
        ("      Tests  4011 passed (4011)", {"passed": 4011}),
        (
            "      Tests  2 failed | 4005 passed | 1 expected fail | 3 skipped | 1 todo (4012)",
            {"failed": 2, "passed": 4005, "expected fail": 1, "skipped": 3, "todo": 1},
        ),
        (" Test Files  219 passed (219)", None),
        ("Tests 4011 passed (4011)", None),
    ],
)
def test_vitest_tests_lines_are_read_kind_by_kind(line, counts):
    assert gs.parse_vitest_tests_line(line) == counts


def test_a_vitest_phase_shows_failed_and_skipped_and_notes_the_rest():
    frontend = header("Frontend tests with coverage")
    lines = upto(GREEN, frontend) + [
        "      Tests  2 failed | 4005 passed | 1 expected fail | 3 skipped | 1 todo (4012)",
        "make[1]: *** [Makefile:900: coverage-frontend] Error 1",
        "make: *** [Makefile:392: everything] Error 2",
    ]
    text = summary(lines)
    assert counts_and_notes(text, "Frontend tests with coverage") == (
        "not recorded 4005 2 0 3 1 expected fail; 1 todo"
    )
    assert row_status(text)["Frontend tests with coverage"] == "FAILED"


def test_every_table_title_opens_its_row_and_out_of_order_or_unknown_headers_open_nothing():
    parser = gs.GateParser()
    opened = []
    for entry in gs.GATE_HEADERS:
        title = entry.title.replace("$(words $(SERVICES))", "13").replace(
            "$(GATEWAY_URL_TO_OPEN)", "https://localhost (this address works on this machine only)"
        )
        before = parser.current
        parser.feed(header(title) + "\n")
        opened.append((entry.title, parser.current != before or entry.end or entry.skips))
        # A header already passed (other than the first phase's, which starts a new
        # run), a pytest separator, and an unknown header are sub-steps.
        strays = ["short test summary info", "Restoring gate auth to local mode"]
        if parser.current > 2:
            strays.append("Installing Python dependencies")
        for stray in strays:
            current = parser.current
            parser.feed(header(stray) + "\n")
            assert parser.current == current, stray
    assert all(flag for _, flag in opened), opened
    assert parser.end_seen


def test_a_pytest_summary_line_with_three_equals_signs_is_counted_not_taken_for_a_header():
    lines = upto(GREEN, header("Contract tests")) + ["=== 12 passed, 1 deselected in 0.75s ==="]
    text = summary(lines)
    assert counts_and_notes(text, "Contract tests") == "not recorded 12 0 0 0 1 deselected"


def test_title_patterns_take_any_text_for_a_make_expression_and_nothing_else():
    pattern = gs.title_pattern("Backend tests with coverage ($(words $(SERVICES)) services)")
    assert pattern.fullmatch("Backend tests with coverage (13 services)")
    assert pattern.fullmatch("Backend tests with coverage (14 services)")
    assert not pattern.fullmatch("Backend tests with coverage ( services)")
    assert not pattern.fullmatch("Backend tests without coverage (13 services)")
    assert gs.title_pattern("costs ${X} at $(Y)").fullmatch("costs anything at all")


# --- Producers --------------------------------------------------------------------


def test_the_seeded_e2e_blocks_are_counted_as_conftest_prints_them():
    exempt = [(f"tests/e2e/test_e{n}.py::test_x", "Skipped: env gate") for n in range(2)]
    skips = [(f"tests/e2e/test_s{n}.py::test_y", "Skipped: no device") for n in range(3)]
    cases = [
        (
            format_sessionfinish_report(skips, exempt),
            "2 exempt (seeded_skip_ok); 3 non-exempt skip(s)",
        ),
        (format_exempt_block(exempt), "2 exempt (seeded_skip_ok)"),
        (format_skip_block(skips), "3 non-exempt skip(s)"),
    ]
    for block, notes in cases:
        lines = (
            upto(GREEN, header(SEEDED))
            + block.splitlines()
            + ["", "=" * 18 + " 376 passed, 5 skipped in 1.00s " + "=" * 18]
        )
        text = summary(lines)
        assert counts_and_notes(text, SEEDED) == f"not recorded 376 0 0 5 {notes}", block


_INNER_TESTS = """
import pytest


@pytest.fixture
def broken():
    raise RuntimeError("fixture error")


def test_passes():
    pass


def test_fails():
    assert False


def test_skips():
    pytest.skip("no")


@pytest.mark.xfail(strict=False)
def test_xfails():
    assert False


@pytest.mark.xfail(strict=False)
def test_xpasses():
    pass


{errors}
"""


def _inner_pytest(tmp_path: Path, source: str, *options: str) -> list[str]:
    """The output lines of a real pytest run over one generated test module."""
    (tmp_path / "test_inner.py").write_text(source)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "-W",
            'ignore:The configuration option "asyncio_default_fixture_loop_scope" is unset'
            ":pytest.PytestDeprecationWarning",
            *options,
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 1, run.stdout
    return run.stdout.splitlines()


# The default output, a `-q` run (no `test session starts`, no `=` around the result
# line), and a coloured one (ANSI codes around every part of the result line).
PYTEST_FORMS = [(), ("-q",), ("--color=yes",)]


@pytest.mark.parametrize("options", PYTEST_FORMS)
@pytest.mark.parametrize("errors", [1, 2])
def test_a_real_pytest_run_s_summary_line_and_short_summary_are_read(tmp_path, errors, options):
    error_tests = "\n\n".join(f"def test_error_{n}(broken):\n    pass" for n in range(errors))
    output = _inner_pytest(tmp_path, _INNER_TESTS.format(errors=error_tests), *options)
    if options == ("--color=yes",):
        assert any("\x1b[" in line and " in " in line for line in output[-1:]), output[-1]
    lines = upto(GREEN, header("Contract tests")) + output
    parser = parse(lines)
    row = parser.row
    assert row.pytest_sessions == 1
    assert row.sessions_without_result == 0
    assert row.pytest_counts == {
        "failed": 1,
        "passed": 1,
        "skipped": 1,
        "xfailed": 1,
        "xpassed": 1,
        "errors": errors,
    }
    assert row.failures == [
        "FAILED test_inner.py::test_fails",
        *(f"ERROR test_inner.py::test_error_{n}" for n in range(errors)),
    ]


_PRINTS_RESULT_LINES = """
def test_passes():
    pass


def test_fails_after_printing_result_lines():
    print("=" * 20 + " 40 passed in 1.00s " + "=" * 20)
    print("40 passed in 1.00s")
    print("      Tests  5 passed (5)")
    assert False
"""


@pytest.mark.parametrize("options", PYTEST_FORMS)
def test_result_lines_a_failing_test_printed_are_not_counted(tmp_path, options):
    # pytest shows a failing test's captured output in its FAILURES section, before
    # the session's own result line; neither the pytest lines nor the vitest line
    # printed there is a result, and a vitest line never counts in a pytest phase.
    output = _inner_pytest(tmp_path, _PRINTS_RESULT_LINES, *options)
    assert any("40 passed in 1.00s" in line for line in output)
    text = summary([header("Contract tests"), *output])
    assert counts_and_notes(text, "Contract tests") == "not recorded 1 1 0 0"
    assert (
        "Test executions: 1 passed, 1 failed, 0 errors, 0 skipped across 1 pytest sessions "
        "and 0 vitest runs"
    ) in text.splitlines()


# An outer test module whose failing test runs an inner pytest session without
# capturing it, so the outer pytest shows the whole inner session (its header, its
# report, its result line) as the failing test's captured output. `run_inner` writes
# the inner module into a directory made at run time, after the outer collection;
# `cut=True` kills the inner session once it has started, before its result line.
_RUN_INNER = """
import pathlib, subprocess, sys, time


def run_inner(name, source, *options, cut=False):
    here = pathlib.Path(__file__).parent / ("nested_" + name)
    here.mkdir()
    (here / "test_inner.py").write_text(source)
    args = [sys.executable, "-u", "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:randomly"]
    args += [*options, str(here)]
    if not cut:
        subprocess.run(args, check=False, timeout=120)
        return
    inner = subprocess.Popen(args)
    end = time.monotonic() + 120
    while not (here / "started").exists() and time.monotonic() < end:
        time.sleep(0.02)
    inner.kill()
    inner.wait()
"""
_INNER_PASSES = "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
_INNER_FAILS = "def test_a():\n    pass\n\n\ndef test_b():\n    assert False\n"
_INNER_CUT = (
    "import pathlib, time\n\n\ndef test_a():\n"
    "    (pathlib.Path(__file__).parent / 'started').touch()\n    time.sleep(300)\n"
)
_OUTER_ERRORS = """

import pytest


@pytest.fixture
def broken():
    raise RuntimeError("fixture error")


def test_errors(broken):
    pass
"""


def _outer(call: str, extra: str = "") -> str:
    """The outer module: `test_meta` runs `call`, then fails; `test_ok` passes."""
    return (
        _RUN_INNER
        + f"\n\ndef test_meta():\n    {call}\n    assert False\n\n\ndef test_ok():\n    pass\n"
        + extra
    )


_MIDDLE = (
    _RUN_INNER + f"\n\ndef test_mid():\n    run_inner('i', {_INNER_FAILS!r})\n    assert False\n"
)
_CONTRACT_FAILED = [
    "make[2]: *** [Makefile:740: test-contract] Error 1",
    "make[1]: *** [Makefile:425: everything] Error 2",
]
_OUTER_FAILED = "FAILED test_inner.py::test_meta"


@pytest.mark.parametrize(
    ("source", "counts", "failures"),
    [
        pytest.param(
            _outer(f"run_inner('p', {_INNER_PASSES!r})"), "1 1 0 0", [_OUTER_FAILED], id="passes"
        ),
        pytest.param(
            _outer(f"run_inner('f', {_INNER_FAILS!r})"), "1 1 0 0", [_OUTER_FAILED], id="fails"
        ),
        pytest.param(
            _outer(f"run_inner('m', {_MIDDLE!r})"), "1 1 0 0", [_OUTER_FAILED], id="nested-twice"
        ),
        # A `-q` session prints no `test session starts`: a passing one is only a
        # result line, and a failing one is known by its FAILURES header, which pytest
        # never prints twice in one session.
        pytest.param(
            _outer(f"run_inner('qp', {_INNER_PASSES!r}, '-q')"),
            "1 1 0 0",
            [_OUTER_FAILED],
            id="q-passes",
        ),
        pytest.param(
            _outer(f"run_inner('qf', {_INNER_FAILS!r}, '-q')"),
            "1 1 0 0",
            [_OUTER_FAILED],
            id="q-fails",
        ),
        # The outer ERRORS section comes first; FAILURES after it is in pytest's order,
        # the inner run's FAILURES after that is not.
        pytest.param(
            _outer(f"run_inner('qe', {_INNER_FAILS!r}, '-q')", _OUTER_ERRORS),
            "1 1 1 0",
            [_OUTER_FAILED, "ERROR test_inner.py::test_errors"],
            id="q-fails-after-errors",
        ),
        # A nested session with no result line of its own takes the outer one's: the
        # outer session then reads as having none, never as a wrong count.
        pytest.param(
            _outer(f"run_inner('c', {_INNER_CUT!r}, cut=True)"),
            "not found counts not found; 1 pytest session(s) with no result line",
            [],
            id="cut-off",
        ),
    ],
)
def test_a_pytest_session_in_a_failing_test_s_captured_output_is_not_read(
    tmp_path, source, counts, failures
):
    # The inner session's header, report, FAILED lines, and result line are output of
    # the outer test, not results: only the outer session counts.
    output = _inner_pytest(tmp_path, source)
    # The outer session prints one header and one result line; the inner one adds at
    # least one more of either, so the input really holds a nested session.
    starts_and_results = [
        line
        for line in output
        if "test session starts" in line or gs.parse_pytest_summary(line) is not None
    ]
    assert len(starts_and_results) >= 3, output
    text = summary(upto(GREEN, header("Contract tests")) + output + _CONTRACT_FAILED)
    assert counts_and_notes(text, "Contract tests") == f"not recorded {counts}"
    shown = [line[2:] for line in text.splitlines() if line.startswith(("  FAILED", "  ERROR"))]
    assert shown == failures
    lines = text.splitlines()
    assert lines[1].startswith('=== Gate summary: everything FAILED in "Contract tests"')
    assert lines[2] == "Failing target: test-contract (Makefile:740, Error 1)"
    statuses = row_status(text)
    assert statuses["Integration tests"] == "not run"
    for title, cells in GREEN_COUNTS.items():
        if list(statuses).index(title) < list(statuses).index("Contract tests"):
            assert counts_and_notes(text, title) == f"not recorded {cells}", title


def _expanded(title: str) -> str:
    return title.replace("$(words $(SERVICES))", "13").replace(
        "$(GATEWAY_URL_TO_OPEN)", "https://localhost (this address works on this machine only)"
    )


def test_gate_headers_in_a_failing_test_s_captured_output_open_no_phase(tmp_path):
    # A failing backend test prints every header of the gate, the closing banner and
    # the first phase's header (which starts a new run) among them, raw at the start
    # of a line. Spliced into the green run as one more backend session, it adds
    # that session's counts to the backend row and changes no other row.
    printed = [header(_expanded(h.title)) for h in gs.GATE_HEADERS]
    printed.append(header("Tearing down ephemeral gate stack"))
    source = _outer(f"print({chr(10).join(printed)!r})")
    output = _inner_pytest(tmp_path, source)
    assert all(line in output for line in printed)
    backend = GREEN.index(header("Backend tests with coverage (13 services)"))
    first_result = next(
        i for i in range(backend, len(GREEN)) if gs.parse_pytest_summary(GREEN[i]) is not None
    )
    lines = GREEN[: first_result + 1] + output + GREEN[first_result + 1 :]
    text = summary(lines)
    assert "The log holds" not in text
    assert set(row_status(text).values()) == {"ok"}
    for title, cells in GREEN_COUNTS.items():
        if title.startswith("Backend"):
            cells = "23646 1 0 342 17 pytest sessions"
        assert counts_and_notes(text, title) == f"not recorded {cells}", title
    assert (
        "Test executions: 33111 passed, 1 failed, 0 errors, 434 skipped across 53 pytest "
        "sessions and 2 vitest runs"
    ) in text.splitlines()


def test_a_captured_section_with_no_closing_header_ends_at_make_s_error_line(tmp_path):
    # With `-rN` pytest prints no short test summary, so nothing but its result line
    # follows the FAILURES section; that line reads as captured output (the session
    # then has no result line), and make's error line after it ends the section, so
    # the failing target is named and a run appended to the log reads as usual.
    output = _inner_pytest(tmp_path, _outer(f"run_inner('p', {_INNER_PASSES!r})"), "-rN")
    assert not any("short test summary info" in line for line in output)
    failed = upto(GREEN, header("Contract tests")) + output + _CONTRACT_FAILED
    text = summary(failed)
    assert counts_and_notes(text, "Contract tests") == (
        "not recorded not found counts not found; 1 pytest session(s) with no result line"
    )
    assert text.splitlines()[2] == "Failing target: test-contract (Makefile:740, Error 1)"
    appended = summary(failed + GREEN).splitlines()
    assert appended[2].startswith("The log holds 2 runs of the gate")
    assert appended[:2] + appended[3:] == summary(GREEN).splitlines()


_QUIT_PRINTED = "make: *** [Makefile:12: slow] Quit (core dumped)"
_CONTRACT = "Failing target: test-contract (Makefile:740, "


@pytest.mark.parametrize(
    ("printed", "cut", "gate", "head", "reason"),
    [
        # A red plain run: the session ends with its result line, then make's lines.
        pytest.param(
            _QUIT_PRINTED,
            False,
            [
                "make[1]: *** [Makefile:740: test-contract] Error 1",
                "make: *** [Makefile:425: everything] Error 2",
            ],
            'everything FAILED in "Contract tests"',
            "Error 1",
            id="red",
        ),
        # Killed while pytest printed its FAILURES section: no result line follows.
        pytest.param(
            _QUIT_PRINTED,
            True,
            [
                "make[1]: *** [Makefile:740: test-contract] Terminated",
                "make: *** [Makefile:425: everything] Error 143",
            ],
            'everything INTERRUPTED (signal 15, SIGTERM) during "Contract tests"',
            "Terminated",
            id="killed",
        ),
        # Under the wrapper the gate is make[1]: a printed make[1] line is at its level.
        pytest.param(
            _QUIT_PRINTED.replace("make:", "make[1]:"),
            False,
            _CONTRACT_FAILED,
            'everything FAILED in "Contract tests"',
            "Error 1",
            id="red-under-the-wrapper",
        ),
    ],
)
def test_a_make_line_a_failing_test_prints_is_neither_the_verdict_nor_the_failing_step(
    tmp_path, printed, cut, gate, head, reason
):
    # A make error line ends a captured section and is read, so one a test printed
    # is read too. The verdict comes from the gate's own line, the last one, and a
    # step is a line below the gate's level, so neither is the printed `slow`.
    output = _inner_pytest(tmp_path, _outer(f"print({printed!r})"))
    assert printed in output
    if cut:
        output = output[: output.index(printed) + 2]
    lines = summary(upto(GREEN, header("Contract tests")) + output + gate).splitlines()
    assert lines[1].startswith(f"=== Gate summary: {head} (summarized from a log"), lines[1]
    assert lines[2] == f"{_CONTRACT}{reason})"
    assert not any(line.startswith("Failed afterwards") or "slow" in line for line in lines)


def test_a_pytest_result_line_outside_a_pytest_phase_is_not_counted():
    # A lint step or the vitest phase printing a line shaped like pytest's result
    # line adds no session and no count, to its own row or to the totals line.
    stray = "========== 3 passed, 1 failed in 0.10s =========="
    lines = list(GREEN)
    for title in ("Frontend tests with coverage", "Linting Python"):
        lines.insert(lines.index(header(title)) + 1, stray)
    text = summary(lines)
    assert counts_and_notes(text, "Frontend tests with coverage") == "not recorded 4011 0 0 0"
    assert counts_and_notes(text, "Linting Python") == "not recorded"
    assert (
        "Test executions: 33110 passed, 0 failed, 0 errors, 434 skipped across 52 pytest "
        "sessions and 2 vitest runs"
    ) in text.splitlines()


def test_a_q_session_inside_a_multi_session_phase_is_counted():
    # One backend session turned into `-q` output: no `test session starts` line, a
    # result line with no `=` separators. The phase still holds 16 sessions.
    backend = header("Backend tests with coverage (13 services)")
    starts = [
        i
        for i in range(GREEN.index(backend), GREEN.index(header("Live LDAP auth tests")))
        if "test session starts" in GREEN[i]
    ]
    start = starts[1]
    result = next(i for i in range(start + 1, len(GREEN)) if " in " in GREEN[i])
    quiet = GREEN[result].strip("= ")
    assert gs.parse_pytest_summary(quiet) == gs.parse_pytest_summary(GREEN[result]) != {}
    lines = GREEN[:start] + GREEN[start + 1 : result] + [quiet] + GREEN[result + 1 :]
    text = summary(lines)
    assert counts_and_notes(text, "Backend tests with coverage (13 services)") == (
        "not recorded 23645 0 0 342 16 pytest sessions"
    )
    assert (
        "Test executions: 33110 passed, 0 failed, 0 errors, 434 skipped across 52 pytest "
        "sessions and 2 vitest runs"
    ) in text.splitlines()


@pytest.mark.parametrize(
    ("line", "counts"),
    [
        ("5 passed in 0.10s", {"passed": 5}),
        (
            "1 failed, 365 passed, 7 skipped, 3 deselected in 648.00s (0:10:47)",
            {"failed": 1, "passed": 365, "skipped": 7, "deselected": 3},
        ),
        ("2 errors, 1 warning in 0.20s", {"errors": 2, "warnings": 1}),
        ("1 error, 3 warnings in 0.20s", {"errors": 1, "warnings": 3}),
        ("1 xfailed, 1 xpassed, 1 rerun in 1.00s", {"xfailed": 1, "xpassed": 1, "rerun": 1}),
        ("no tests ran in 0.01s", {}),
    ],
)
def test_q_summary_lines_are_read_kind_by_kind(line, counts):
    assert gs.parse_pytest_summary(line) == counts


@pytest.mark.parametrize(
    "line",
    [
        "added 3 packages in 12s",
        "3 packages in 12s",
        "added 1234 packages, and audited 1235 packages in 12s",
        "5 passed, 2 packages in 1.00s",
        "5 subtests passed in 0.10s",
        "5 Passed in 0.10s",
        "  5 passed in 0.10s",
        "5 passed in 0.10s, then more",
        "5 passed",
        "Done: 5 passed in 0.10s",
    ],
)
def test_lines_that_only_look_like_a_q_summary_are_refused(line):
    assert gs.parse_pytest_summary(line) is None


@pytest.mark.parametrize(
    ("line", "refused"),
    [
        # The shape of a `-q` result line, refused only for a kind not in the list.
        ("3 passed, 2 subtests passed in 0.40s", True),
        ("5 subtests passed in 0.10s", True),
        ("5 passed, 2 packages in 1.00s", True),
        # Read, so not refused.
        ("5 passed in 0.10s", False),
        ("=== 3 passed, 2 subtests passed in 0.40s ===", False),
        # Not the shape at all.
        ("added 3 packages in 12s", False),
        ("5 Passed in 0.10s", False),
        ("  5 passed in 0.10s", False),
        ("5 passed", False),
        ("Done: 5 passed in 0.10s", False),
        ("=== 5 passed, lots skipped in 1.00s ===", False),
    ],
)
def test_a_q_shaped_line_refused_for_its_kind_is_told_apart(line, refused):
    assert gs.quiet_line_refused(line) is refused


UNREAD = "1 -q result line(s) not read (unknown kind)"


def test_a_q_result_line_with_an_unknown_kind_is_noted_on_its_phase_not_dropped():
    # One backend session (94 passed) turned into `-q` output that names a plugin's
    # kind: the line is not read, and the phase says so instead of quietly showing
    # 15 sessions.
    backend = header("Backend tests with coverage (13 services)")
    start = next(i for i in range(GREEN.index(backend), len(GREEN)) if "94 passed" in GREEN[i]) - 1
    assert "test session starts" in GREEN[start]
    quiet = "94 passed, 2 subtests passed in 10.80s"
    lines = GREEN[:start] + [quiet] + GREEN[start + 2 :]
    text = summary(lines)
    assert counts_and_notes(text, "Backend tests with coverage (13 services)") == (
        f"not recorded 23551 0 0 342 15 pytest sessions; {UNREAD}"
    )
    # The only result of a one-session phase: no counts, and the reason shown.
    contract = GREEN.index(header("Contract tests"))
    integration = GREEN.index(header("Integration tests"))
    lines = GREEN[: contract + 1] + ["12 passed, 1 subtests passed in 0.75s"] + GREEN[integration:]
    text = summary(lines)
    assert counts_and_notes(text, "Contract tests") == (
        f"not recorded not found no test results found; {UNREAD}"
    )
    # Outside a pytest phase the line is nothing to the summary.
    frontend = GREEN.index(header("Frontend tests with coverage"))
    lines = (
        GREEN[: frontend + 1] + ["12 passed, 1 subtests passed in 0.75s"] + GREEN[frontend + 1 :]
    )
    assert counts_and_notes(summary(lines), "Frontend tests with coverage") == (
        "not recorded 4011 0 0 0"
    )


def test_failed_lines_are_read_only_in_the_short_test_summary():
    lines = [
        header("Contract tests"),
        "=" * 20 + " test session starts " + "=" * 20,
        "FAILED tests/contract/test_printed.py::test_x - printed by a test, not pytest",
        "=" * 20 + " short test summary info " + "=" * 20,
        "FAILED tests/contract/test_y.py::test_y - assert 1 == 2",
        "=" * 20 + " 1 failed, 4 passed in 1.00s " + "=" * 20,
        "FAILED tests/contract/test_after.py::test_z - printed after the result line",
        "make[1]: *** [Makefile:740: test-contract] Error 1",
        "make: *** [Makefile:425: everything] Error 2",
    ]
    text = summary(lines)
    lines_out = text.splitlines()
    first = lines_out.index("First failures:")
    assert lines_out[first + 1 : first + 3] == ["  FAILED tests/contract/test_y.py::test_y", ""]


def test_seeded_skip_counts_are_summed_and_the_exempt_block_ends_at_a_line_not_indented():
    lines = upto(GREEN, header(SEEDED)) + [
        "exempt (seeded_skip_ok):",
        "  tests/e2e/test_a.py::test_a: Skipped: env gate",
        " one space: not an entry, and the block ends here",
        "  tests/e2e/test_b.py::test_b: Skipped: after the block",
        "HERD_E2E_REQUIRE_NO_SKIP=1: 2 test(s) skipped on a seeded stack:",
        "HERD_E2E_REQUIRE_NO_SKIP=1: 3 test(s) skipped on a seeded stack:",
        "=" * 18 + " 370 passed, 6 skipped in 1.00s " + "=" * 18,
    ]
    assert counts_and_notes(summary(lines), SEEDED) == (
        "not recorded 370 0 0 6 1 exempt (seeded_skip_ok); 5 non-exempt skip(s)"
    )


def test_the_totals_line_counts_the_vitest_runs_the_rows_show():
    one = upto(GREEN, header("Frontend tests in a non-UTC time zone"), inclusive=False)
    text = summary(one)
    assert text.splitlines()[-2].endswith("across 19 pytest sessions and 1 vitest runs")
    # Two `Tests` lines in one vitest phase are two runs, noted on the row.
    tests_line = next(line for line in one if line.strip().startswith("Tests "))
    text = summary([*one, tests_line])
    assert counts_and_notes(text, "Frontend tests with coverage") == (
        "not recorded 8022 0 0 0 2 vitest runs"
    )
    assert text.splitlines()[-2].endswith("across 19 pytest sessions and 2 vitest runs")


def test_the_user_count_is_the_first_ramp_target_locust_logs():
    ramp = next(line for line in GREEN if "Ramping to 20 users" in line)
    lines = list(GREEN)
    lines.insert(lines.index(ramp) + 1, ramp.replace("Ramping to 20 users", "Ramping to 3 users"))
    assert LOAD_LINE in summary(lines).splitlines()


# --- Killed, broken, and appended logs ----------------------------------------------


@pytest.mark.parametrize(
    ("reason", "signum", "name"),
    [
        ("Error 143", 15, "SIGTERM"),
        ("Error 130", 2, "SIGINT"),
        ("Error 137", 9, "SIGKILL"),
        ("Error 129", 1, "SIGHUP"),
        ("Error 131", 3, "SIGQUIT"),
        ("Terminated", 15, "SIGTERM"),
        ("Interrupt", 2, "SIGINT"),
        ("Killed", 9, "SIGKILL"),
        ("Hangup", 1, "SIGHUP"),
        ("Quit", 3, "SIGQUIT"),
        # Make adds the kernel's core-dumped flag; with a core pattern that pipes to a
        # crash handler the flag is set even when no core file is written.
        ("Quit (core dumped)", 3, "SIGQUIT"),
    ],
)
def test_a_log_of_a_killed_gate_reads_interrupted_with_the_signal(reason, signum, name):
    # A group signal to a plain `make everything`: the step dies, the trap tears the
    # stack down, and the gate's own line reports the shell's 128 plus N.
    lines = upto(GREEN, header(UNSEEDED)) + [
        "make[1]: *** [Makefile:740: test-e2e] Terminated",
        "Terminated",
        "",
        header("Tearing down ephemeral gate stack"),
        f"make: *** [Makefile:425: everything] {reason}",
    ]
    text = summary(lines)
    assert text.splitlines()[1] == (
        f"=== Gate summary: everything INTERRUPTED (signal {signum}, {name}) during "
        '"E2E tests (unseeded, empty_stack only)" '
        "(summarized from a log; times and exit status not recorded) ==="
    )
    assert text.splitlines()[2] == "Failing target: test-e2e (Makefile:740, Terminated)"
    assert row_status(text)[UNSEEDED] == "INTERRUPTED"


@pytest.mark.parametrize(
    "reason", ["Error 2", "Error 1", "Error 128", "Error 144", "Aborted (core dumped)"]
)
def test_a_gate_line_with_any_other_error_reads_failed(reason):
    lines = upto(GREEN, header(UNSEEDED)) + [f"make: *** [Makefile:425: everything] {reason}"]
    assert (
        summary(lines)
        .splitlines()[1]
        .startswith(f'=== Gate summary: everything FAILED in "{UNSEEDED}"')
    )


_LOST = "*** wait: No child processes.  Stop."


def _lost_child_log(make: str, gate_line: str, lost: str = _LOST) -> list[str]:
    # A group signal reached the e2e phase's make while it waited for its child, the
    # wait found the child already reaped, and make stopped with status 2: its two
    # lines, then the trap's teardown, then the gate's line with the shell's status.
    return upto(GREEN, header(UNSEEDED)) + [
        f"{make}: {lost}",
        f"{make}: *** Waiting for unfinished jobs....",
        f"{make}: {lost}",
        "",
        header("Tearing down ephemeral gate stack"),
        gate_line,
    ]


_FAILED_E2E_FROM_A_LOG = (
    '=== Gate summary: everything FAILED in "E2E tests (unseeded, empty_stack only)" '
    "(summarized from a log; times and exit status not recorded) ==="
)


def test_the_lost_child_note_is_make_s_line_and_says_what_it_means():
    assert gs.MAKE_LOST_CHILD_NOTE == (
        "Note: make printed `*** wait: No child processes.  Stop.`, which GNU make prints "
        "when a signal reaches it while it waits for a child, so the gate was probably "
        "interrupted; no line of the gate's own make names a signal."
    )


@pytest.mark.parametrize(
    ("make", "gate_line", "wrapper_line"),
    [
        ("make[1]", "make: *** [Makefile:425: everything] Error 2", None),
        ("make", "make: *** [Makefile:425: everything] Error 2", None),
        # A wrapper log: the gate's make is make[1], and the outer make's line follows.
        (
            "make[2]",
            "make[1]: *** [Makefile:425: everything] Error 2",
            "make: *** [Makefile:502: everything-withsummary] Error 143",
        ),
    ],
    ids=["sub-make", "top-level make", "wrapper log"],
)
def test_make_s_lost_child_line_keeps_a_log_failed_and_adds_the_note(make, gate_line, wrapper_line):
    # The log names no signal, so the summary says what it saw: FAILED, with the note.
    lines = _lost_child_log(make, gate_line)
    if wrapper_line:
        lines += ["", wrapper_line]
    text = summary(lines).splitlines()
    assert text[1] == _FAILED_E2E_FROM_A_LOG
    assert text[2] == "Failing target: everything (Makefile:425, Error 2)"
    assert text[3] == gs.MAKE_LOST_CHILD_NOTE
    assert text[4] == ""
    assert row_status("\n".join(text))[UNSEEDED] == "FAILED"


@pytest.mark.parametrize(
    "lines",
    [
        # No lost-child line: a plain failure.
        [*upto(GREEN, header(UNSEEDED)), "make: *** [Makefile:425: everything] Error 2"],
        # Not make's exact text (one space before `Stop.`, or another make message).
        _lost_child_log(
            "make[1]", "make: *** [Makefile:425: everything] Error 2", _LOST.replace(".  ", ". ")
        ),
        _lost_child_log(
            "make[1]",
            "make: *** [Makefile:425: everything] Error 2",
            "*** wait: Interrupted system call.  Stop.",
        ),
        # Not a make line at all.
        _lost_child_log("pytest[1]", "make: *** [Makefile:425: everything] Error 2"),
    ],
    ids=["no line", "one space", "other wait error", "not make"],
)
def test_a_failed_log_without_make_s_lost_child_line_gets_no_note(lines):
    text = summary(lines).splitlines()
    assert text[1] == _FAILED_E2E_FROM_A_LOG
    assert text[2] == "Failing target: everything (Makefile:425, Error 2)"
    assert text[3] == ""
    assert gs.MAKE_LOST_CHILD_NOTE not in text


def _note_block(lines: list[str]) -> list[str]:
    """The summary's lines after its head, up to the blank line before the table: the
    failing target, the first failures, and the note, when there are any."""
    return lines[2 : lines.index("", 2)]


def _gate_lost_child_log(gate_make: str, lost: str = _LOST) -> list[str]:
    # A group signal reached the gate's own make while it waited for the stack line's
    # shell, the wait found the shell already reaped, and make stopped with status 2
    # after its three lines, printing no line for the gate.
    return upto(GREEN, header(UNSEEDED)) + [
        "make[2]: *** [Makefile:740: test-e2e] Terminated",
        "Terminated",
        "",
        header("Tearing down ephemeral gate stack"),
        f"{gate_make}: {lost}",
        f"{gate_make}: *** Waiting for unfinished jobs....",
        f"{gate_make}: {lost}",
    ]


_E2E_CUT_FROM_A_LOG = (
    "=== Gate summary: everything INCOMPLETE: the log ends during "
    '"E2E tests (unseeded, empty_stack only)" '
    "(summarized from a log; times and exit status not recorded) ==="
)
_WRAPPER_ERROR_2 = "make: *** [Makefile:502: everything-withsummary] Error 2"


def test_a_log_ending_in_the_gate_s_own_lost_child_lines_reads_incomplete_with_the_note():
    # The gate's make printed no line for the gate, so the log reads as cut short; the
    # note says why the gate probably ended.
    text = summary(_gate_lost_child_log("make")).splitlines()
    assert text[1] == _E2E_CUT_FROM_A_LOG
    assert text[2:4] == [gs.MAKE_LOST_CHILD_NOTE, ""]
    assert row_status("\n".join(text))[UNSEEDED] == "incomplete"


def test_a_wrapper_log_whose_only_gate_level_line_is_the_wrapper_s_reads_failed_with_the_note():
    # Under the wrapper the gate's make is make[1]; the runner exits with its 2, and the
    # outer make's line, the only gate-level line, reads `Error 2`.
    text = summary([*_gate_lost_child_log("make[1]"), "", _WRAPPER_ERROR_2]).splitlines()
    assert text[1] == _FAILED_E2E_FROM_A_LOG
    assert _note_block(text) == [
        "Failing target: test-e2e (Makefile:740, Terminated)",
        gs.MAKE_LOST_CHILD_NOTE,
    ]
    assert row_status("\n".join(text))[UNSEEDED] == "FAILED"


@pytest.mark.parametrize(
    "lines",
    [
        # Cut short, with no lost-child line: a gate still running, or killed by SIGKILL.
        upto(GREEN, header(UNSEEDED)),
        [*upto(GREEN, header(UNSEEDED)), "make[2]: *** [Makefile:740: test-e2e] Terminated"],
        # Not make's exact text.
        _gate_lost_child_log("make", _LOST.replace(".  ", ". ")),
        _gate_lost_child_log("make", "*** wait: Interrupted system call.  Stop."),
    ],
    ids=["cut", "cut after a step's line", "one space", "other wait error"],
)
def test_a_log_cut_short_without_make_s_lost_child_line_reads_incomplete_with_no_note(lines):
    text = summary(lines).splitlines()
    assert text[1] == _E2E_CUT_FROM_A_LOG
    assert text[2] == ""
    assert gs.MAKE_LOST_CHILD_NOTE not in text


def test_a_wrapper_log_without_make_s_lost_child_line_reads_failed_with_no_note():
    lines = [*upto(GREEN, header(UNSEEDED)), "", _WRAPPER_ERROR_2]
    text = summary(lines).splitlines()
    assert text[1] == _FAILED_E2E_FROM_A_LOG
    assert gs.MAKE_LOST_CHILD_NOTE not in text


_PRINTED_LOST = f"make[3]: {_LOST}"


@pytest.mark.parametrize("cut", [False, True], ids=["failed", "cut in its captured output"])
def test_make_s_lost_child_line_in_a_failing_test_s_captured_output_adds_no_note(tmp_path, cut):
    # pytest shows a failing test's output in its FAILURES section, and nothing there
    # is read: the line a test printed is not make's own, in a log that then failed
    # with `Error <n>` or that ends inside that section.
    output = _inner_pytest(tmp_path, _outer(f"print({_PRINTED_LOST!r})"))
    assert _PRINTED_LOST in output
    gate = _CONTRACT_FAILED
    if cut:
        output, gate = output[: output.index(_PRINTED_LOST) + 1], []
    text = summary(upto(GREEN, header("Contract tests")) + output + gate).splitlines()
    reading = "INCOMPLETE: the log ends during" if cut else "FAILED in"
    assert text[1].startswith(f'=== Gate summary: everything {reading} "Contract tests" '), text
    assert gs.MAKE_LOST_CHILD_NOTE not in text


@pytest.mark.parametrize(
    ("reason", "signum", "name"), [("Error 130", 2, "SIGINT"), ("Terminated", 15, "SIGTERM")]
)
def test_a_gate_line_that_names_the_signal_reads_interrupted_with_no_note(reason, signum, name):
    lines = _lost_child_log("make[1]", f"make: *** [Makefile:425: everything] {reason}")
    text = summary(lines).splitlines()
    assert text[1].startswith(
        f"=== Gate summary: everything INTERRUPTED (signal {signum}, {name}) "
    )
    assert gs.MAKE_LOST_CHILD_NOTE not in text


@pytest.mark.parametrize(("signum", "name"), [(15, "SIGTERM"), (2, "SIGINT"), (1, "SIGHUP")])
def test_the_runner_reads_interrupted_when_it_sent_a_signal_on_whatever_the_gate_s_status(
    signum, name
):
    # The runner sent the signal on, so it knows the gate was interrupted, even when
    # the gate's make lost its child and every line of the gate reads `Error 2`. Its
    # exit status (the gate's make dies by the signal it got, or stops with 2) does not
    # change the reading.
    lines = _lost_child_log("make[1]", "make: *** [Makefile:425: everything] Error 2")
    for status in (128 + gs.SENT_AS.get(signum, signum), 2):
        outcome = gs.Outcome(exit_status=status, signal=signum, started_at=0.0, ended_at=60.0)
        text = summary(lines, outcome).splitlines()
        sent_as = ", sent to the gate as SIGTERM" if signum == 1 else ""
        assert text[1] == (
            f"=== Gate summary: everything INTERRUPTED (signal {signum}, {name}{sent_as}) "
            f'during "E2E tests (unseeded, empty_stack only)" after 0:01:00 (exit {status}) ==='
        )
        assert text[2] == "Failing target: everything (Makefile:425, Error 2)"
        assert text[3] == ""
        assert row_status("\n".join(text))[UNSEEDED] == "INTERRUPTED"


STACK_UP = "Starting ephemeral stack for integration + e2e + load"


def test_a_failing_teardown_is_listed_after_the_failure_never_as_its_caller():
    lines = upto(GREEN, header(STACK_UP)) + [
        "make[2]: *** [Makefile:570: _master-stack-up] Error 1",
        "",
        header("Tearing down ephemeral gate stack"),
        "make[2]: *** [Makefile:585: _master-stack-down] Error 1",
        "make[1]: *** [Makefile:425: everything] Error 2",
    ]
    text = summary(lines, gs.Outcome(exit_status=2, started_at=0.0, ended_at=1.0), {})
    assert text.splitlines()[1].startswith(f'=== Gate summary: everything FAILED in "{STACK_UP}"')
    assert text.splitlines()[2:4] == [
        "Failing target: _master-stack-up (Makefile:570, Error 1)",
        "Failed afterwards: _master-stack-down (Makefile:585, Error 1)",
    ]


def test_a_step_failing_after_the_skipped_load_phase_is_named_not_the_load_phase():
    no_load = _no_load_run()
    lines = no_load[: no_load.index(header(DRAIN_PURPOSE))] + [
        "make[2]: *** [Makefile:770: test-e2e-stop] Error 1",
        "",
        header("Tearing down ephemeral gate stack"),
        "make[1]: *** [Makefile:425: everything] Error 2",
    ]
    text = summary(lines, gs.Outcome(exit_status=2, started_at=0.0, ended_at=1.0), {})
    assert text.splitlines()[1] == (
        '=== Gate summary: everything FAILED in "test-e2e-stop" (after the skipped '
        '"Load / stress tests") after 0:00:01 (exit 2) ==='
    )
    assert text.splitlines()[2] == "Failing target: test-e2e-stop (Makefile:770, Error 1)"
    statuses = row_status(text)
    assert statuses["Load / stress tests"] == "skipped"
    assert statuses[TAKE_OFF_MOCK] == "not run"
    assert "Load: skipped" in text.splitlines()


def test_a_failing_recipe_line_of_the_gate_itself_is_named():
    lines = upto(GREEN, header("Checking uv.lock is in sync (fails instead of rewriting it)")) + [
        "error: The lockfile at `uv.lock` needs to be updated",
        "make: *** [Makefile:374: everything] Error 1",
    ]
    text = summary(lines)
    assert text.splitlines()[2] == "Failing target: everything (Makefile:374, Error 1)"


def test_a_log_holding_two_runs_is_summarized_for_the_last_one():
    second = upto(GREEN, header(UNSEEDED))
    lines = GREEN + ["", "rm -rf frontend/coverage"] + second
    text = summary(lines)
    assert text.splitlines()[1:3] == [
        "=== Gate summary: everything INCOMPLETE: the log ends during "
        '"E2E tests (unseeded, empty_stack only)" (summarized '
        "from a log; times and exit status not recorded) ===",
        "The log holds 2 runs of the gate, one appended after another; this summary is of "
        "the last one.",
    ]
    assert counts_and_notes(text, "Backend tests with coverage (13 services)") == (
        "not recorded 23645 0 0 342 16 pytest sessions"
    )
    statuses = row_status(text)
    assert statuses[UNSEEDED] == "incomplete"
    assert statuses["Load / stress tests"] == "not run"
    assert "Load: not run" in text.splitlines()


_LOCUST_PRODUCER = """
import json
import locust
from locust.stats import RequestStats, get_percentile_stats_summary, get_stats_summary

stats = RequestStats()
for n in range(40):
    stats.log_request("GET", "/api/a", 10 + n, 0)
periodic = get_stats_summary(stats, current=True)
for n in range(60):
    stats.log_request("POST", "/api/b", 100 + 7 * n, 0)
for _ in range(3):
    stats.log_error("POST", "/api/b", RuntimeError("refused"))
    # 5049 ms: the request table prints it as is, the percentile table rounds it to
    # 5000, so a summary that took its max from the percentiles would read 5000.
    stats.log_request("POST", "/api/b", 5049, 0)
total = stats.total
print(json.dumps({
    "version": locust.__version__,
    "periodic": periodic,
    "final": get_stats_summary(stats, current=False),
    "percentiles": get_percentile_stats_summary(stats),
    "expected": {
        "reqs": str(total.num_requests),
        "fails": str(total.num_failures),
        "pct": "%.2f" % (total.fail_ratio * 100),
        "rps": "%.2f" % total.total_rps,
        "median": total.get_response_time_percentile(0.5),
        "p95": total.get_response_time_percentile(0.95),
        "p99": total.get_response_time_percentile(0.99),
        "p100": total.get_response_time_percentile(1.0),
        "max": "%d" % total.max_response_time,
    },
}))
"""


def test_locust_s_own_tables_are_read_after_the_shutdown_line_only():
    run = subprocess.run(
        [sys.executable, "-c", _LOCUST_PRODUCER],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    made = json.loads(run.stdout.strip().splitlines()[-1])
    expected = made["expected"]
    assert expected["fails"] == "3" and expected["reqs"] == "103"
    assert (expected["max"], expected["p100"]) == ("5049", 5000)
    log = "[2026-12-01 23:38:14,923] host/INFO/locust.main: "
    lines = upto(GREEN, header("Load / stress tests"))
    lines += [
        f"{log}Starting Locust {made['version']}",
        f"{log}Run time limit set to 60 seconds",
        "[2026-12-01 23:38:14,924] host/INFO/locust.runners: "
        "Ramping to 20 users at a rate of 5.00 per second",
        *made["periodic"],
        "",
        f"{log}Shutting down (exit code 1)",
        *made["final"],
        "",
        *made["percentiles"],
        "",
    ]
    text = summary(lines)
    assert (
        f"Load (locust {made['version']}, 20 users, 60 s): {expected['reqs']} requests, "
        f"{expected['fails']} failures ({expected['pct']}%), {expected['rps']} req/s; "
        f"median {expected['median']} ms, p95 {expected['p95']} ms, p99 {expected['p99']} ms, "
        f"max {expected['max']} ms (locust exit code 1)"
    ) in text.splitlines()


# --- Processes the functional tests start -------------------------------------------

# A liveness bound for one awaited condition, never a speed bound: every wait below is
# on a condition, and only a run that is stuck reaches it.
DEADLINE = 90.0
_MARKER = "GATE_SUMMARY_TEST_RUN"


def wait_until(condition, what: str, deadline: float = DEADLINE) -> None:
    end = time.monotonic() + deadline
    while not condition():
        if time.monotonic() > end:
            raise AssertionError(f"gave up after {deadline:g} s waiting for {what}\n{_report()}")
        time.sleep(0.02)


# The /proc/<pid>/status fields a stuck run is read by: what the process is doing, the
# signals pending for it (its own and its group's), blocked, ignored, and caught, and
# how often it has slept and been preempted. A report reads them twice, 1 s apart
# (`_SAMPLE_GAP`), so an involuntary count that rose between the two samples shows a
# process that is runnable and not getting the processor, and a process asleep the
# whole second shows no change.
_STATUS_FIELDS = (
    "PPid",
    "State",
    "SigPnd",
    "ShdPnd",
    "SigBlk",
    "SigIgn",
    "SigCgt",
    "voluntary_ctxt_switches",
    "nonvoluntary_ctxt_switches",
)
# The tail of each started process's output that a report shows.
_OUTPUT_TAIL = 4000
# The seconds between a report's two samples of the same processes.
_SAMPLE_GAP = 1.0
# Where a process's kernel wait channel is read (a test points it at a file that
# cannot be read).
_WCHAN_PATH = "/proc/{pid}/wchan"


def _shown(word: str) -> str:
    """An argument as a row shows it: as it is when it holds only characters a shell
    word needs no quoting for, else quoted by `repr` (so a newline cannot end the row),
    and cut to its first 80 characters with `...` (the stand-ins pass their Python
    source as one argument)."""
    if len(word) > 80:
        word = word[:80] + "..."
    return word if re.fullmatch(r"[\w@%+=:,./-]+", word) else repr(word)


def _process_row(pid: int, token: str) -> str | None:
    """One line on a process: its pid, the `_STATUS_FIELDS`, where in the kernel it
    sleeps (`wchan`, `?` when it cannot be read), and its command line (`_shown`);
    None for a process gone meanwhile, or for a pid that no longer holds the test's
    marker once read (a pid reused between the listing and the reads)."""
    try:
        # A process name can hold bytes that are not UTF-8.
        status = Path(f"/proc/{pid}/status").read_bytes().decode("utf-8", errors="replace")
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    try:
        wchan = Path(_WCHAN_PATH.format(pid=pid)).read_text(errors="replace").strip() or "-"
    except OSError:
        wchan = "?"
    if not _holds_marker(pid, token):
        return None
    fields = dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)
    values = " ".join(f"{name}={fields.get(name, '?').strip()}" for name in _STATUS_FIELDS)
    # The command line ends with a NUL, so the last piece is empty. A zombie's command
    # line is empty, but so is its environment, so the marker scan never lists one and
    # the check above drops a process that died after the listing.
    words = [_shown(arg.decode("utf-8", errors="replace")) for arg in argv[:-1]]
    return f"{pid} {values} wchan={wchan} {' '.join(words) or '(no command line)'}"


def _process_table(token: str) -> str:
    """Every process of a test still running, one `_process_row` each, by pid."""
    rows = [row for pid in sorted(_marked_processes(token)) if (row := _process_row(pid, token))]
    return "\n".join(rows) if rows else "(none)"


# The Processes of the tests running now, so a wait that gives up can report them.
_LIVE: list[Processes] = []


def _live_state() -> str:
    """What a wait that gives up reports, for each Processes of the running test: its
    processes still running (`_process_table`), the same processes again `_SAMPLE_GAP`
    seconds later, then the tail of each started process's standard output and, when
    not empty, of its standard error, so a CI failure tells a process starved of CPU
    from one asleep on a state that never came, and shows how far the run got (issue
    #2046)."""
    live = list(_LIVE)
    first = [_process_table(started.token) for started in live]
    if live:
        time.sleep(_SAMPLE_GAP)
    parts = []
    for started, table in zip(live, first, strict=True):
        parts.append(f"processes still running:\n{table}")
        later = _process_table(started.token)
        parts.append(f"the same processes {_SAMPLE_GAP:g} s later:\n{later}")
        for run in started.started:
            parts.append(f"output of {run.proc.args!r:.200}:\n{run.text()[-_OUTPUT_TAIL:]}")
            if run.err.exists() and (err := run.err.read_bytes()):
                tail = err.decode("utf-8", errors="replace")[-_OUTPUT_TAIL:]
                parts.append(f"standard error of {run.proc.args!r:.200}:\n{tail}")
    return "\n\n".join(parts)


def _report() -> str:
    """`_live_state`, or, when it raises, a line naming the exception: the report
    never replaces the message of the wait that gave up."""
    try:
        return _live_state()
    except Exception as error:
        return f"(report failed: {type(error).__name__}: {error})"


def _holds_marker(pid: int, token: str) -> bool:
    """Whether the process's environment holds this test's marker."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as environ:
            return f"{_MARKER}={token}".encode() in environ.read().split(b"\0")
    except OSError:
        return False


def _marked_processes(token: str) -> list[int]:
    """The processes whose environment holds this test's marker."""
    return [
        int(entry)
        for entry in os.listdir("/proc")
        if entry.isdigit() and _holds_marker(int(entry), token)
    ]


def _process_state(pid: int) -> tuple[str, int]:
    """The process's state letter and its count of voluntary context switches: a
    process asleep in `wait` switches once more only when something wakes it."""
    with open(f"/proc/{pid}/stat") as stat:
        state = stat.read().rpartition(")")[2].split()[0]
    with open(f"/proc/{pid}/status") as status:
        (switches,) = [
            int(line.split()[1]) for line in status if line.startswith("voluntary_ctxt_switches:")
        ]
    return state, switches


def _asleep_in(pid: int) -> dict[str, str]:
    """The kernel function each thread of the process sleeps in, by thread id, when the
    process sleeps until something wakes it: its state is `S` and every thread is off the
    processor, in a function `wchan` names; empty when it does not. The state alone is
    not enough: a process shows `S` a moment before it gives the processor up (longer
    when it is preempted there), and that sleep is not yet in its count of voluntary
    context switches; `wchan` reads `0` until it is off the processor."""
    try:
        threads = {
            task.name: (task / "wchan").read_text().strip()
            for task in Path(f"/proc/{pid}/task").iterdir()
        }
        asleep = _process_state(pid)[0] == "S" and not {"", "0"} & set(threads.values())
    except OSError:
        return {}
    return threads if asleep else {}


def _ended(pid: int) -> bool:
    try:
        return _process_state(pid)[0] in ("Z", "X")
    except OSError:
        return True


def _see_signal_handled(pid: int, send: Callable[[], None], what: str) -> None:
    """Calls `send`, which leads to a signal the process has a handler for, and waits
    until the handler has run, or until the process has ended (a defect the caller's own
    assertions then name). The process must sleep where nothing but a signal wakes it
    until the test lets it go on (a shell in `wait` on a held step, the runner in `wait` on
    the gate or in its drain), so its count of voluntary context switches rising, and
    every thread asleep again where it was, is the handler run to its end; a handler that
    itself sleeps does so somewhere else."""
    before: dict[str, str] = {}

    def asleep() -> bool:
        before.update(_asleep_in(pid))
        return bool(before)

    wait_until(asleep, f"process {pid} to sleep before the signal: {what}")
    switches = _process_state(pid)[1]
    send()
    wait_until(
        lambda: _ended(pid) or (_asleep_in(pid) == before and _process_state(pid)[1] > switches),
        what,
    )


@contextlib.contextmanager
def _stopped(pid: int) -> Iterator[Callable[[], None]]:
    """Holds the process stopped (SIGSTOP), and its state seen so, for the block or until
    the block calls what it is given, which lets the process go on."""

    def go_on() -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGCONT)

    os.kill(pid, signal.SIGSTOP)
    try:
        wait_until(lambda: _process_state(pid)[0] == "T", f"process {pid} to stop")
        yield go_on
    finally:
        go_on()


@dataclass
class Started:
    proc: subprocess.Popen
    out: Path
    err: Path

    def output(self) -> bytes:
        return self.out.read_bytes()

    def text(self) -> str:
        return self.output().decode("utf-8", errors="replace")

    def wait_for(self, needle: str, what: str | None = None) -> None:
        wait_until(
            lambda: needle in self.text() or self.proc.poll() is not None,
            what or repr(needle),
        )
        assert needle in self.text(), f"exited {self.proc.returncode} before {needle!r}"

    def wait(self) -> int:
        try:
            return self.proc.wait(timeout=DEADLINE)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"still running after {DEADLINE:g} s\n{_report()}") from None


class Processes:
    """Starts a test's processes with a marker in their environment, which every
    process below them inherits (the runner hands the gate its environment unchanged
    and make only adds to it), and at the end kills every process that holds the
    marker, whether the test passed or failed: the gate runs in a session of its own,
    so it is not reached through the runner. Each starts with the gate's signals at
    their defaults (`_default_signals`), whatever the test process inherited."""

    def __init__(self, tmp_path: Path):
        self.token = uuid.uuid4().hex
        self.env = {
            k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")
        }
        self.env[_MARKER] = self.token
        self.tmp_path = tmp_path
        self.popens: list[subprocess.Popen] = []
        self.started: list[Started] = []
        self.files = []
        _LIVE.append(self)

    def _file(self, name: str, mode: str):
        handle = open(self.tmp_path / name, mode)
        self.files.append(handle)
        return handle

    def start(self, args, **kwargs) -> Started:
        n = len(self.popens)
        out, err = self.tmp_path / f"out-{n}.bin", self.tmp_path / f"err-{n}.bin"
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        kwargs.setdefault("stdout", self._file(out.name, "wb"))
        kwargs.setdefault("stderr", self._file(err.name, "wb"))
        kwargs.setdefault("start_new_session", True)
        kwargs.setdefault("env", self.env)
        also = kwargs.pop("preexec_fn", None)

        def prepare() -> None:
            _default_signals()
            if also is not None:
                also()

        proc = subprocess.Popen(args, preexec_fn=prepare, **kwargs)
        self.popens.append(proc)
        self.started.append(Started(proc, out, err))
        return self.started[-1]

    def finish(self) -> None:
        if self in _LIVE:
            _LIVE.remove(self)
        end = time.monotonic() + DEADLINE
        while pids := _marked_processes(self.token):
            assert time.monotonic() < end, (
                f"processes left running: {pids}\n{_process_table(self.token)}"
            )
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            time.sleep(0.02)
        for proc in self.popens:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=DEADLINE)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        for handle in self.files:
            handle.close()


@pytest.fixture
def processes(tmp_path):
    started = Processes(tmp_path)
    try:
        yield started
    finally:
        started.finish()


# --- What a wait that gives up reports (issue #2046) ----------------------------------


def _a_shell_waiting_on_a_sleep(processes: Processes) -> tuple[Started, int, int]:
    """A shell that prints a line, then waits on a `sleep 300`: (the run, the shell's
    pid, the sleep's pid), once both are asleep (`_asleep_in`), the shell in `wait` and the
    sleep in its timer (a process just started or just back from `vfork` can still be
    runnable)."""
    run = processes.start(["/bin/sh", "-c", "echo before the wait; sleep 300; echo after"])
    run.wait_for("before the wait")
    wait_until(lambda: _running(processes.token, "sleep", "300"), "the sleep")
    (sleep,) = _running_pids(processes.token, "sleep", "300")
    shell = run.proc.pid
    wait_until(lambda: _asleep_in(shell) and _asleep_in(sleep), "both to sleep")
    return run, shell, sleep


def _report_rows(report: str) -> dict[int, str]:
    """The process rows of a report, by pid."""
    return {int(m.group(1)): m.group(0) for m in re.finditer(r"^(\d+) PPid=.*$", report, re.M)}


def test_a_wait_that_gives_up_reports_every_process_of_the_test_and_its_output(processes):
    # The CI failures of issue #2046 said only `gave up after 90 s waiting for ...`:
    # nothing told a process starved of CPU from one asleep on a state that never came.
    run, shell, sleep = _a_shell_waiting_on_a_sleep(processes)
    with pytest.raises(AssertionError) as caught:
        wait_until(lambda: False, "a state that never comes", deadline=0.2)
    report = str(caught.value)
    assert report.startswith("gave up after 0.2 s waiting for a state that never comes\n")
    rows = _report_rows(report)
    assert sorted(rows) == list(rows) == sorted(_marked_processes(processes.token)), report
    assert rows[sleep].endswith(" sleep 300"), rows
    assert re.match(rf"{sleep} PPid={shell} State=S \(sleeping\) SigPnd=0+ ShdPnd=0+ ", rows[sleep])
    assert rows[shell].startswith(f"{shell} PPid={os.getpid()} State=S "), rows
    assert rows[shell].endswith(" /bin/sh -c 'echo before the wait; sleep 300; echo after'")
    for row in rows.values():
        # The field names in order, spelled out here: a test that looped over
        # `_STATUS_FIELDS` would pass with a field dropped from it.
        assert re.findall(r" (\w+)=", row) == [
            "PPid",
            "State",
            "SigPnd",
            "ShdPnd",
            "SigBlk",
            "SigIgn",
            "SigCgt",
            "voluntary_ctxt_switches",
            "nonvoluntary_ctxt_switches",
            "wchan",
        ], row
        for name in _STATUS_FIELDS:
            assert re.search(rf" {name}=[^ ?]+ ", row), (name, row)
    # Both sleep in the kernel, so each row names the kernel function it sleeps in.
    for row in rows.values():
        assert re.search(r" wchan=[a-z_][a-z0-9_.]* ", row), row
    assert f"output of {run.proc.args!r}:\nbefore the wait\n" in report


def test_a_process_that_ended_is_not_reported_and_a_finished_test_reports_nothing(
    tmp_path, processes
):
    # The shell runs on once its sleep has died, as `sleep 301`.
    run = processes.start(["/bin/sh", "-c", "echo before; sleep 300; exec sleep 301"])
    wait_until(lambda: _running(processes.token, "sleep", "300"), "the first sleep")
    (sleep,) = _running_pids(processes.token, "sleep", "300")
    os.kill(sleep, signal.SIGKILL)
    wait_until(lambda: _running(processes.token, "sleep", "301"), "the shell's own sleep")
    rows = _report_rows(_live_state())
    assert list(rows) == [run.proc.pid] and rows[run.proc.pid].endswith(" sleep 301"), rows
    # A finished test's processes are no longer reported, so a later test's report
    # holds only its own.
    (tmp_path / "other").mkdir()
    other = Processes(tmp_path / "other")
    try:
        other.start(["/bin/sh", "-c", "echo from the other test"]).wait()
        assert "from the other test" in _live_state()
    finally:
        other.finish()
    assert "from the other test" not in _live_state()
    assert other not in _LIVE and processes in _LIVE


def test_a_row_cuts_a_long_argument_and_quotes_one_a_shell_would_split(processes):
    # The stand-ins pass their Python source as one argument; a row shows its start,
    # quoted, so its newlines cannot end the row, and a plain word as it is.
    code = "import time\n" + "# padding\n" * 20 + "time.sleep(300)\n"
    run = processes.start([sys.executable, "-I", "-c", code, "plain-word_1.0"])
    wait_until(
        lambda: _running(processes.token, sys.executable, "-I", "-c", code, "plain-word_1.0"),
        "the stand-in",
    )
    row = _process_row(run.proc.pid, processes.token)
    assert row is not None and "\n" not in row
    expected = f" {_shown(sys.executable)} -I -c {code[:80] + '...'!r} plain-word_1.0"
    assert row.endswith(expected), row
    assert _shown("x" * 80) == "x" * 80 and _shown("a b") == "'a b'" and _shown("") == "''"
    assert _process_row(2**22 + 1, processes.token) is None  # above the largest pid Linux uses
    # A pid that does not hold the test's marker when read (here pytest's own, as a pid
    # reused between the listing and the reads would be) gives no row.
    assert _process_row(os.getpid(), processes.token) is None


def test_a_report_shows_the_last_4000_characters_of_each_output(processes):
    long = processes.start([sys.executable, "-I", "-c", "print('a' * 5000 + 'END')"])
    short = processes.start(["/bin/sh", "-c", "echo short"])
    assert long.wait() == 0 and short.wait() == 0
    report = _live_state()
    assert f"output of {long.proc.args!r:.200}:\n{'a' * 3996}END\n" in report, report[:300]
    assert f"output of {short.proc.args!r:.200}:\nshort\n" in report


def test_a_run_that_outlasts_its_wait_reports_its_processes(processes, monkeypatch):
    run, shell, sleep = _a_shell_waiting_on_a_sleep(processes)
    monkeypatch.setattr(sys.modules[__name__], "DEADLINE", 0.2)
    with pytest.raises(AssertionError) as caught:
        run.wait()
    report = str(caught.value)
    assert report.startswith("still running after 0.2 s\n"), report
    assert set(_report_rows(report)) == {shell, sleep}, report
    assert f"output of {run.proc.args!r}:\nbefore the wait\n" in report, report


def test_a_report_samples_the_processes_twice_one_second_apart(processes, monkeypatch):
    # One sample shows a count; two show whether it rose. An involuntary count that rose
    # between them shows a process runnable and not getting the processor.
    run, shell, sleep = _a_shell_waiting_on_a_sleep(processes)
    reads = []
    real = _process_table

    def table(token: str) -> str:
        reads.append(time.monotonic())
        return real(token)

    monkeypatch.setattr(sys.modules[__name__], "_process_table", table)
    with pytest.raises(AssertionError) as caught:
        wait_until(lambda: False, "a state that never comes", deadline=0.2)
    report = str(caught.value)
    first, header, rest = report.partition("\n\nthe same processes 1 s later:\n")
    assert header, report
    later, _, outputs = rest.partition("\n\noutput of ")
    assert first.startswith(
        "gave up after 0.2 s waiting for a state that never comes\nprocesses still running:\n"
    ), report
    assert list(_report_rows(first)) == list(_report_rows(later)) == sorted([shell, sleep])
    assert outputs.startswith(f"{run.proc.args!r}:\nbefore the wait\n"), report
    # Two reads of /proc, the second at least 1 s after the first: a lower bound,
    # which `time.sleep` keeps on any host.
    assert len(reads) == 2 and reads[1] - reads[0] >= 1.0, reads


def test_a_process_whose_name_is_not_utf8_keeps_its_row(tmp_path, processes):
    # A process's name is the file name it was started by, any bytes but `/`. Read as
    # strict text, its status raised UnicodeDecodeError in place of the wait's message.
    # The program run under that name is this Python, which runs whatever its file is
    # called; a multi-call coreutils `sleep` picks its tool by that name and exits.
    link = os.fsencode(tmp_path) + b"/\xff-python"
    os.symlink(sys.executable, link)
    code = "import time; time.sleep(300)"
    run = processes.start([link, "-I", "-S", "-c", code])
    cmdline = Path(f"/proc/{run.proc.pid}/cmdline")
    wanted = b"\x00".join([link, b"-I", b"-S", b"-c", code.encode()]) + b"\x00"
    wait_until(
        lambda: run.proc.poll() is not None or cmdline.read_bytes() == wanted, "the stand-in"
    )
    assert run.proc.poll() is None, f"exited {run.proc.returncode}: {run.err.read_bytes()!r}"
    assert b"\nName:\t\xff-python\n" in b"\n" + Path(f"/proc/{run.proc.pid}/status").read_bytes()
    with pytest.raises(AssertionError) as caught:
        wait_until(lambda: False, "a state that never comes", deadline=0.2)
    report = str(caught.value)
    assert report.startswith("gave up after 0.2 s waiting for a state that never comes\n")
    assert "report failed" not in report, report
    assert run.proc.poll() is None, f"exited {run.proc.returncode} before the report:\n{report}"
    rows = _report_rows(report)
    assert run.proc.pid in rows, report
    shown = _shown(link.decode("utf-8", errors="replace"))
    assert rows[run.proc.pid].endswith(f" {shown} -I -S -c {_shown(code)}"), report


def test_a_wchan_that_cannot_be_read_shows_a_question_mark_and_keeps_the_row(
    tmp_path, processes, monkeypatch
):
    run, shell, sleep = _a_shell_waiting_on_a_sleep(processes)
    monkeypatch.setattr(
        sys.modules[__name__], "_WCHAN_PATH", str(tmp_path / "no-such-directory" / "{pid}")
    )
    rows = _report_rows(_live_state())
    assert set(rows) == {shell, sleep}, rows
    for row in rows.values():
        assert " wchan=? " in row and " SigCgt=" in row, row


def test_a_report_that_raises_is_named_after_the_waits_own_message(processes, monkeypatch):
    def broken() -> str:
        raise RuntimeError("the report broke")

    monkeypatch.setattr(sys.modules[__name__], "_live_state", broken)
    with pytest.raises(AssertionError) as caught:
        wait_until(lambda: False, "a state that never comes", deadline=0.2)
    assert str(caught.value) == (
        "gave up after 0.2 s waiting for a state that never comes\n"
        "(report failed: RuntimeError: the report broke)"
    )
    run = processes.start(["sleep", "300"])
    monkeypatch.setattr(sys.modules[__name__], "DEADLINE", 0.2)
    with pytest.raises(AssertionError) as caught:
        run.wait()
    assert str(caught.value) == (
        "still running after 0.2 s\n(report failed: RuntimeError: the report broke)"
    )


def test_a_row_shows_an_argument_that_is_not_utf8_with_the_replacement_character(processes):
    run = processes.start([sys.executable, "-I", "-c", "import time; time.sleep(300)", b"\xff-arg"])
    cmdline = Path(f"/proc/{run.proc.pid}/cmdline")
    wait_until(lambda: cmdline.read_bytes().endswith(b"\x00\xff-arg\x00"), "the stand-in")
    row = _process_row(run.proc.pid, processes.token)
    assert row is not None and row.endswith(" 'import time; time.sleep(300)' '\ufffd-arg'"), row


def test_a_report_shows_standard_error_unless_empty_and_cuts_each_header(processes):
    code = "import sys; print('out'); sys.stderr.write('e' * 5000 + 'ERR END\\n')"
    noisy = processes.start([sys.executable, "-I", "-c", code, "x" * 300])
    merged = processes.start(
        [sys.executable, "-I", "-c", "import sys; sys.stderr.write('merged\\n')"],
        stderr=subprocess.STDOUT,
    )
    quiet = processes.start(["/bin/sh", "-c", "echo quiet"])
    master, slave = os.openpty()
    try:
        terminal = processes.start(
            ["/bin/sh", "-c", "echo to the terminal; echo also >&2"], stdout=slave, stderr=slave
        )
        for run in (noisy, merged, quiet, terminal):
            assert run.wait() == 0
    finally:
        os.close(slave)
        os.close(master)
    report = _live_state()
    # Each header names the run by the `repr` of its arguments, cut to 200 characters.
    header = repr(noisy.proc.args)[:200]
    assert len(repr(noisy.proc.args)) > 200 and repr(noisy.proc.args)[:201] not in report
    tail = "e" * 3992 + "ERR END\n"
    assert f"output of {header}:\nout\n\n\nstandard error of {header}:\n{tail}" in report, report
    assert f"output of {merged.proc.args!r}:\nmerged\n" in report
    assert f"output of {quiet.proc.args!r}:\nquiet\n" in report
    # A run whose output goes to a pseudo-terminal shows none (it is the last run).
    assert report.endswith(f"output of {terminal.proc.args!r}:\n"), report
    for run in (merged, quiet, terminal):
        assert f"standard error of {run.proc.args!r}" not in report, report


def _runner(*args: str) -> list[str]:
    return [sys.executable, "-I", str(_SCRIPT_PATH), *args]


# --- The CLI over a fake gate -----------------------------------------------------

_FAKE_GATE = r"""
import json, os, signal, subprocess, sys, time

mode, status, path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
out, err = sys.stdout.buffer, sys.stderr.buffer


def wait_for_file(name):
    # Bounded, so a test that never creates the file cannot leave this behind.
    end = time.monotonic() + 300
    while not os.path.exists(name) and time.monotonic() < end:
        time.sleep(0.02)


LATE = (
    "import os, sys, time\n"
    "gate = sys.argv[1]\n"
    "end = time.monotonic() + 300\n"
    "while os.path.exists('/proc/' + gate) and time.monotonic() < end:\n"
    "    time.sleep(0.02)\n"
    "time.sleep(2)\n"
    "sys.stdout.buffer.write(b'written after the gate exited\\n')\n"
    "sys.stdout.flush()\n"
)

# Holds the gate's output open until `<path>.go` exists, then says that it ended by itself.
LEFT_BEHIND = (
    "import os, sys, time\n"
    "end = time.monotonic() + 300\n"
    "while not os.path.exists(sys.argv[1] + '.go') and time.monotonic() < end:\n"
    "    time.sleep(0.02)\n"
    "sys.stdout.buffer.write(b'left behind, ended by itself\\n')\n"
    "sys.stdout.flush()\n"
)


if mode == "payload":
    with open(path, "rb") as source:
        data = source.read()
    lines = data.splitlines(keepends=True)
    for index, line in enumerate(lines[:-4]):
        stream = out if index % 2 == 0 else err
        stream.write(line)
        stream.flush()
    # The rest in one write: the pipe holds the tail of it when the gate exits.
    out.write(b"".join(lines[-4:]))
    out.flush()
elif mode == "env":
    with open(path, "w") as dump:
        json.dump(dict(os.environ), dump)
    out.write(b"stdin: " + sys.stdin.buffer.readline())
    out.flush()
elif mode == "partial":
    out.write(b"=== Contract tests ===\npytest progress ..")
    out.flush()
    wait_for_file(path)
    out.write(b".. done\n")
    out.flush()
elif mode == "paced":
    out.write(b"first\n")
    out.flush()
    wait_for_file(path)
    for n in range(2000):
        out.write(b"after %d\n" % n)
    out.flush()
    open(path + ".done", "w").close()
elif mode == "selfkill":
    out.write(b"=== Contract tests ===\n")
    out.flush()
    os.kill(os.getpid(), signal.SIGTERM)
elif mode == "late":
    # A process the gate started writes after the gate has exited and been reaped.
    out.write(b"gate output\n")
    out.flush()
    subprocess.Popen([sys.executable, "-I", "-c", LATE, str(os.getpid())])
elif mode == "holder":
    if path != "-":
        with open(path, "w") as pid_file:
            pid_file.write(str(os.getpid()))
    holder = subprocess.Popen([sys.executable, "-I", "-c", LEFT_BEHIND, path])
    out.write(b"gate done\n")
    out.flush()
sys.exit(status)
"""


@pytest.fixture
def fake_gate(tmp_path) -> Path:
    path = tmp_path / "fake_gate.py"
    path.write_text(_FAKE_GATE)
    return path


def _gate(fake_gate: Path, mode: str, status: int, path) -> list[str]:
    return ["--", sys.executable, "-I", str(fake_gate), mode, str(status), str(path)]


# Recorded output with the bytes a byte-exact passthrough must keep: a line that is not
# UTF-8, a CRLF line, a line with an escape sequence, and a last line with no newline;
# before them, several megabytes of short lines, so the passthrough is judged on
# volume. The last four lines go out in one write just before the gate exits; that
# alone does not show the runner waits for output after the exit (its reader usually
# wins that race), so the next test writes after the gate is gone.
_BULK = b"".join(b"bulk line %07d\n" % n for n in range(250_000))
_PAYLOAD = (
    (_FIXTURES / "green.txt").read_bytes()
    + _BULK
    + b"not utf-8: \xff\xfe\n"
    + b"crlf line\r\n"
    + b"\x1b[31mred\x1b[0m\n"
    + b"no newline at the end"
)


@pytest.mark.parametrize("status", [0, 2])
def test_the_gate_s_bytes_pass_through_unchanged_then_the_summary_and_its_status(
    tmp_path, processes, fake_gate, status
):
    payload = tmp_path / "payload.bin"
    payload.write_bytes(_PAYLOAD)
    run = processes.start(_runner("run", *_gate(fake_gate, "payload", status, payload)))
    assert run.wait() == status
    output = run.output()
    assert output[: len(_PAYLOAD)] == _PAYLOAD
    tail = output[len(_PAYLOAD) :].decode()
    verdict = "passed in " if status == 0 else f'FAILED in "{REPORT_PURPOSE}" after '
    assert tail.startswith(f"\n=== Gate summary: everything {verdict}"), tail[:300]
    assert tail.splitlines()[1].endswith(f"(exit {status}) ===")
    assert LOAD_LINE in tail.splitlines()
    assert re.search(r"^Started \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC, ended ", tail, re.M)
    assert run.err.read_bytes() == b""


def test_output_written_after_the_gate_exited_passes_through_before_the_summary(
    processes, fake_gate
):
    # The writer waits until the runner has reaped the gate, then two seconds more: a
    # runner that printed its summary at the gate's exit, without waiting for the
    # output pipe to close, would print it first and drop the late line.
    run = processes.start(_runner("run", *_gate(fake_gate, "late", 0, "-")))
    assert run.wait() == 0
    text = run.text()
    assert text.startswith("gate output\nwritten after the gate exited\n\n=== Gate summary: "), text
    assert "still open" not in text


def test_a_partial_line_passes_through_before_its_newline_arrives(tmp_path, processes, fake_gate):
    go = tmp_path / "go"
    run = processes.start(_runner("run", *_gate(fake_gate, "partial", 0, go)))
    # The gate holds its line open until `go` exists; the partial line must already
    # be in the runner's output, the way `tail -f` on the log shows pytest's dots.
    run.wait_for("pytest progress ..", "the partial line before its newline")
    assert run.proc.poll() is None
    go.touch()
    assert run.wait() == 0
    assert run.output().startswith(b"=== Contract tests ===\npytest progress .... done\n\n")


def test_the_gate_gets_the_runner_s_environment_and_stdin_unchanged(tmp_path, processes, fake_gate):
    dump = tmp_path / "env.json"
    stdin = tmp_path / "stdin.txt"
    stdin.write_bytes(b"from stdin\n")
    env = {**processes.env, "GATE_SUMMARY_TEST_EXTRA": "kept as is", "PYTHONDONTWRITEBYTECODE": "1"}
    with open(stdin, "rb") as source:
        run = processes.start(
            _runner("run", *_gate(fake_gate, "env", 0, dump)), stdin=source, env=env
        )
        assert run.wait() == 0
    assert run.output().startswith(b"stdin: from stdin\n")
    assert json.loads(dump.read_text()) == env


def test_a_gate_that_dies_by_a_signal_reads_interrupted_with_128_plus_n(processes, fake_gate):
    run = processes.start(_runner("run", *_gate(fake_gate, "selfkill", 0, "-")))
    assert run.wait() == 143
    assert (
        run.text()
        .splitlines()[2]
        .startswith(
            '=== Gate summary: everything INTERRUPTED (signal 15, SIGTERM) during "Contract tests" '
        )
    )


# --- The exit status is the gate's, whatever happens to the runner's output -----------


@pytest.mark.parametrize("status", [0, 2])
def test_a_stdout_closed_while_the_gate_runs_changes_no_status(
    tmp_path, processes, fake_gate, status
):
    go = tmp_path / "go"
    run = processes.start(
        _runner("run", *_gate(fake_gate, "paced", status, go)), stdout=subprocess.PIPE
    )
    seen = bytearray()

    def read_first_line():
        while b"first\n" not in seen:
            chunk = os.read(run.proc.stdout.fileno(), 4096)
            if not chunk:
                return
            seen.extend(chunk)

    reader = threading.Thread(target=read_first_line, daemon=True)
    reader.start()
    reader.join(DEADLINE)
    assert not reader.is_alive() and b"first\n" in seen, bytes(seen)
    # As `| head -1` does: the reader goes away, then the gate writes on.
    run.proc.stdout.close()
    go.touch()
    assert run.wait() == status
    assert (tmp_path / "go.done").exists()  # the gate ran to its end
    assert run.err.read_bytes() == b""


@pytest.mark.parametrize("status", [0, 2])
@pytest.mark.parametrize("how", ["full disk", "closed before the start"])
def test_a_stdout_that_cannot_be_written_changes_no_status(
    tmp_path, processes, fake_gate, status, how
):
    go = tmp_path / "go"
    go.touch()
    command = _runner("run", *_gate(fake_gate, "paced", status, go))
    if how == "full disk":
        with open("/dev/full", "wb") as full:
            run = processes.start(command, stdout=full)
            assert run.wait() == status
    else:
        run = processes.start(["sh", "-c", 'exec "$@" >&-', "sh", *command])
        assert run.wait() == status
    assert (tmp_path / "go.done").exists()
    assert run.err.read_bytes() == b""


_BREAKER = r"""
import importlib.util, sys

spec = importlib.util.spec_from_file_location("gate_summary", sys.argv[1])
gs = importlib.util.module_from_spec(spec)
sys.modules["gate_summary"] = gs
spec.loader.exec_module(gs)


def boom(*args, **kwargs):
    raise RuntimeError("forced")


if sys.argv[2] == "render":
    gs.render = boom
else:
    gs.GateParser.feed = boom
sys.exit(gs.main(sys.argv[3:]))
"""


def _breaker(broken: str, *args: str) -> list[str]:
    return [sys.executable, "-I", "-c", _BREAKER, str(_SCRIPT_PATH), broken, *args]


def _notice(status: int) -> bytes:
    return (
        f"\n=== Gate summary could not be built (RuntimeError); the gate's exit status "
        f"{status} stands ===\n"
    ).encode()


_SMALL_PAYLOAD = (_FIXTURES / "green.txt").read_bytes() + b"no newline at the end"


@pytest.mark.parametrize("broken", ["render", "parser"])
@pytest.mark.parametrize("status", [0, 2])
def test_a_summary_that_raises_never_changes_the_gate_s_status_or_its_output(
    tmp_path, processes, fake_gate, broken, status
):
    payload = tmp_path / "payload.bin"
    payload.write_bytes(_SMALL_PAYLOAD)
    run = processes.start(_breaker(broken, "run", *_gate(fake_gate, "payload", status, payload)))
    assert run.wait() == status
    assert run.output() == _SMALL_PAYLOAD + _notice(status)
    assert b"RuntimeError: forced" in run.err.read_bytes()


@pytest.mark.parametrize("status", [0, 2])
@pytest.mark.parametrize("how", ["closed before the start", "closed by its reader"])
def test_a_stderr_that_cannot_be_written_changes_no_status(
    tmp_path, processes, fake_gate, status, how
):
    # The forced summary error writes its traceback to stderr, which fails.
    payload = tmp_path / "payload.bin"
    payload.write_bytes(_SMALL_PAYLOAD)
    command = _breaker("render", "run", *_gate(fake_gate, "payload", status, payload))
    if how == "closed before the start":
        run = processes.start(["sh", "-c", 'exec "$@" 2>&-', "sh", *command])
    else:
        run = processes.start(command, stderr=subprocess.PIPE)
        run.proc.stderr.close()
    assert run.wait() == status
    assert run.output() == _SMALL_PAYLOAD + _notice(status)


def test_a_gate_that_leaves_its_output_open_does_not_hold_the_summary(processes, fake_gate):
    run = processes.start(
        _runner("run", "--drain-seconds", "1", *_gate(fake_gate, "holder", 0, "-"))
    )
    assert run.wait() == 0
    text = run.text()
    assert text.startswith("gate done\n")
    assert (
        "(gate output still open 1 s after the gate exited; the summary does not wait for it)"
        in text
    )
    assert "=== Gate summary: everything passed in " in text


def test_a_signal_after_the_gate_was_reaped_is_not_sent_on(tmp_path, processes, fake_gate):
    # Once the gate is reaped its pid, and with it the process group id, may name
    # another process. Here a process the gate started still holds the output pipe,
    # so the runner waits out its drain; a SIGTERM to the runner then must not reach
    # that process through the gate's old group id. The process ends only once the test
    # has seen the runner handle the signal, and says so: a signalled one says nothing.
    # The drain is longer than any wait of the test, so the signal always lands in it (a
    # drain of 10 s let a slow test signal a runner that had already ended, and pass).
    pid_file = tmp_path / "gate.pid"
    run = processes.start(
        _runner("run", "--drain-seconds", "300", *_gate(fake_gate, "holder", 0, pid_file))
    )
    run.wait_for("gate done")
    gate_pid = int(pid_file.read_text())
    wait_until(lambda: not os.path.exists(f"/proc/{gate_pid}"), "the runner to reap the gate")
    _see_signal_handled(
        run.proc.pid,
        lambda: run.proc.send_signal(signal.SIGTERM),
        "the runner to handle the SIGTERM",
    )
    Path(f"{pid_file}.go").touch()
    assert run.wait() == 0
    assert run.text().startswith("gate done\nleft behind, ended by itself\n\n"), run.text()
    assert "=== Gate summary: everything passed in " in run.text()


def test_start_and_end_are_printed_in_utc_whatever_the_local_zone(processes, fake_gate, tmp_path):
    payload = tmp_path / "payload.bin"
    payload.write_bytes(b"x\n")
    before = datetime.now(timezone.utc).replace(microsecond=0)
    # A zone 5:45 from UTC: a local time printed under the UTC label is far outside.
    env = {**processes.env, "TZ": "Asia/Kathmandu"}
    run = processes.start(_runner("run", *_gate(fake_gate, "payload", 0, payload)), env=env)
    assert run.wait() == 0
    after = datetime.now(timezone.utc)
    printed = re.search(
        r"^Started (\S+ \S+) UTC, ended (\S+ \S+) UTC, total ", run.text(), re.M
    ).groups()
    start, end = (
        datetime.strptime(p, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) for p in printed
    )
    assert before <= start <= end <= after


@pytest.mark.parametrize(
    ("args", "status", "message"),
    [
        ([], 2, "usage: gate_summary.py run"),
        (["run"], 2, "usage: gate_summary.py run"),
        (["run", "--"], 2, "usage: gate_summary.py run"),
        (["run", "--drain-seconds", "soon", "--", "true"], 2, "usage: gate_summary.py run"),
        (["summarize"], 2, "usage: gate_summary.py run"),
        (
            ["summarize", "/nonexistent/gate.txt"],
            1,
            "gate_summary: cannot read /nonexistent/gate.txt",
        ),
        (["run", "--", "/nonexistent/gate"], 127, "gate_summary: could not start"),
    ],
)
def test_the_cli_refuses_bad_arguments_and_a_gate_it_cannot_start(args, status, message):
    run = subprocess.run(_runner(*args), capture_output=True, text=True, timeout=60, check=False)
    assert run.returncode == status
    assert message in run.stderr
    assert run.stdout == ""


def test_summarize_prints_the_summary_of_a_log_file():
    run = subprocess.run(
        _runner("summarize", str(_FIXTURES / "green.txt")),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0
    assert run.stdout == summary(GREEN)


def test_summarize_reads_a_log_holding_bytes_that_are_not_utf_8(tmp_path):
    log = tmp_path / "gate.txt"
    data = (_FIXTURES / "green.txt").read_bytes()
    banner = b"=== Building frontend ===\n"
    log.write_bytes(data.replace(banner, banner + b"vite: \xff\xfe garbled \xc3\n"))
    run = subprocess.run(
        _runner("summarize", str(log)), capture_output=True, text=True, timeout=60, check=False
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == summary(GREEN)


# --- Under real make: the recipe, signals, and a terminal ------------------------------

_needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _wrapper_rule() -> str:
    """The Makefile's own `everything-withsummary` rule line and recipe, verbatim."""
    text = _MAKEFILE.read_text()
    rule = next(line for line in text.splitlines() if line.startswith("everything-withsummary:"))
    recipe = recipe_lines(text, "everything-withsummary")
    return rule + "\n" + "".join(f"\t{line}\n" for line in recipe)


def _stack_trap() -> str:
    """The real `everything` stack line's start, verbatim through its last `trap`
    command, with the teardown sub-make renamed to the fake's `_down`: the tests below
    run the gate's own traps, so a change to them is a change here."""
    (line,) = [
        line for line in recipe_lines(_MAKEFILE.read_text(), "everything") if " trap '" in line
    ]
    pieces = line.split("\n")
    last = max(i for i, piece in enumerate(pieces) if " trap '" in f" {piece.lstrip(chr(9))}")
    start = "\\\n\t".join(pieces[: last + 1])
    assert "$(MAKE) _master-stack-down" in start, start
    return start.replace("$(MAKE) _master-stack-down", "$(MAKE) _down")


# The gate's shape: phase headers echoed by separate recipe lines and inside one stack
# line whose traps (the real ones, read from the Makefile) run a teardown sub-make, with
# `$(MAKE)` phases chained by `&&`. `ttyuser` changes the terminal's modes when stdin
# is a terminal, as locust's headless run does; `slow` stands for a long phase.
_FAKE_EVERYTHING = """
{variables}SUBMAKE := $(MAKE)
GATEWAY_URL := https://localhost
SLOW ?= 0
INNER_STATUS ?= 0
EVERYTHING_LOAD ?= 1

{wrapper}
everything:
\t@echo ran > ran.marker
\t@echo ""
\t@echo "=== Checking uv.lock is in sync (fails instead of rewriting it) ==="
\t@echo ""
\t@echo "=== Starting ephemeral stack for integration + e2e + load ==="
\t{stack_trap} \\
\t\techo "" && echo "=== Contract tests ===" && \\
\t\t$(MAKE) ttyuser && \\
\t\t$(if $(LOST_CHILD),$(PY) -I -c "$$LOSTCHILD" $(SLOW),$(MAKE) slow) && \\
\t\t$(MAKE) inner && \\
\t\techo "" && echo "=== Integration tests ===" && \\
\t\tif [ "$(EVERYTHING_LOAD)" != "0" ]; then \\
\t\t\techo "" && echo "=== Load / stress tests ==="; \\
\t\telse \\
\t\t\techo "" && echo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \\
\t\tfi && \\
\t\tok=1
\t@echo ""
\t@echo "=== everything complete: gate stack left running and seeded at $(GATEWAY_URL) ==="

ttyuser:
\t@$(PY) -I -c "$$TTYUSER"

slow:
\t@echo "slow start"; sleep $(SLOW); echo "slow end"

inner:
\t@echo "========== 3 passed in 0.10s =========="
\t@exit $(INNER_STATUS)

_down:
\t@echo ""
\t@echo "=== Tearing down ephemeral gate stack ==="
\t@echo "teardown start"; $(if $(HOLD),$(PY) -I -c "$$HOLDER" $(HOLD);) echo "teardown done"
"""

# With HOLD=<path>, each teardown of the stand-in waits for that file to exist (at most
# 300 s) instead of ending at once: a test can signal a teardown while it is certainly
# running and let the last one end when it chooses. Once every signal the tests send has
# its default action, so that the holder is certain to die of it, the holder appends its
# pid to `<path>.holders`, and only then may a test signal it. Until its second statement
# a SIGINT raises KeyboardInterrupt wherever Python's start has got to, and inside a
# callback Python prints that and goes on: such a holder outlived the SIGINT, so its
# teardown never ended and no other started (a CI run of issue #2046).
_HOLDER = (
    "import os, signal, sys, time\n"
    "if signal.getsignal(signal.SIGINT) is signal.default_int_handler:\n"
    "    signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
    "holders = os.open(sys.argv[1] + '.holders', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)\n"
    "os.write(holders, b'%d\\n' % os.getpid())\n"
    "os.close(holders)\n"
    "end = time.monotonic() + 300\n"
    "while not os.path.exists(sys.argv[1]) and time.monotonic() < end:\n"
    "    time.sleep(0.02)\n"
)

# Put before `_HOLDER`, holds Python's start open for a second inside a callback, where a
# KeyboardInterrupt is printed and ignored. The holder's own start has such callbacks (the
# import system's), but a SIGINT meets one only now and then.
_SLOW_START = (
    "import time, weakref\n"
    "class Held: pass\n"
    "held = Held()\n"
    "callback = weakref.ref(held, lambda _: time.sleep(1))\n"
    "del held\n"
)

# Exactly what locust's key poller does to a terminal stdin (tty.setcbreak, then the
# old modes back); from a background process group of the terminal's own session,
# the kernel stops the whole group with SIGTTOU.
# A stand-in for the `slow` sub-make (LOST_CHILD=1) that ends the way GNU make 4.3 does
# when a signal reaches it while it waits for a child the wait finds already reaped:
# make's own two lines at its level, then status 2, never the signal. Real make does
# this only when the timing falls that way (a few runs in a hundred on a busy core);
# the stand-in does it every run, so the tests below see that ending for certain. Its
# handlers are in place before it prints `slow start` and starts the sleep the tests
# wait for.
_LOSTCHILD = (
    "import os, signal, subprocess, sys\n"
    "level = os.environ.get('MAKELEVEL', '0')\n"
    "make = 'make' if level == '0' else f'make[{level}]'\n"
    "def lost(signum, frame):\n"
    "    print(f'{make}: *** wait: No child processes.  Stop.', flush=True)\n"
    "    print(f'{make}: *** Waiting for unfinished jobs....', flush=True)\n"
    "    print(f'{make}: *** wait: No child processes.  Stop.', flush=True)\n"
    "    os._exit(2)\n"
    "for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n"
    "    signal.signal(signum, lost)\n"
    "print('slow start', flush=True)\n"
    "subprocess.run(['sleep', sys.argv[1]])\n"
    "print('slow end', flush=True)\n"
)

_TTYUSER = (
    "import sys, termios, tty\n"
    "if sys.stdin.isatty():\n"
    "    old = termios.tcgetattr(0)\n"
    "    tty.setcbreak(0, termios.TCSANOW)\n"
    "    termios.tcsetattr(0, termios.TCSANOW, old)\n"
    "    print('tty modes set and restored', flush=True)\n"
)


@pytest.fixture
def make_dir(tmp_path, processes) -> Path:
    directory = tmp_path / "gate"
    (directory / "scripts").mkdir(parents=True)
    shutil.copy2(_SCRIPT_PATH, directory / "scripts" / "gate_summary.py")
    (directory / "Makefile").write_text(
        _FAKE_EVERYTHING.format(
            wrapper=_wrapper_rule(), stack_trap=_stack_trap(), variables=_real_variables()
        )
    )
    processes.env["TTYUSER"] = _TTYUSER
    processes.env["LOSTCHILD"] = _LOSTCHILD
    processes.env["HOLDER"] = _HOLDER
    return directory


def _make(make_dir: Path, *args: str) -> list[str]:
    return ["make", "--no-print-directory", "-C", str(make_dir), *args, f"PY={sys.executable}"]


def _outer_make_failed(text: str, status: int) -> bool:
    """Whether the outer make reported the wrapper's recipe failing with `status`."""
    pattern = rf"^make: \*\*\* \[Makefile:\d+: everything-withsummary\] Error {status}$"
    return re.search(pattern, text, re.M) is not None


def _summary_of(text: str) -> str:
    return text[text.index("=== Gate summary") :]


@_needs_make
def test_the_real_recipe_fails_exactly_when_the_gate_does_and_names_the_failing_target(
    processes, make_dir
):
    red = processes.start(
        _make(make_dir, "everything-withsummary", "INNER_STATUS=1"),
        stderr=subprocess.STDOUT,
    )
    assert red.wait() == 2
    text = red.text()
    assert "=== Tearing down ephemeral gate stack ===" in text
    lines = _summary_of(text).splitlines()
    assert lines[0].startswith('=== Gate summary: everything FAILED in "Contract tests" after ')
    assert lines[0].endswith("(exit 2) ===")
    assert re.fullmatch(r"Failing target: inner \(Makefile:\d+, Error 1\)", lines[1])
    assert _outer_make_failed(text, 2)
    green = processes.start(_make(make_dir, "everything-withsummary"))
    assert green.wait() == 0, green.text()
    assert "=== Gate summary: everything passed in " in green.text()
    assert "Load: load figures not found" in green.text()


@_needs_make
def test_command_line_variables_reach_the_gate_so_load_0_reads_skipped(processes, make_dir):
    run = processes.start(_make(make_dir, "everything-withsummary", "EVERYTHING_LOAD=0"))
    assert run.wait() == 0, run.text()
    assert "=== Skipping load tests (EVERYTHING_LOAD=0) ===" in run.text()
    summary_text = _summary_of(run.text())
    assert row_status(summary_text)["Load / stress tests"] == "skipped"
    assert "Load: skipped" in summary_text.splitlines()


@_needs_make
def test_a_dry_run_of_the_real_recipe_prints_the_command_and_starts_nothing(make_dir):
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
    run = subprocess.run(
        ["make", "--no-print-directory", "-C", str(make_dir), "-n", "everything-withsummary"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == "python3 -I scripts/gate_summary.py run -- make everything\n"
    assert not (make_dir / "ran.marker").exists()


def _running_pids(token: str, *argv: str) -> list[int]:
    """The processes of this test that run exactly `argv` (they have exec'd it; a
    zombie, whose command line reads empty, is not one)."""
    wanted = b"".join(arg.encode() + b"\0" for arg in argv)
    found = []
    for pid in _marked_processes(token):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as cmdline:
                if cmdline.read() == wanted:
                    found.append(pid)
        except OSError:
            continue
    return found


def _running(token: str, *argv: str) -> bool:
    """Whether a process of this test runs exactly `argv` (it has exec'd it)."""
    return bool(_running_pids(token, *argv))


def _wait_for_the_slow_phase(processes: Processes, wait_for_output) -> None:
    """Waits for `slow start`, then for the `sleep 300` that follows it. The recipe
    shell prints `slow start` before it starts the sleep, and a signal sent in between
    reaches no sleep: a SIGINT, which a `sh -c` shell catches, then stops nothing
    until the sleep ends, and after any other signal the orphaned sleep holds the
    output pipe open."""
    wait_for_output("slow start")
    wait_until(lambda: _running(processes.token, "sleep", "300"), "the slow phase's sleep")


def _lost_child_lines(text: str, make: str | None = None) -> list[str]:
    """GNU make's `wait: No child processes` lines in the output, of any make level, or
    of the one named (`make`, `make[1]`)."""
    prefix = re.escape(make) if make else r"make(?:\[\d+\])?"
    return re.findall(rf"^{prefix}: \*\*\* wait: No child processes\.  Stop\.$", text, re.M)


def _make_at(level: int) -> str:
    """How make names itself at a level in its lines: `make`, `make[1]`, ..."""
    return "make" if level == 0 else f"make[{level}]"


def _lost_ending(make: str) -> str:
    """The three lines a make that lost its child ends with (see `_lost_its_child`)."""
    lost = f"{make}: *** wait: No child processes.  Stop.\n"
    return f"{lost}{make}: *** Waiting for unfinished jobs....\n{lost}"


def _lost_its_child(text: str, level: int) -> bool:
    """Whether the make at this level ended the second way: GNU make 4.3 handles a fatal
    signal by reaping its children with `wait`, and when its own wait has already
    reaped the child before the handler runs (the make was not scheduled between the
    signal and the child's death), the handler's `wait` fails with ECHILD and make
    prints these three lines and exits 2, never dying by the signal (commands.c
    `fatal_error_signal`, job.c `reap_children`). Any make of a run can end so; the
    lines are pinned whole."""
    make = _make_at(level)
    if not _lost_child_lines(text, make):
        return False
    assert _lost_ending(make) in text, text
    return True


def _slow_make_lost_its_child(text: str, level: int) -> bool:
    """Whether the long phase's sub-make, at this level, ended with make's `wait: No
    child processes` lines (printed before the trap's teardown begins) instead of dying
    by the signal."""
    return _lost_its_child(text.split("=== Tearing down", 1)[0], level)


_REASONS = {signal.SIGTERM: "Terminated", signal.SIGINT: "Interrupt"}
_GATE_LINE = re.compile(r"^make(?:\[\d+\])?: \*\*\* \[Makefile:\d+: everything\] (.+)$", re.M)
_FROM_A_LOG = "(summarized from a log; times and exit status not recorded) ==="


def _assert_stopped_at_once_with_its_teardown(
    text: str, head: str, sent: int, status: int, gate: int = 0
) -> int:
    """Pins a run stopped by `sent` (the signal the gate got) and returns the exit status
    the gate ended with: `status` when its make died by the signal, 2 when it lost its
    child. `gate` is the make level of the gate's own make (0 under the runner alone,
    1 under the outer make); the long phase's sub-make is one below it."""
    # The long phase was cut short, the `&&` chain went no further, and the trap's
    # teardown ran to its end twice, once from the INT or TERM trap and once from the
    # EXIT trap, and no third time (on a SIGTERM, make sends the stack line's shell a
    # second one).
    assert "slow start" in text and "slow end" not in text
    assert "=== Integration tests ===" not in text
    assert text.count("teardown start") == text.count("teardown done") == 2, text
    assert text.count("teardown start\nteardown done\n") == 2, text
    gate_text = text[: text.index("\n=== Gate summary")]
    gate_lost = _lost_its_child(gate_text, gate)
    expected = 2 if gate_lost else status
    lines = _summary_of(text).splitlines()
    assert lines[0].startswith(f"=== Gate summary: everything INTERRUPTED ({head}) during "), lines[
        0
    ]
    assert lines[0].endswith(f"(exit {expected}) ==="), lines[0]
    rows = row_status("\n".join(lines))
    assert rows["Contract tests"] == "INTERRUPTED"
    assert rows["Integration tests"] == "not run"
    assert gs.MAKE_LOST_CHILD_NOTE not in text
    # The long phase's sub-make, and the gate's own make, each either died by the
    # signal or, losing its child, stopped with status 2: the gate's line and the
    # failing target follow, and so does the reading of the same output as a plain
    # log. The runner's own reading (above) is INTERRUPTED in every case.
    slow_lost = _slow_make_lost_its_child(text, gate + 1)
    plain = summary(gate_text.splitlines()).splitlines()
    name = signal.Signals(sent).name
    if not slow_lost:
        reason = _REASONS[sent]
        assert re.fullmatch(rf"Failing target: slow \(Makefile:\d+, {reason}\)", lines[1])
    if gate_lost:
        # The gate's make printed no line of its own, so no line of the gate's says how
        # it ended: a plain log reads as cut short, with the note.
        assert _GATE_LINE.findall(text) == [], text
        if slow_lost:
            assert lines[1] == "", lines
        assert plain[1] == (
            f'=== Gate summary: everything INCOMPLETE: the log ends during "Contract tests" '
            f"{_FROM_A_LOG}"
        )
        assert plain[2:4] == [gs.MAKE_LOST_CHILD_NOTE, ""], plain
    elif slow_lost:
        assert _GATE_LINE.findall(text) == ["Error 2"], text
        assert re.fullmatch(r"Failing target: everything \(Makefile:\d+, Error 2\)", lines[1])
        assert plain[1] == f'=== Gate summary: everything FAILED in "Contract tests" {_FROM_A_LOG}'
        assert plain[2] == lines[1]
        assert plain[3] == gs.MAKE_LOST_CHILD_NOTE
    else:
        assert _GATE_LINE.findall(text) == [f"Error {128 + sent}"], text
        assert plain[1] == (
            f"=== Gate summary: everything INTERRUPTED (signal {int(sent)}, {name}) during "
            f'"Contract tests" {_FROM_A_LOG}'
        )
        assert plain[2] == lines[1]
        assert plain[3] == ""
    return expected


def _assert_outer_make_ended(text: str, seen: int, sent: int, runner_status: int) -> None:
    """Pins how the outer make of `make everything-withsummary` ended after `sent`
    reached it and the runner (`seen` is its status as the test's Popen reports it):
    by the signal, after its line naming the runner's status, or, when it lost its
    child (the runner), with status 2 and make's three lines in place of that line."""
    after = text[text.index("\n=== Gate summary") :]
    if _lost_its_child(after, 0):
        assert seen == 2, text
        assert not _outer_make_failed(text, runner_status), text
        assert after.endswith(_lost_ending("make")), text
    else:
        assert seen == -sent, text
        assert _outer_make_failed(text, runner_status), text


# A signal to the runner alone, the gate's exit status when its make dies by the signal
# (2 when it loses its child instead), and the head of its summary.
_RUNNER_SIGNALS = [
    (signal.SIGTERM, 143, "signal 15, SIGTERM"),
    (signal.SIGINT, 130, "signal 2, SIGINT"),
    (signal.SIGHUP, 143, "signal 1, SIGHUP, sent to the gate as SIGTERM"),
]


@_needs_make
@pytest.mark.parametrize(("signum", "status", "head"), _RUNNER_SIGNALS)
def test_a_signal_to_the_runner_alone_stops_the_whole_gate_at_once(
    processes, make_dir, signum, status, head
):
    # Make passes no SIGINT on, and a recipe shell waits for its running sub-make
    # before its trap: only a signal to the gate's whole process group stops a long
    # phase at once. A hangup is sent on as SIGTERM, for the reason
    # test_a_repeated_signal_is_not_sent_on_so_it_cannot_cut_the_teardown_short gives.
    run = processes.start(_runner("run", "--", *_make(make_dir, "everything", "SLOW=300")))
    _wait_for_the_slow_phase(processes, run.wait_for)
    run.proc.send_signal(signum)
    seen = run.wait()
    sent = gs.SENT_AS.get(signum, signum)
    assert seen == _assert_stopped_at_once_with_its_teardown(run.text(), head, sent, status)


def _parent(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            # The command name in parentheses may hold spaces; the parent pid is the
            # second field after it.
            return int(stat.read().rpartition(")")[2].split()[1])
    except (OSError, IndexError, ValueError):
        return None


@_needs_make
@pytest.mark.parametrize(("signum", "status", "head"), _RUNNER_SIGNALS)
def test_a_late_second_sigterm_from_the_gate_s_make_runs_no_third_teardown(
    processes, make_dir, signum, status, head
):
    # GNU make sends a SIGTERM it gets on to its running recipe's shell, so a SIGTERM
    # to the gate's group reaches the stack line's shell twice: from the runner and
    # from the gate's make. Mostly both land before the shell runs its trap and count
    # as one; on a starved core make's can land after the shell has begun its trap,
    # and a TERM trap that ran the teardown on each delivery then ran it a third time
    # (once in CI). Holding the gate's make stopped until the first teardown is held, and
    # that teardown until the shell has handled make's SIGTERM, lands it there every time
    # (make sends SIGINT on to no child, so the SIGINT case runs the same steps with no
    # second signal).
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", runner=True)
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    runner = gate.run.proc
    (gate_make,) = [p for p in _marked_processes(processes.token) if _parent(p) == runner.pid]
    shell = _stack_shell(gate_make, processes.token)
    sent = gs.SENT_AS.get(signum, signum)
    with _stopped(gate_make) as go_on:
        runner.send_signal(signum)
        gate.wait_for_teardown(1)
        if sent == signal.SIGTERM:
            _see_signal_handled(shell, go_on, "the shell to handle the SIGTERM make sends on")
    seen, text = gate.finish()
    assert seen == _assert_stopped_at_once_with_its_teardown(text, head, sent, status)


@_needs_make
def test_a_teardown_from_the_command_line_does_not_switch_the_term_trap_s_teardown_off(
    processes, make_dir
):
    # Make puts a command-line variable in its recipes' environment, so without the
    # stack line's own `teardown=0` the TERM trap would read this one (2: a teardown
    # has already returned) and start none, leaving only the EXIT trap's.
    run = processes.start(
        _runner("run", "--", *_make(make_dir, "everything", "SLOW=300", "teardown=2"))
    )
    _wait_for_the_slow_phase(processes, run.wait_for)
    run.proc.send_signal(signal.SIGTERM)
    seen = run.wait()
    assert seen == _assert_stopped_at_once_with_its_teardown(
        run.text(), "signal 15, SIGTERM", signal.SIGTERM, 143
    )


def _teardowns(text: str) -> list[str]:
    """The stand-in's teardown lines in order: `start` when one began, `done` when one
    ran to its end (a teardown cut short prints no `done`)."""
    return re.findall(r"^teardown (start|done)$", text, re.M)


class _HeldTeardowns:
    """A stand-in gate whose teardowns each wait for a file (HOLD), so a test signals each
    one while it certainly runs and certainly dies of the signal, and lets the last one
    end only once it has sent its last signal. By default a plain gate, with no runner: a
    signal to its process group (`signal`) reaches every process of it, as
    `kill -TERM -- -<pid>` on a detached run does. With `runner` the gate runs under the
    summary's runner; `target` names what make runs."""

    def __init__(
        self,
        processes: Processes,
        make_dir: Path,
        *args: str,
        runner: bool = False,
        target: str = "everything",
        **start,
    ):
        self.processes = processes
        self.release = processes.tmp_path / "release-the-teardown"
        self.holder = (sys.executable, "-I", "-c", _HOLDER, str(self.release))
        command = _make(make_dir, target, f"HOLD={self.release}", *args)
        if runner:
            command = _runner("run", "--", *command)
        self.run = processes.start(command, stderr=subprocess.STDOUT, **start)

    def signal(self, signum: int) -> None:
        os.killpg(self.run.proc.pid, signum)

    def ready_holders(self) -> list[int]:
        """The pid of each teardown's holder that has said it is certain to die of a
        signal (`_HOLDER`), in the order they said so."""
        try:
            return [int(pid) for pid in Path(f"{self.release}.holders").read_text().split()]
        except FileNotFoundError:
            return []

    def wait_for_teardown(self, number: int) -> None:
        """Waits until the `number`-th teardown has started and its holder has said it is
        ready to be signalled, and checks that no other teardown started. A holder whose
        command line shows is not ready yet: it may still be starting (`_HOLDER`). Every
        teardown before this one was waited for too, so the `number`-th line is its."""
        wait_until(
            lambda: (
                (
                    _teardowns(self.run.text()).count("start") >= number
                    and len(self.ready_holders()) >= number
                )
                or self.run.proc.poll() is not None
            ),
            f"teardown {number} to start and wait",
        )
        found = _teardowns(self.run.text())
        assert found.count("start") == number, (found, self.run.text())
        assert len(self.ready_holders()) == number, (self.ready_holders(), self.run.text())

    def end_the_running_teardown(self, shell: str = "/bin/sh") -> None:
        """Lets the running teardown run to its end while the stack line's shell is
        stopped, so the shell starts no other teardown while the hold is off, then puts
        the hold back on for every later teardown."""
        stack_shell = _stack_shell(self.run.proc.pid, self.processes.token, shell)
        done = _teardowns(self.run.text()).count("done")
        with _stopped(stack_shell):
            self.release.touch()
            wait_until(
                lambda: _teardowns(self.run.text()).count("done") > done,
                "the running teardown to end",
            )
            wait_until(
                lambda: not _running(self.processes.token, *self.holder), "its holder to end"
            )
            self.release.unlink()

    def finish(self) -> tuple[int, str]:
        """Lets every teardown end, then waits for the process the test started (the gate's
        make, or what runs it), and for every process of the gate, to exit: (that
        process's status as Popen reports it; the output)."""
        self.release.touch()
        status = self.run.wait()
        wait_until(lambda: not _marked_processes(self.processes.token), "the gate to end")
        return status, self.run.text()


def _assert_gate_make_ended(
    text: str, status: int, signals: tuple[int, ...], long_phase_cut: bool = True
) -> None:
    """The plain gate's make died by one of the signals it got, after its line naming
    the stack line's status, or, when it lost its child, exited 2 with make's three
    lines and no line of its own. That status is the long phase's: 128 plus the first
    signal, or 2 when its sub-make lost its child; or, for a gate that failed by
    itself, the failing phase's 2."""
    if _lost_its_child(text, 0):
        assert status == 2 and _GATE_LINE.findall(text) == [], text
        return
    assert -status in signals, text
    shell_status = 2
    if long_phase_cut and not _slow_make_lost_its_child(text, 1):
        shell_status = 128 + signals[0]
    assert _GATE_LINE.findall(text) == [f"Error {shell_status}"], text


@_needs_make
def test_a_sigterm_that_cuts_each_teardown_short_starts_it_again_until_one_runs_to_its_end(
    processes, make_dir
):
    # Three group SIGTERMs, one during the long phase and one as each teardown starts,
    # then no more. A SIGTERM kills the running teardown with the rest of the group; the
    # TERM trap reads the status it returned on entry and starts it again, so the last
    # teardown started runs to its end, and then the EXIT trap's does. (A TERM trap that
    # tore down at most once left the stack up here: 2 starts, 0 done.)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signal.SIGTERM)
    for number in (1, 2):
        gate.wait_for_teardown(number)
        gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(3)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "start", "start", "done", "start", "done"], text
    assert "slow end" not in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))


@_needs_make
def test_a_sigterm_that_cuts_the_exit_trap_s_teardown_short_starts_it_again(processes, make_dir):
    # A gate that fails by itself tears the stack down from its EXIT trap; two group
    # SIGTERMs, one as each teardown starts, each kill it, and the TERM trap, which
    # the shell still runs inside its EXIT trap, starts it again: the last runs to its
    # end. (A TERM trap that tore down at most once left the stack up: 2 starts, 0
    # done.)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=0", "INNER_STATUS=1")
    for number in (1, 2):
        gate.wait_for_teardown(number)
        gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(3)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "start", "start", "done"], text
    assert "========== 3 passed" in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,), long_phase_cut=False)


@_needs_make
def test_a_green_run_starts_no_teardown(processes, make_dir):
    # A run that passes starts no teardown from the stack line's traps.
    green = processes.start(_make(make_dir, "everything", "SLOW=0"), stderr=subprocess.STDOUT)
    assert green.wait() == 0, green.text()
    assert "=== everything complete" in green.text()
    assert _teardowns(green.text()) == [], green.text()


@_needs_make
def test_a_signal_that_cuts_the_exit_trap_s_teardown_after_a_finished_one_starts_it_again(
    processes, make_dir
):
    # A signal that cuts the EXIT trap's teardown short starts it again even when an
    # earlier teardown had already run to its end.
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    shell = _stack_shell(gate.run.proc.pid, processes.token)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    with _stopped(shell):
        gate.release.touch()
        wait_until(lambda: "teardown done" in gate.run.text(), "the first teardown to end")
        wait_until(lambda: not _running(processes.token, *gate.holder), "the holder to end")
        gate.release.unlink()
    gate.wait_for_teardown(2)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(3)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "done", "start", "start", "done"], text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))


@_needs_make
@pytest.mark.parametrize(
    "signals",
    [
        (signal.SIGTERM, signal.SIGINT),
        (signal.SIGINT, signal.SIGTERM),
        (signal.SIGHUP, signal.SIGTERM),
    ],
    ids=["SIGTERM-then-SIGINT", "SIGINT-then-SIGTERM", "SIGHUP-then-SIGTERM"],
)
def test_one_signal_cutting_short_the_teardown_the_other_started_starts_it_again(
    processes, make_dir, signals
):
    # The signal trap is one for INT, TERM, and HUP: the second signal kills the
    # teardown the first one started, the trap starts it again and it runs to its end,
    # then the EXIT trap's. (A closed terminal sends SIGHUP; a `kill` may follow it.)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signals[0])
    gate.wait_for_teardown(1)
    gate.signal(signals[1])
    gate.wait_for_teardown(2)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "start", "done", "start", "done"], text
    _assert_gate_make_ended(text, status, signals)


@_needs_make
def test_a_holder_still_starting_is_never_signalled(processes, make_dir):
    # The first case above with every holder's start held open: a SIGINT sent before the
    # holder has said it is ready is printed and ignored there, that teardown never ends,
    # and no second one starts (a CI run of issue #2046). The second of the held start is
    # a lower bound that only gives an early signal time to show; no speed of the host
    # can fail this test.
    processes.env["HOLDER"] = _SLOW_START + _HOLDER
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    gate.signal(signal.SIGINT)
    gate.wait_for_teardown(2)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "start", "done", "start", "done"], text
    _assert_gate_make_ended(text, status, (signal.SIGTERM, signal.SIGINT))


def _stack_shell(gate_make: int, token: str, shell: str = "/bin/sh") -> int:
    """The stack line's shell: the child of the gate's make that runs `<shell> -c`."""
    (found,) = [
        pid
        for pid in _marked_processes(token)
        if _parent(pid) == gate_make
        and Path(f"/proc/{pid}/cmdline").read_bytes().startswith(f"{shell}\0-c\0".encode())
    ]
    return found


@_needs_make
def test_a_sigterm_to_the_shell_alone_landing_with_a_sigint_that_cut_the_teardown_short_starts_none(
    processes, make_dir
):
    # The shell runs a trap for each signal pending when a teardown returns, SIGINT's
    # first. Here the group SIGINT has cut short the teardown the first SIGTERM
    # started, and a SIGTERM to the shell alone (make's copy of the first one, landing
    # late) is pending with it: run for the SIGINT, the trap starts the teardown again
    # and it runs to its end; run for the SIGTERM, it finds a teardown returned
    # (`teardown=2`) and starts none, though `$?` there is still the cut teardown's
    # status. Holding the shell stopped while both arrive makes them land together
    # every run.
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    shell = _stack_shell(gate.run.proc.pid, processes.token)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    with _stopped(shell):
        gate.signal(signal.SIGINT)
        os.kill(shell, signal.SIGTERM)
        # The teardown's processes die by the SIGINT while the shell is stopped.
        wait_until(lambda: not _running(processes.token, *gate.holder), "the holder to die")
    gate.wait_for_teardown(2)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "start", "done", "start", "done"], text
    _assert_gate_make_ended(text, status, (signal.SIGTERM, signal.SIGINT))


@_needs_make
@pytest.mark.parametrize(
    "ignored",
    [(signal.SIGINT, signal.SIGQUIT), (signal.SIGHUP,)],
    ids=["SIGINT-and-SIGQUIT", "SIGHUP"],
)
def test_a_gate_started_with_signals_ignored_keeps_them_ignored_and_stops_on_sigterm(
    processes, make_dir, ignored
):
    # A shell without job control (a script, `bash -c`) starts a command run with `&`
    # with SIGINT and SIGQUIT ignored, as the documented detached start of a gate does
    # from such a shell; `nohup make everything` starts it with SIGHUP ignored. The
    # other tests start every process with the four signals at their defaults; this one
    # ignores those on purpose, after those defaults.
    def ignore() -> None:
        for signum in ignored:
            signal.signal(signum, signal.SIG_IGN)

    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", preexec_fn=ignore)
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    make = gate.run.proc.pid
    shell = _stack_shell(make, processes.token)

    def masks(pid: int) -> dict[str, int]:
        fields = dict(
            line.split(":\t", 1)
            for line in Path(f"/proc/{pid}/status").read_text().splitlines()
            if ":\t" in line
        )
        return {name: int(fields[name], 16) for name in ("SigIgn", "SigCgt")}

    def bit(signum: int) -> int:
        return 1 << (signum - 1)

    # GNU make keeps a signal ignored that it started with ignored, and the shell
    # cannot trap one ignored on entry: neither catches those, so none of them stops
    # make or the shell or runs a teardown. The shell traps each of SIGINT, SIGTERM,
    # and SIGHUP that it did not start with ignored (SIGHUP since issue #1999).
    for pid in (make, shell):
        found = masks(pid)
        for signum in ignored:
            assert found["SigIgn"] & bit(signum), (pid, found)
            assert not found["SigCgt"] & bit(signum), (pid, found)
    for signum in {signal.SIGINT, signal.SIGTERM, signal.SIGHUP} - set(ignored):
        assert masks(shell)["SigCgt"] & bit(signum), (signum, masks(shell))
    # A group SIGTERM still stops it, and the stack is torn down twice.
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    status, text = gate.finish()
    assert _teardowns(text) == ["start", "done", "start", "done"], text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))


@_needs_make
@pytest.mark.parametrize(("signum", "status", "head"), _RUNNER_SIGNALS)
def test_a_sub_make_that_loses_its_child_reads_interrupted_from_the_runner_failed_from_a_log(
    processes, make_dir, signum, status, head
):
    # The long phase's sub-make stops with make's `wait: No child processes` lines and
    # status 2 (the stand-in above, every run): no line of the gate names the signal.
    # The runner sent the signal on, so its summary still reads INTERRUPTED; the same
    # output read as a plain log reads FAILED with the note (in the shared assertion).
    run = processes.start(
        _runner("run", "--", *_make(make_dir, "everything", "SLOW=300", "LOST_CHILD=1"))
    )
    _wait_for_the_slow_phase(processes, run.wait_for)
    run.proc.send_signal(signum)
    seen = run.wait()
    text = run.text()
    assert len(_lost_child_lines(text, "make[1]")) == 2, text
    sent = gs.SENT_AS.get(signum, signum)
    assert seen == _assert_stopped_at_once_with_its_teardown(text, head, sent, status)


@pytest.mark.parametrize(("signum", "status", "head"), _RUNNER_SIGNALS)
def test_a_gate_whose_own_make_loses_its_child_exits_2_from_the_runner_and_reads_interrupted(
    processes, signum, status, head
):
    # The lost-child stand-in run as the gate itself, at make level 0: the gate the
    # runner started stops with make's three lines and status 2 on every run, which
    # real make does only when the timing falls that way. The runner exits with that
    # 2, not with 128 plus the signal it sent on (`status`, what it exits with when the
    # gate's make dies by the signal), and still reads INTERRUPTED; the same output
    # read as a plain log ends with no line of the gate's: INCOMPLETE, with the note.
    gate = "print('=== Contract tests ===', flush=True)\n" + _LOSTCHILD
    run = processes.start(_runner("run", "--", sys.executable, "-I", "-c", gate, "300"))
    _wait_for_the_slow_phase(processes, run.wait_for)
    run.proc.send_signal(signum)
    assert run.wait() == 2 != status
    text = run.text()
    gate_text = text[: text.index("\n=== Gate summary")]
    assert gate_text == "=== Contract tests ===\nslow start\n" + _lost_ending("make"), text
    lines = _summary_of(text).splitlines()
    assert re.fullmatch(
        rf'=== Gate summary: everything INTERRUPTED \({re.escape(head)}\) during "Contract '
        r'tests" after \d+:\d\d:\d\d \(exit 2\) ===',
        lines[0],
    ), lines[0]
    assert lines[1] == ""
    assert row_status("\n".join(lines))["Contract tests"] == "INTERRUPTED"
    plain = summary(gate_text.splitlines()).splitlines()
    assert plain[1] == (
        f'=== Gate summary: everything INCOMPLETE: the log ends during "Contract tests" '
        f"{_FROM_A_LOG}"
    )
    assert plain[2:4] == [gs.MAKE_LOST_CHILD_NOTE, ""]


def _no_core_files() -> None:
    """Runs in a started process before it execs: neither it nor anything it starts
    writes a core file when SIGQUIT kills it (the core size limit is inherited)."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))


# GNU make 4.3 exits 1 on SIGQUIT (it does not dump core); a make that loses its child
# to the signal (see _LOSTCHILD) stops with 2 instead, before it prints its recipe's line.
_QUIT_STATUS = 1


def _quit_reading(text: str) -> tuple[int, str, bool]:
    """(the gate's exit status; the head of its log read as a plain log, up to the
    phase; whether that reading carries the lost-child note) after a SIGQUIT, by which
    of make's endings the gate's own make (level 0) took."""
    if _lost_its_child(text, 0):
        head = '=== Gate summary: everything INCOMPLETE: the log ends during "Contract tests" '
        return 2, head, True
    return (
        _QUIT_STATUS,
        "=== Gate summary: everything INTERRUPTED (signal 3, SIGQUIT) during ",
        False,
    )


@_needs_make
def test_sigquit_to_the_runner_alone_ends_the_gate_as_a_group_sigquit_ends_a_plain_one(
    processes, make_dir, tmp_path
):
    # Ctrl-\ signals the terminal's foreground group, which holds the runner and the
    # outer make, never the gate in its own session. The runner sends SIGQUIT on
    # unchanged, so the gate ends as a plain gate does when the whole group gets it:
    # make stops, and the stack line, which traps EXIT, INT, TERM, and HUP, dies with
    # no teardown. Before the runner handled it, SIGQUIT killed the runner alone and the
    # gate ran on.
    plain = processes.start(
        _make(make_dir, "everything", "SLOW=300"),
        stderr=subprocess.STDOUT,
        preexec_fn=_no_core_files,
    )
    _wait_for_the_slow_phase(processes, plain.wait_for)
    os.killpg(plain.proc.pid, signal.SIGQUIT)
    plain_status = plain.wait()
    plain_text = plain.text()
    expected_status, expected_head, noted = _quit_reading(plain_text)
    assert plain_status == expected_status, plain_text
    assert "slow end" not in plain_text and "teardown start" not in plain_text
    # Its log reads INTERRUPTED from make's own line, whatever make says of a core
    # (when make lost its child it printed no such line, and the log reads as cut, with
    # the note).
    plain_summary = summary(plain_text.splitlines()).splitlines()
    assert plain_summary[1].startswith(expected_head)
    assert (gs.MAKE_LOST_CHILD_NOTE in plain_summary) == noted, plain_summary

    run = processes.start(
        _runner("run", "--", *_make(make_dir, "everything", "SLOW=300")),
        preexec_fn=_no_core_files,
    )
    _wait_for_the_slow_phase(processes, run.wait_for)
    run.proc.send_signal(signal.SIGQUIT)
    status = run.wait()
    text = run.text()
    assert status == _quit_reading(text)[0], text
    assert "slow start" in text and "slow end" not in text
    assert "=== Integration tests ===" not in text and "teardown start" not in text
    lines = _summary_of(text).splitlines()
    assert lines[0].startswith(
        '=== Gate summary: everything INTERRUPTED (signal 3, SIGQUIT) during "Contract tests" '
    ), lines[0]
    assert lines[0].endswith(f"(exit {status}) ===")
    assert row_status("\n".join(lines))["Contract tests"] == "INTERRUPTED"
    assert not [p for p in tmp_path.rglob("core*") if p.is_file()]


@_needs_make
def test_the_documented_group_stop_of_a_detached_run_stops_the_gate_once_with_its_teardown(
    processes, make_dir
):
    # `kill -TERM -- -<pid>` on the outer make's group: the runner gets SIGTERM from
    # the kill and again from the outer make, which passes SIGTERM to its children.
    run = processes.start(
        _make(make_dir, "everything-withsummary", "SLOW=300"), stderr=subprocess.STDOUT
    )
    _wait_for_the_slow_phase(processes, run.wait_for)
    os.killpg(run.proc.pid, signal.SIGTERM)
    seen = run.wait()
    text = run.text()
    gate_status = _assert_stopped_at_once_with_its_teardown(
        text, "signal 15, SIGTERM", signal.SIGTERM, 143, gate=1
    )
    _assert_outer_make_ended(text, seen, signal.SIGTERM, gate_status)


@_needs_make
@pytest.mark.parametrize(
    "signals",
    [
        # The gate's line reads `Quit`; the outer make's reads the runner's status.
        (signal.SIGQUIT,),
        # The gate's line reads `Error 130`; the outer make's reads `Error 143`.
        (signal.SIGINT, signal.SIGTERM),
    ],
    ids=["SIGQUIT", "SIGINT-then-SIGTERM"],
)
def test_a_wrapper_log_is_summarized_from_the_gate_s_line_not_the_outer_make_s(
    processes, make_dir, tmp_path, signals
):
    # The outer make prints its own line after the summary, with the runner's exit
    # status: summarizing the whole log reads the signal the run's own summary names.
    first = signals[0]
    gate = _HeldTeardowns(
        processes,
        make_dir,
        "SLOW=300",
        target="everything-withsummary",
        preexec_fn=_no_core_files,
    )
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(first)
    if len(signals) > 1:
        # The second signal lands while the first one's teardown is held.
        gate.wait_for_teardown(1)
        gate.signal(signals[1])
        gate.wait_for_teardown(2)
    seen, text = gate.finish()
    expected = f"=== Gate summary: everything INTERRUPTED (signal {first}, {first.name}) during "
    assert _summary_of(text).startswith(expected), text
    if len(signals) > 1:
        # The SIGTERM cut short the teardown the trap started for the SIGINT, and the
        # trap, run for the SIGTERM, and then the EXIT trap ran it again to its end,
        # once each: the second SIGTERM, from the gate's make, starts no teardown.
        assert text.count("teardown start") == 3 and text.count("teardown done") == 2, text
        assert text.count("teardown start\nteardown done\n") == 2, text
    # Which of make's endings (see _lost_its_child) the outer make, the gate's own make,
    # and the long phase's sub-make took.
    at = text.index("\n=== Gate summary")
    outer_lost = _lost_its_child(text[at:], 0)
    gate_lost = _lost_its_child(text[:at], 1)
    outer = re.findall(r"^make: \*\*\* \[Makefile:\d+: everything-withsummary\] (.+)$", text, re.M)
    if outer_lost:
        # It printed make's three lines in place of its own line, and exited 2.
        assert outer == [] and seen == 2, text
    else:
        # The outer make's line names another signal or none, so reading it would differ.
        assert len(outer) == 1, text
        assert gs._SIGNAL_STATUSES.get(outer[0], gs._SIGNAL_REASONS.get(outer[0])) != first, text
    # The gate's own line decides, by which ending the run took: the long phase's make
    # losing its child leaves `Error 2` there after a SIGINT, and the gate's make losing
    # its child leaves no line of its own, so only the outer make's line, if any, is
    # read: FAILED from it, or with none a log cut short, each with the note.
    plain = summary(text.splitlines()).splitlines()
    if gate_lost:
        # Neither reading names a signal, and both carry the note, last before the
        # table.
        reading = "INCOMPLETE: the log ends during" if outer_lost else "FAILED in"
        assert plain[1].startswith(f'=== Gate summary: everything {reading} "Contract tests" ')
        assert _note_block(plain)[-1] == gs.MAKE_LOST_CHILD_NOTE, plain
        assert plain.count(gs.MAKE_LOST_CHILD_NOTE) == 1, plain
    elif first == signal.SIGINT and _slow_make_lost_its_child(text, 2):
        assert plain[1].startswith('=== Gate summary: everything FAILED in "Contract tests" ')
        assert plain[3] == gs.MAKE_LOST_CHILD_NOTE
    else:
        assert plain[1].startswith(expected)
        assert gs.MAKE_LOST_CHILD_NOTE not in plain
    assert not [p for p in tmp_path.rglob("core*") if p.is_file()]


@_needs_make
@pytest.mark.parametrize(
    ("first", "head"),
    [
        (signal.SIGTERM, "signal 15, SIGTERM"),
        (signal.SIGHUP, "signal 1, SIGHUP, sent to the gate as SIGTERM"),
    ],
    ids=["SIGTERM", "SIGHUP"],
)
def test_a_repeated_signal_is_not_sent_on_so_it_cannot_cut_the_teardown_short(
    processes, make_dir, first, head
):
    # A SIGTERM while the teardown the first signal started runs is not sent on. After
    # a SIGHUP too: the runner sends a hangup on as SIGTERM, so the SIGTERM is a repeat.
    # The stack line traps HUP as well (issue #1999), so a hangup sent on as itself
    # would also tear down, but the SIGTERM after it would then be sent on and cut that
    # teardown short (three teardowns started, not two). The teardown is held until the
    # runner has handled the SIGTERM (a teardown of 3 s let a slow test send it after the
    # last teardown had ended, and pass over a runner that sends repeats on).
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", runner=True)
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    runner = gate.run.proc
    runner.send_signal(first)
    gate.wait_for_teardown(1)
    _see_signal_handled(
        runner.pid,
        lambda: runner.send_signal(signal.SIGTERM),
        "the runner to handle the repeated SIGTERM",
    )
    seen, text = gate.finish()
    assert seen == _assert_stopped_at_once_with_its_teardown(text, head, signal.SIGTERM, 143)


# Makes the pty its controlling terminal in a new session, then runs the command: the
# command is then the terminal's foreground job, as `make` typed at a shell prompt is.
_FOREGROUND = (
    "import fcntl, os, sys, termios\n"
    "os.setsid()\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)


@_needs_make
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the pty test reads /proc")
def test_ctrl_c_in_a_terminal_stops_a_foreground_run_and_the_gate_may_use_the_terminal(
    processes, make_dir
):
    master, slave = os.openpty()
    received = bytearray()

    def read_terminal():
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:  # EIO once every process holding the terminal has exited
                return
            if not chunk:
                return
            received.extend(chunk)

    reader = threading.Thread(target=read_terminal, daemon=True)
    try:
        run = processes.start(
            [
                sys.executable,
                "-I",
                "-c",
                _FOREGROUND,
                *_make(make_dir, "everything-withsummary", "SLOW=300"),
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=False,
        )
        os.close(slave)
        slave = None
        reader.start()

        def text() -> str:
            return bytes(received).decode("utf-8", errors="replace").replace("\r\n", "\n")

        # The gate ran `ttyuser` (it changed the terminal's modes and was not stopped
        # for it), then reached the long phase.
        def wait_for_text(needle: str) -> None:
            wait_until(lambda: needle in text() or run.proc.poll() is not None, repr(needle))
            assert needle in text(), text()

        _wait_for_the_slow_phase(processes, wait_for_text)
        assert "tty modes set and restored" in text(), text()
        os.write(master, b"\x03")  # Ctrl-C: the terminal signals its foreground group
        seen = run.wait()
        reader.join(DEADLINE)
        assert not reader.is_alive()
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)
    output = text()
    # The terminal echoes the typed Ctrl-C as `^C` ahead of the next line it shows;
    # without it, the transcript is the gate's own output, read as a plain log too.
    gate_output = output.replace("^C", "", 1)
    gate_status = _assert_stopped_at_once_with_its_teardown(
        gate_output, "signal 2, SIGINT", signal.SIGINT, 130, gate=1
    )
    _assert_outer_make_ended(gate_output, seen, signal.SIGINT, gate_status)


def test_the_fake_everything_used_above_prints_only_table_headers():
    # The fake gate must speak the real table, or the tests above prove nothing.
    titles = re.findall(r'"=== (.+?) ==="', _FAKE_EVERYTHING)
    for title in titles:
        expanded = title.replace("$(GATEWAY_URL)", "https://localhost")
        assert any(p.fullmatch(expanded) for p in PATTERNS) or title.startswith("Tearing down"), (
            title
        )


# --- Whole gate recipes over stubbed steps --------------------------------------------
#
# The stand-in above runs the `everything` stack line's traps over a chain of its own.
# The tests below run whole recipe lines from the Makefile, verbatim: the `everything`
# and `master` stack lines (from the line that sets the traps to the end of the recipe)
# and the six other recipes whose shell traps INT, TERM, and HUP. Every step they start is a
# stub: a sub-make runs the scratch Makefile's match-anything rule (the `phase` stub),
# and `docker` and `uv` are stubs found first on PATH. No container starts and no real
# phase runs. Each stub appends `start <step>` and `end <step>` to a log, and a step
# named in STEP_HOLD, or the step that starts STEP_HOLD_AT-th, appends `hold <n> <step>`
# and waits for the file `release-<n>` or `release-all`, so a test signals a recipe
# while that step certainly runs. The steps of one run start one after another, so
# their order numbers are the same on every run of a recipe. `docker ps --format ...`
# prints the container names in STEP_RUNNING (none by default), so a lab recipe can
# find its lab already up. With STEP_STRICT set, every stub writes before it does
# anything else and fails when a write fails, as a command strict about its output
# would; `docker inspect` reports a lab container on the stack's network, and
# `docker compose config --images` names an ai-orchestrator image, for the real
# recipes of nos-detach and check-image-lock.

_STEP = r"""
import os, signal, stat, sys, time

if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
step = " ".join([name, *args])
directory = os.environ["STEP_DIR"]


def log(line):
    fd = os.open(os.path.join(directory, "steps"), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


def take(kind):
    number = 1
    while True:
        try:
            os.close(os.open(os.path.join(directory, f"{kind}-{number}"), os.O_CREAT | os.O_EXCL))
            return number
        except FileExistsError:
            number += 1


def listed(variable):
    return any(step.startswith(p) for p in os.environ.get(variable, "").split("\n") if p)


ordinal = take("started")
log("start " + step)
if os.environ.get("STEP_STRICT"):
    # A command that fails when it cannot write its output: it writes its step to
    # stdout and to stderr (nothing to a pipe, which a `$(...)` or a `|` reads, but a
    # write of no bytes, which fails on what refuses writes), and a failed write ends
    # it with status 1 before its `end`.
    for fd in (1, 2):
        try:
            piped = stat.S_ISFIFO(os.fstat(fd).st_mode)
            os.write(fd, b"" if piped else (step + "\n").encode())
        except OSError:
            log(f"unwritable {fd} {step}")
            sys.exit(1)
if name == "docker":
    if args[-3:] == ["ps", "-q", "auth"]:
        print("stub-auth", flush=True)
    elif args[:2] == ["ps", "--format"] and os.environ.get("STEP_RUNNING"):
        # One write: `grep -q` stops reading at its first match, and a second write
        # could then fail with EPIPE and end the stub before its hold.
        print("\n".join(os.environ["STEP_RUNNING"].split()), flush=True)
    elif args[:1] == ["inspect"] and "{{.State.Health.Status}}" in args:
        print("healthy", flush=True)
    elif args[:1] == ["inspect"] and "{{json .NetworkSettings.Networks}}" in args:
        # Attached to the network nos-detach looks for, so it detaches.
        project = os.environ.get("COMPOSE_PROJECT_NAME") or "herd-dev-stub"
        print('{"%s_herd-net":{}}' % project, flush=True)
    elif args[:3] == ["compose", "config", "--images"]:
        print("herd-stub-ai-orchestrator", flush=True)
if listed("STEP_HOLD") or os.environ.get("STEP_HOLD_AT") == str(ordinal):
    number = take("hold")
    log(f"hold {number} {step}")
    releases = [os.path.join(directory, f) for f in (f"release-{number}", "release-all")]
    end = time.monotonic() + 300
    while not any(os.path.exists(r) for r in releases) and time.monotonic() < end:
        time.sleep(0.02)
log("end " + step)
sys.exit(1 if listed("STEP_FAIL") else 0)
"""

# The make variables the recipes below read, with harmless values; a recipe that reads
# one not listed here fails `_recipe_makefile`, so a new variable is a decision here.
_STUB_VARIABLES = """\
SUBMAKE := $(MAKE)
GATE_PROJECT := herd-gate-stub
TEST_STACK_COMPOSE_FILE := docker-compose.yml
EVERYTHING_LOAD ?= 1
GATEWAY_URL := https://gate.invalid
GATEWAY_URL_TO_OPEN := https://gate.invalid
GATEWAY_BIND := 192.0.2.1
DEV_PROJECT := herd-dev-stub
LDAP_COMPOSE := docker compose -p herd-ldap-stub
OIDC_COMPOSE := docker compose -p herd-oidc-stub
NOS_LAB_CONTAINERS := nos-test-srl nos-test-frr
NOS_DIALECT_TESTS := tests/nos_lab/dialect_stub.py
NOS_FEATURE_TESTS := tests/nos_lab/feature_stub.py
HERD_TEST_LDAP_HOST := 192.0.2.1
HERD_TEST_LDAP_PORT := 3389
HERD_TEST_OIDC_HOST := 192.0.2.1
HERD_TEST_OIDC_PORT := 5556
OIDC_STACK_LOAD ?= 0
OIDC_STACK_REDIRECT_URI := https://gate.invalid/api/auth/oidc/callback
LOAD_HOST := https://gate.invalid
HERD_LOAD_RESULTS_DIR := /tmp/herd-load-results-stub
lab_start_failed = echo "$(1) did not start"
GATE_COMPOSE := docker compose -p herd-gate-stub
NOS_COMPOSE := docker compose -p herd-nos-stub
"""

# The make variables the recipes read that hold shell code of their own, as the Makefile
# defines them: the tests run that code, never a stand-in.
_REAL_VARIABLES = ("HUNG_UP_TERMINAL_TO_NULL",)


def _real_variables() -> str:
    text = _MAKEFILE.read_text()
    lines = []
    for name in _REAL_VARIABLES:
        (line,) = re.findall(rf"^{name} :?= .*$", text, re.M)
        lines.append(line + "\n")
    return "".join(lines)


def _recipe_text(target: str) -> str:
    lines = recipe_lines(_MAKEFILE.read_text(), target)
    if target in ("everything", "master"):
        lines = lines[next(i for i, line in enumerate(lines) if " trap '" in line) :]
    return "".join("\t" + "\\\n\t".join(line.split("\n")) + "\n" for line in lines)


# The targets the trap lines' cleanups run through a sub-make: `_master-stack-down` and
# the `test-e2e-stop` it runs, the three labs' teardowns, and nos-detach.
_CLEANUP_TARGETS = (
    "_master-stack-down",
    "test-e2e-stop",
    "ldap-down",
    "oidc-down",
    "nos-down",
    "nos-detach",
)


def _recipe_makefile(target: str, real: tuple[str, ...] = ()) -> str:
    """A scratch Makefile whose `target` runs the Makefile's own recipe for it, verbatim
    (for `everything` and `master`, from the stack line to the end of the recipe), as
    does each target `real` names, and whose every other target is the `phase` stub."""
    rules = "".join(f"{name}:\n{_recipe_text(name)}\n" for name in (target, *real))
    variables = _STUB_VARIABLES + _real_variables()
    defined = set(re.findall(r"^(\w+) [:?]?=", variables, re.M)) | {"MAKE"}
    unknown = set(re.findall(r"\$\((\w+)\)", rules)) - defined
    assert not unknown, f"{target} reads make variables the stub does not set: {unknown}"
    return f"{variables}\n{rules}Makefile: ;\n\n%:\n\t@phase $@\n"


@dataclass(frozen=True)
class _Target:
    """A recipe whose shell traps INT, TERM, and HUP: the step its trap tears down with
    (`teardown`), the trap's first step when that is another one (`trap_first`), the
    prefixes of every step its traps start (`trap_steps`, by default `teardown` alone),
    the text a green run ends with (`done`), the first step its traps are armed for
    (`armed_from`, None for its first step), and the first step from which a signal must
    start a teardown, since something is up to tear down (`due_from`, None for every
    step its traps are armed for). These name what the recipe does, never where its
    `sig` checks sit: the tests find every step from a green run."""

    name: str
    teardown: str
    done: str | None = None
    trap_first: str | None = None
    trap_steps: tuple[str, ...] = ()
    armed_from: str | None = None
    due_from: str | None = None


@dataclass(frozen=True)
class _Recipe:
    """A recipe signalled while one named step runs (`hold`); `later` is the step that
    must not start after it (None when `hold` is the recipe's last step)."""

    target: _Target
    hold: str
    later: str | None


_STACK_DOWN = "phase _master-stack-down"
_EVERYTHING_DONE = "=== everything complete: gate stack left running and seeded at "
_MASTER_DONE = "=== master complete: gate stack torn down"
_RECREATE = "docker compose up -d --no-deps --force-recreate auth"
# `restore` runs only `docker` commands; the steps it must never reach run `uv`. The
# steps before its traps are set probe the stack and bring the lab up.
_LAB_RESTORE = {
    "teardown": "docker network disconnect",
    "trap_first": _RECREATE,
    "trap_steps": ("docker ",),
    "armed_from": _RECREATE,
}
_TARGETS = {
    target.name: target
    for target in (
        _Target("everything", _STACK_DOWN, _EVERYTHING_DONE),
        _Target("master", _STACK_DOWN, _MASTER_DONE),
        _Target("_gate-ldap-tests", "phase ldap-down", due_from="phase ldap-up"),
        _Target("_gate-oidc-tests", "phase oidc-down", due_from="phase oidc-up"),
        _Target("nos-test-dialect", "phase nos-down", due_from="phase nos-up"),
        # The network probe runs before the traps are set and leaves nothing to undo.
        _Target("nos-test-feature", "phase nos-detach", armed_from="phase nos-attach"),
        _Target("_gate-ldap-stack-tests", **_LAB_RESTORE),
        _Target("_gate-oidc-stack-tests", **_LAB_RESTORE),
    )
}
_EVERYTHING, _MASTER = _TARGETS["everything"], _TARGETS["master"]
_RECIPES = {
    "everything-first-phase": _Recipe(
        _EVERYTHING, "phase _master-stack-up", "phase _master-wait-healthy"
    ),
    "everything-middle-phase": _Recipe(
        _EVERYTHING, "phase test-contract", "phase test-integration"
    ),
    "everything-last-phase": _Recipe(_EVERYTHING, "phase _gate-ai-mock-off", None),
    "master-middle-phase": _Recipe(_MASTER, "phase test-contract", "phase test-integration"),
    "master-last-phase": _Recipe(_MASTER, "phase _gate-pg-live-tests", None),
    "_gate-ldap-tests": _Recipe(_TARGETS["_gate-ldap-tests"], "phase test-auth-ldap", None),
    "_gate-oidc-tests": _Recipe(_TARGETS["_gate-oidc-tests"], "phase test-auth-oidc", None),
    "nos-test-dialect": _Recipe(_TARGETS["nos-test-dialect"], "uv run pytest", None),
    "nos-test-feature": _Recipe(_TARGETS["nos-test-feature"], "phase nos-attach", "phase seed-nos"),
    "_gate-ldap-stack-tests": _Recipe(_TARGETS["_gate-ldap-stack-tests"], _RECREATE, "uv "),
    "_gate-oidc-stack-tests": _Recipe(_TARGETS["_gate-oidc-stack-tests"], _RECREATE, "uv "),
}
_STACK_LINES = [n for n in _RECIPES if n.startswith(("everything", "master"))]
_SHELLS = ["/bin/sh", "/bin/bash"]
# The signal list of a recipe's signal trap, as a pattern: an upper-case list of signal
# names, in any order, that holds TERM (INT, TERM, and HUP since issue #1999: a closed
# terminal sends its foreground group SIGHUP, and dash runs no EXIT trap when a signal
# it does not trap kills it). The tests find the trap by this pattern, not by its exact
# list or order, so a trap that loses a signal still runs here and fails by what it
# does, and a list in another order is the same trap.
_SIGNAL_TRAP = r"(?:[A-Z]+ )*TERM(?: [A-Z]+)*"
_SIGNAL_TRAP_RULE = (
    "every trap line sets one signal trap for INT, TERM, and HUP (issue #1999; "
    "docs/specs/DEVELOPMENT.md, the gate's stop guidance)"
)
# Any trap command of a recipe line, EXIT or signals, as the line spells it.
_ANY_TRAP = re.compile(r"\btrap (?:'[^']*'|\S+) [A-Z][A-Z ]*; ")


# Make's shell for a test that must know how a recipe line ended when make's own report
# of it cannot be read (make writes it to the terminal the test hung up): it runs the
# line under STEP_SHELL and appends the line's status and text to `lines`, then ends as
# the line did. It stays alive through the signals the tests send, so it sees the end;
# the shell it starts gets them at their defaults (a handler does not outlive exec).
# It passes nothing on: a SIGTERM make sends on to its recipe line stops here, so a
# group SIGTERM reaches the line's shell once, not twice (the tests that pin the second
# copy run without it).
_LINE_SHELL = r"""
import json, os, signal, subprocess, sys

for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
    signal.signal(signum, lambda *_: None)
status = subprocess.call([os.environ["STEP_SHELL"], *sys.argv[1:]])
fd = os.open(os.path.join(os.environ["STEP_DIR"], "lines"), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
os.write(fd, (json.dumps([128 - status if status < 0 else status, sys.argv[-1]]) + "\n").encode())
os.close(fd)
if status < 0:
    try:
        signal.signal(-status, signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    os.kill(os.getpid(), -status)
    status = 128 - status
sys.exit(status)
"""


class _StubbedRecipe:
    """Real make running one real recipe over the stubs, under `shell`, holding the
    steps `hold` names or the `hold_at`-th step to start; with `wrap`, under the
    summary's runner. With `signal_after_traps` (a signal name, `TERM` or `HUP`), the
    recipe's shell sends itself that signal right after the command that sets its
    signal trap, so the trap runs before any later step can start: the one insertion
    into the recipe's text. With `running`, `docker ps` reports those containers up;
    with `fail`, the steps that start with it exit 1. With `makefile`, that text runs in
    place of `_recipe_makefile(target.name)` (a test that edits a trap passes it), and
    SIGNALLED names a file of this run's own for `_second_signal()`. With `strict`, every
    stub fails when it cannot write its output (STEP_STRICT); with `report_lines`, make
    runs each recipe line through `_LINE_SHELL`, which runs it under `shell` and records
    how it ended (`lines()`); with `terminal` (a pty's slave end), make runs as that
    terminal's foreground job, stdin, stdout, and stderr on it; with `runner_script`,
    the run's directory holds scripts/gate_summary.py. `start` goes to
    `Processes.start` (`preexec_fn`, say)."""

    def __init__(
        self,
        processes: Processes,
        target: _Target,
        shell: str,
        *args: str,
        hold: str = "",
        hold_at: int | None = None,
        wrap: bool = False,
        signal_after_traps: str = "",
        running: str = "",
        fail: str = "",
        makefile: str | None = None,
        strict: bool = False,
        report_lines: bool = False,
        terminal: int | None = None,
        runner_script: bool = False,
        **start,
    ):
        self.processes = processes
        self.target = target
        self.shell = shell
        self.dir = processes.tmp_path / f"recipe-{len(processes.popens)}"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(parents=True)
        for stub in ("phase", "docker", "uv"):
            path = bin_dir / stub
            path.write_text(f"#!{sys.executable} -I\n{_STEP}")
            path.chmod(0o755)
        if runner_script:
            (self.dir / "scripts").mkdir()
            shutil.copy2(_SCRIPT_PATH, self.dir / "scripts" / "gate_summary.py")
        if makefile is None:
            makefile = _recipe_makefile(target.name)
        if signal_after_traps:
            # After the line's last trap command, so every trap it sets is set first.
            traps = list(_ANY_TRAP.finditer(makefile))
            assert any(re.search(rf" {_SIGNAL_TRAP}; $", t.group(0)) for t in traps), (
                f"the {target.name} recipe sets no signal trap: {_SIGNAL_TRAP_RULE}"
            )
            at = traps[-1].end()
            makefile = f"{makefile[:at]}kill -s {signal_after_traps} $$$$; {makefile[at:]}"
        (self.dir / "Makefile").write_text(makefile)
        self.signalled = self.dir / "signalled"
        environ = dict(processes.env)
        environ.update(
            PATH=f"{bin_dir}{os.pathsep}{environ.get('PATH', '')}",
            STEP_DIR=str(self.dir),
            STEP_HOLD=hold,
            STEP_HOLD_AT="" if hold_at is None else str(hold_at),
            STEP_RUNNING=running,
            STEP_FAIL=fail,
            STEP_STRICT="1" if strict else "",
            STEP_SHELL=shell,
            SIGNALLED=str(self.signalled),
        )
        if report_lines:
            # Make runs every recipe line, its sub-makes' too, through this shell.
            path = bin_dir / "line-shell"
            path.write_text(f"#!{sys.executable} -I\n{_LINE_SHELL}")
            path.chmod(0o755)
            shell = str(path)
        make = ["make", "--no-print-directory", "-C", str(self.dir), target.name]
        command = [*make, f"SHELL={shell}", *args]
        if wrap:
            command = _runner("run", "--", *command)
        if terminal is not None:
            command = [sys.executable, "-I", "-c", _FOREGROUND, *command]
            start.update(stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=False)
        start.setdefault("stderr", subprocess.STDOUT)
        self.wrapped = wrap
        self.run = processes.start(command, env=environ, **start)

    def steps(self) -> list[str]:
        try:
            return (self.dir / "steps").read_text().splitlines()
        except FileNotFoundError:
            return []

    def wait_for_hold(self, number: int, step: str) -> None:
        prefix = f"hold {number} "
        wait_until(
            lambda: (
                any(s.startswith(prefix) for s in self.steps()) or self.run.proc.poll() is not None
            ),
            f"hold {number} ({step})",
        )
        held = [s for s in self.steps() if s.startswith(prefix)]
        assert held and held[0][len(prefix) :].startswith(step), (self.steps(), self.run.text())

    def runs_step(self, step: str) -> bool:
        """Whether the stub of the step (its whole command) is running."""
        name, *args = step.split(" ")
        stub = str(self.dir / "bin" / name)
        return _running(self.processes.token, sys.executable, "-I", stub, *args)

    def lines(self) -> list[tuple[int, str]]:
        """How each recipe line `_LINE_SHELL` ran ended, in order: its status (128 plus N
        when its shell died by signal N) and its text."""
        try:
            text = (self.dir / "lines").read_text()
        except FileNotFoundError:
            return []
        return [(status, script) for status, script in map(json.loads, text.splitlines())]

    def release(self, number: int | None = None) -> None:
        (self.dir / (f"release-{number}" if number else "release-all")).touch()

    def shell_pid(self) -> int:
        """The recipe line's shell: the child of make that runs `<shell> -c`."""
        make = self.run.proc.pid
        if self.wrapped:
            (make,) = [p for p in _marked_processes(self.processes.token) if _parent(p) == make]
        wanted = self.shell.encode() + b"\0-c\0"
        (pid,) = [
            p
            for p in _marked_processes(self.processes.token)
            if _parent(p) == make and Path(f"/proc/{p}/cmdline").read_bytes().startswith(wanted)
        ]
        return pid

    def finish(self) -> tuple[int, str, list[str]]:
        self.release()
        status = self.run.wait()
        wait_until(lambda: not _marked_processes(self.processes.token), "the recipe to end")
        return status, self.run.text(), self.steps()


def _started(steps: list[str]) -> list[str]:
    return [s[len("start ") :] for s in steps if s.startswith("start ")]


def _after_hold(steps: list[str], number: int = 1) -> list[str]:
    """The steps that started after hold `number` was taken."""
    at = next(i for i, s in enumerate(steps) if s.startswith(f"hold {number} "))
    return _started(steps[at:])


def _error_line(target: _Target, error: str) -> re.Pattern[str]:
    return re.compile(rf"^make: \*\*\* \[Makefile:\d+: {re.escape(target.name)}\] {error}$", re.M)


def _assert_stopped_at_the_phase_boundary(recipe: _Recipe, text: str, steps: list[str]) -> None:
    """No step but a teardown started after the signal's step, a teardown did, and the
    last teardown started ran to its end."""
    target = recipe.target
    after = _after_hold(steps)
    assert after and all(s.startswith(target.trap_steps or target.teardown) for s in after), steps
    if recipe.later is not None:
        assert not any(s.startswith(recipe.later) for s in after), steps
    downs = [s for s in steps if s.split(" ", 1)[1].startswith(target.teardown)]
    assert downs and downs[-1].startswith("end "), steps
    if target.done is not None:
        assert target.done not in text, text


def _green_run(processes: Processes, target: _Target, shell: str) -> list[str]:
    """Every step a green run of the recipe starts, in order."""
    run = _StubbedRecipe(processes, target, shell)
    status, text, steps = run.finish()
    assert status == 0, text
    return _started(steps)


def _main_steps_and_trap(target: _Target, green: list[str]) -> tuple[list[str], list[str]]:
    """A green run's steps split into the recipe's own and its EXIT trap's (the trap's
    steps from its first, as a green run starts them; `teardown` alone when a green run
    starts no teardown)."""
    first = target.trap_first or target.teardown
    starts = [i for i, step in enumerate(green) if step.startswith(first)]
    if not starts:
        return green, [target.teardown]
    return green[: starts[-1]], green[starts[-1] :]


@_needs_make
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_TARGETS))
def test_a_sigterm_or_sighup_to_the_shell_alone_during_any_step_starts_no_later_step_and_fails(
    processes, name, shell, signum
):
    # A green run lists the recipe's steps; then one run per step, from the first step
    # its traps are armed for, holds that step, sends SIGTERM (or SIGHUP, which a closed
    # terminal sends: issue #1999) to the recipe's shell alone, and releases it. Before
    # the signal trap covered HUP, a SIGHUP killed a dash shell with no teardown at all
    # (dash runs no EXIT trap for a signal it does not trap), and a bash shell ran its
    # EXIT trap and died by the signal, so make named it `Hangup`, not `Error 1`. The
    # shell runs its trap only once the step has ended, then went on with its `&&`
    # chain: a step with no `sig` check before it ran against what the trap had torn
    # down, and a recipe with no check after its last step ended with status 0
    # (`everything` then printed that it left the stack running over a stack the trap
    # had torn down). So after every step: no step starts but the trap's own, whole
    # (the teardown its signal trap starts and the one its EXIT trap starts),
    # the last of them runs to its end, a teardown starts whenever something is up to
    # tear down, and the recipe fails with its line's `Error 1`. One more run has the
    # shell signal itself right after it sets its traps (step 0 below): no step starts
    # but the traps' own there either, which pins the check before the first step. A
    # `sig` check added or removed is covered here with no edit to this test.
    target = _TARGETS[name]
    main, trap = _main_steps_and_trap(target, _green_run(processes, target, shell))
    armed = next(i for i, step in enumerate(main) if step.startswith(target.armed_from or ""))
    due = next(i for i, step in enumerate(main) if step.startswith(target.due_from or main[armed]))
    kind = signum.name.removeprefix("SIG")
    runs = {-1: _StubbedRecipe(processes, target, shell, signal_after_traps=kind)}
    held = {
        i: _StubbedRecipe(processes, target, shell, hold_at=i + 1) for i in range(armed, len(main))
    }
    for i, run in held.items():
        run.wait_for_hold(1, main[i])
        os.kill(run.shell_pid(), signum)
    for run in held.values():
        run.release()
    runs.update(held)
    problems = []
    for i, run in runs.items():
        status, text, steps = run.run.wait(), run.run.text(), run.steps()
        if i >= 0:
            after, due_here = _after_hold(steps), i >= due
        else:
            # Step 0's run starts the steps before the traps are set as a green run does;
            # any other start counts as one after the signal.
            started = _started(steps)
            after = started[armed:] if started[:armed] == main[:armed] else started
            due_here = target.due_from is None
        repeats = len(after) // len(trap)
        wrong = []
        if status != 2:
            wrong.append(f"make exited {status}")
        if not _error_line(target, "Error 1").search(text):
            wrong.append("no `Error 1` line for the recipe")
        if after != trap * repeats:
            wrong.append(f"started after the signal: {after}")
        if due_here and not repeats:
            wrong.append("no teardown")
        if repeats and steps[-1] != f"end {trap[-1]}":
            wrong.append(f"the last teardown did not end: {steps[-1]}")
        if target.done is not None and target.done in text:
            wrong.append("the closing banner")
        if wrong:
            where = f"step {i + 1} ({main[i]})" if i >= 0 else "step 0 (after the traps)"
            problems.append(f"{where}: {'; '.join(wrong)}\n{text}")
    wait_until(lambda: not _marked_processes(processes.token), "the recipes to end")
    assert not problems, "\n".join(problems)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_RECIPES))
def test_a_sigint_to_a_recipe_s_shell_alone_stops_it_at_the_next_step_and_fails_it(
    processes, name, shell
):
    # The signal trap is one trap for INT, TERM, and HUP; the test above sends SIGTERM
    # and SIGHUP during every step, this one SIGINT during one named step of each recipe.
    recipe = _RECIPES[name]
    run = _StubbedRecipe(processes, recipe.target, shell, hold=recipe.hold)
    run.wait_for_hold(1, recipe.hold)
    os.kill(run.shell_pid(), signal.SIGINT)
    status, text, steps = run.finish()
    assert status == 2, (status, text)
    assert _error_line(recipe.target, "Error 1").search(text), text
    _assert_stopped_at_the_phase_boundary(recipe, text, steps)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_RECIPES))
def test_a_sigterm_to_make_alone_stops_the_recipe_at_the_next_step(processes, name, shell):
    # GNU make sends a SIGTERM it gets on to its running recipe's shell alone, waits for
    # it, then dies by the signal. The step is released only once the shell has handled
    # the signal: the shell sleeps in `wait` on the held step, and nothing but a signal
    # wakes it before that step ends, so its count of voluntary context switches rising
    # is make's SIGTERM arriving (`_see_signal_handled`). Released any earlier, a make slow
    # to send it on (one at the lowest priority on a busy core) let the shell reach the
    # next check first.
    recipe = _RECIPES[name]
    run = _StubbedRecipe(processes, recipe.target, shell, hold=recipe.hold)
    run.wait_for_hold(1, recipe.hold)
    make = run.run.proc.pid
    _see_signal_handled(
        run.shell_pid(),
        lambda: os.kill(make, signal.SIGTERM),
        "the shell to handle the SIGTERM make sends on",
    )
    status, text, steps = run.finish()
    assert status in (-signal.SIGTERM, 2), (status, text)
    _assert_stopped_at_the_phase_boundary(recipe, text, steps)


# A group signal: SIGTERM and SIGINT to each stack line, and SIGHUP, which a closed
# terminal sends its foreground group (issue #1999), to every recipe.
_GROUP_SIGNALS = [
    pytest.param(name, signum, id=f"{name}-{signum.name}")
    for name in _RECIPES
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    if name in _STACK_LINES or signum == signal.SIGHUP
]


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize(("name", "signum"), _GROUP_SIGNALS)
def test_a_group_signal_stops_the_recipe_at_once_and_fails_it(processes, name, signum, shell):
    recipe = _RECIPES[name]
    run = _StubbedRecipe(processes, recipe.target, shell, hold=recipe.hold)
    run.wait_for_hold(1, recipe.hold)
    os.killpg(run.run.proc.pid, signum)
    status, text, steps = run.finish()
    assert status in (-signum, 2), (status, text)
    # The held step died by the signal, so it never ended: the next line of the log is
    # a step the trap started (a `restore` trap runs a command of the held step's name).
    at = next(i for i, s in enumerate(steps) if s.startswith("hold 1 "))
    assert steps[at + 1] != f"end {recipe.hold}", steps
    _assert_stopped_at_the_phase_boundary(recipe, text, steps)


@_needs_make
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP], ids=["SIGINT", "SIGHUP"])
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", _STACK_LINES)
def test_a_sigint_or_sighup_to_make_alone_reaches_no_shell_so_the_line_runs_to_its_end(
    processes, name, shell, signum
):
    # GNU make sends SIGINT and SIGHUP on to no child (only SIGTERM): the stack line
    # never learns of it, runs every phase, and leaves its stack as a green run does;
    # make then dies by the signal, so the run fails and prints no closing line.
    recipe = _RECIPES[name]
    run = _StubbedRecipe(processes, recipe.target, shell, hold=recipe.hold)
    run.wait_for_hold(1, recipe.hold)
    os.kill(run.run.proc.pid, signum)
    status, text, steps = run.finish()
    assert status in (-signum, 2), (status, text)
    if recipe.later is not None:
        assert recipe.later in _after_hold(steps), steps
    if recipe.target is _EVERYTHING:
        assert _STACK_DOWN not in _started(steps), steps
    assert recipe.target.done not in text, text


@_needs_make
@pytest.mark.parametrize("shell", ["/bin/dash", "/bin/bash"])
@pytest.mark.parametrize("name", list(_RECIPES))
def test_a_group_sigquit_runs_no_recipe_s_signal_trap(processes, name, shell):
    # SIGQUIT (Ctrl-\\) stays untrapped by decision when HUP joined INT and TERM (issue
    # #1999; stop guidance in docs/specs/DEVELOPMENT.md), so no recipe's signal trap runs
    # for it. dash, make's /bin/sh on Ubuntu, dies by it at once: no teardown and no
    # later step start. bash ignores SIGQUIT in every case, so only the held step dies by
    # it, the line fails on that step's status, and its EXIT trap does what it does on
    # any failure: one run of the trap's steps, as a green run starts them from the
    # trap's first step, and never the signal trap's run as well. The shells are named,
    # not `/bin/sh`, because the two differ here.
    recipe = _RECIPES[name]
    target = recipe.target
    trap = _main_steps_and_trap(target, _green_run(processes, target, shell))[1]
    run = _StubbedRecipe(processes, target, shell, hold=recipe.hold, preexec_fn=_no_core_files)
    run.wait_for_hold(1, recipe.hold)
    os.killpg(run.run.proc.pid, signal.SIGQUIT)
    status, text, steps = run.finish()
    assert status != 0, text
    assert _after_hold(steps) == ([] if shell == "/bin/dash" else trap), (steps, text)
    if target.done is not None:
        assert target.done not in text, text


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_RECIPES))
def test_a_signal_landing_again_during_the_trap_s_teardown_still_fails_the_recipe(
    processes, name, shell
):
    # Two SIGTERMs to the shell alone, one during a step and one during the teardown its
    # trap starts: the second starts no step either, and the recipe still fails.
    recipe = _RECIPES[name]
    first = recipe.target.trap_first or recipe.target.teardown
    run = _StubbedRecipe(processes, recipe.target, shell, hold=f"{recipe.hold}\n{first}")
    run.wait_for_hold(1, recipe.hold)
    shell_pid = run.shell_pid()
    os.kill(shell_pid, signal.SIGTERM)
    run.release(1)
    run.wait_for_hold(2, first)
    os.kill(shell_pid, signal.SIGTERM)
    status, text, steps = run.finish()
    assert status == 2, (status, text)
    _assert_stopped_at_the_phase_boundary(recipe, text, steps)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_TARGETS))
def test_a_green_run_with_sig_set_on_the_command_line_runs_every_step_and_passes(
    processes, name, shell
):
    # Make puts a command-line variable in its recipes' environment; each line sets its
    # own `sig=0` first, so `sig=1` there switches no step off: the run starts what a
    # green run without it starts.
    target = _TARGETS[name]
    run = _StubbedRecipe(processes, target, shell, "sig=1")
    status, text, steps = run.finish()
    assert status == 0, text
    assert _started(steps) == _green_run(processes, target, shell), steps
    if target is _EVERYTHING:
        assert _STACK_DOWN not in _started(steps), steps
    if target.done is not None:
        assert target.done in text, text


def _last_statement() -> list[str]:
    """The `everything` stack line's last line, verbatim, as the commands of its
    `&&` list (a `{ ... }` group or an `if ... fi` is one command)."""
    (line,) = [
        line for line in recipe_lines(_MAKEFILE.read_text(), "everything") if " trap '" in line
    ]
    commands, pending = [], []
    for piece in line.split("\n")[-1].strip().split(" && "):
        pending.append(piece)
        joined = " && ".join(pending)
        words = re.findall(r"[^\s;]+", joined)
        if joined.count("{") == joined.count("}") and words.count("if") == words.count("fi"):
            commands.append(joined)
            pending = []
    assert not pending and "ok=1" in " ".join(commands), line
    return commands


# Where a command can join a trap's body without changing what its other commands do:
# after a lone `;`, after `then`, `else`, or `{`, and after a `case` arm's pattern
# (and, separately, at the body's start and at its end).
_TRAP_COMMAND_STARTS = re.compile(r"(?<!;); |\bthen |\belse |\{ |(?:\bin|;;) \S+\) ")


# The command added: the first time any run of the trap reaches it, it sends its own
# shell a SIGTERM (or a SIGTERM and a SIGINT, which the shell handles one after the
# other), handled right after it, inside the running trap. It runs in a subshell that
# exits with the status it found, so the trap run that signal starts reads in `$?` what
# a signal landing at that place finds there. A bare `kill` would hand that run
# `kill`'s 0, and the place between the signal trap's `case` word and its first
# command, where `$?` is still the status the trap found, would look like one where it
# is 0. Two signals matter under dash: inside a trap, the second of two trap runs in a
# row reads in `$?` the status found on entry to the outermost trap, not the last
# command's.
def _second_signal(kinds: str = "TERM") -> str:
    kills = "; ".join(f"kill -s {kind} $$$$" for kind in kinds.split())
    return f'(s=$$?; [ -e "$$SIGNALLED" ] || {{ : > "$$SIGNALLED"; {kills}; }}; exit $$s)'


_SIGNAL_KINDS = pytest.mark.parametrize(
    "kinds", ["TERM", "TERM INT", "HUP TERM"], ids=["one", "two", "two-with-hup"]
)


def _trap_places(signals: str) -> list[int]:
    """The offsets in the body of the stack line's trap for `signals` where
    `_second_signal()` can go, the body's start first and its end last."""
    body = _trap_body(signals)
    return [0] + [m.end() for m in _TRAP_COMMAND_STARTS.finditer(body)] + [len(body)]


def _trap_body(signals: str) -> str:
    """The body of the stack line's trap whose signal list matches `signals` (`EXIT`, or
    `_SIGNAL_TRAP`)."""
    return _trap_command(signals)[0]


def _trap_command(signals: str) -> tuple[str, str]:
    found = re.findall(rf"\btrap '([^']*)' ({signals});", _stack_trap())
    rule = "an EXIT trap" if signals == "EXIT" else _SIGNAL_TRAP_RULE
    assert len(found) == 1, (
        f"the everything recipe's stack line sets {len(found)} traps matching {signals!r}, "
        f"not one: {rule}"
    )
    return found[0]


def _stack_trap_with_a_second_signal(place: int, signals: str, kinds: str = "TERM") -> str:
    """`_stack_trap()` with `_second_signal(kinds)` added to the body of its trap for
    `signals` at the `place`-th of `_trap_places(signals)`: the one insertion into the
    line."""
    body = _trap_body(signals)
    at = _trap_places(signals)[place]
    send = _second_signal(kinds)
    added = f"; {send}" if at == len(body) else f"{send}; "
    return _stack_trap_with_body(signals, body[:at] + added + body[at:])


def _stack_trap_with_body(signals: str, new_body: str) -> str:
    body, named = _trap_command(signals)
    stack = _stack_trap()
    assert stack.count(f"'{body}' {named};") == 1, stack
    return stack.replace(f"'{body}' {named};", f"'{new_body}' {named};")


def _with_a_second_signal(
    processes: Processes,
    make_dir: Path,
    place: int,
    signals: str = _SIGNAL_TRAP,
    kinds: str = "TERM",
) -> Path:
    """Rewrites the stand-in gate so its trap for `signals` sends its shell the
    signals `kinds` names at `place`; returns the file that shows they were sent."""
    return _with_stack_trap(
        processes, make_dir, _stack_trap_with_a_second_signal(place, signals, kinds)
    )


def _with_stack_trap(processes: Processes, make_dir: Path, stack_trap: str) -> Path:
    (make_dir / "Makefile").write_text(
        _FAKE_EVERYTHING.format(
            wrapper=_wrapper_rule(), stack_trap=stack_trap, variables=_real_variables()
        )
    )
    signalled = processes.tmp_path / "second-signal-sent"
    processes.env["SIGNALLED"] = str(signalled)
    return signalled


def _at_collection(places, signals: str) -> list[int]:
    """`places(signals)` for a parametrize list; one place when the stack line has no such
    trap, so each test that needs it fails with `_trap_command`'s message instead of the
    whole module failing to collect."""
    try:
        return places(signals)
    except AssertionError:
        return [0]


_TRAP_PLACES = range(len(_at_collection(_trap_places, _SIGNAL_TRAP)))
_EXIT_TRAP_PLACES = range(len(_at_collection(_trap_places, "EXIT")))


def _places_before_the_teardown(signals: str) -> list[int]:
    """The indexes into `_trap_places(signals)` of the places a run of that trap passes
    on its way to its teardown: the body's start, before its `case` word, and each place
    in the teardown's own `case` arm up to the teardown command. A place inside another
    arm is not on that way."""
    body = _trap_body(signals)
    teardown = body.index("$(MAKE) _down")
    case = body.rindex("case ", 0, teardown)
    arm = max(m.end() for m in re.finditer(r"(?:\bin|;;) \S+\) ", body[:teardown]))
    return [
        index
        for index, at in enumerate(_trap_places(signals))
        if at <= case or arm <= at <= teardown
    ]


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _TRAP_PLACES)
@_SIGNAL_KINDS
def test_a_signal_inside_the_trap_that_restarts_a_cut_exit_trap_teardown_still_restarts_it(
    processes, make_dir, shell, place, kinds
):
    # Issue #1949. dash and bash run the signal trap again, inside the run already
    # going, for a signal that arrives while it runs: make's copy of a group SIGTERM can
    # land so on a starved core. Here the gate fails by itself, a group SIGTERM cuts
    # the EXIT trap's teardown short, and while the TERM trap runs to start it again a
    # second SIGTERM reaches the shell before, between, or after the trap's commands,
    # each place in turn, with `$?` as it is there. The cut teardown is started again
    # exactly once and runs to its end. (A trap that copied `$?` into a variable and
    # tested it in a later command lost the copy to the inner run, started nothing,
    # and left the stack up: 1 start, 0 done, the CI failure of #1949. A trap that
    # claimed by setting `teardown` to 1 in its `case` word started the teardown twice
    # more when the signal landed between that word and the arm's first command, where
    # `$?` is still the cut teardown's status. One that marked the teardown with
    # `teardown=1` before starting it and took 1 with a non-zero `$?` for a cut one
    # started a third under dash when two signals landed in a row after the teardown
    # had returned 0: the second inner run read the EXIT trap's entry status.)
    signalled = _with_a_second_signal(processes, make_dir, place, kinds=kinds)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=0", "INNER_STATUS=1", f"SHELL={shell}")
    gate.wait_for_teardown(1)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(2)
    status, text = gate.finish()
    assert signalled.exists(), text
    assert _teardowns(text) == ["start", "start", "done"], text
    assert "========== 3 passed" in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,), long_phase_cut=False)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _TRAP_PLACES)
@_SIGNAL_KINDS
def test_a_signal_inside_the_trap_that_tears_down_starts_no_third_teardown(
    processes, make_dir, shell, place, kinds
):
    # Issue #1949. A group SIGTERM during the long phase, and a second SIGTERM to the
    # shell at each place of the TERM trap in turn, with `$?` as it is there: the
    # trap's teardown and the EXIT trap's each run once to their end, and no third
    # starts. (A trap that set `teardown` to 1 only after testing it let the inner run
    # start a teardown of its own between the two, and the outer run then started its
    # own as well. A trap that set it to 1 in its `case` word did the same when the
    # signal landed between that word and the arm's first command: the inner run read
    # 1 there with `$?` still the cut phase's status, and took it for a cut teardown.
    # One that set it to 1 as a command of its own did the same under dash when two
    # signals landed in a row after the teardown had returned 0: the second inner run
    # read the status the trap had found, not the teardown's.)
    signalled = _with_a_second_signal(processes, make_dir, place, kinds=kinds)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", f"SHELL={shell}")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    status, text = gate.finish()
    assert signalled.exists(), text
    assert _teardowns(text) == ["start", "done", "start", "done"], text
    assert "slow end" not in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_signal_while_the_trap_expands_its_case_word_starts_no_third_teardown(
    processes, make_dir, shell
):
    # Issue #1949. A signal can also land while the TERM trap expands its `case` word:
    # here a command substitution added at the end of the word's arithmetic sends the
    # shell a second SIGTERM. dash runs the trap again once the word is expanded, before
    # the arm's first command, so the inner run finds the claim made and `$?` still the
    # cut phase's status; bash runs it while it waits for the substitution, before the
    # claim, so the inner run tears down and the outer run finds that teardown done.
    # Either way the trap's teardown and the EXIT trap's each run once to their end.
    # (A trap that claimed by setting `teardown` to 1 in the word started a third
    # teardown under dash on every run: the inner run took the claim for a teardown
    # that a signal had cut short.)
    body = _trap_body(_SIGNAL_TRAP)
    word = re.search(r"\$\$\(\((.*)\)\) in ", body)
    assert word is not None, body
    send = '$$([ -e "$$SIGNALLED" ] || { : > "$$SIGNALLED"; kill -s TERM $$$$; }; echo 0)'
    new_word = f"$$(( ({word.group(1)}) + {send} )) in "
    signalled = _with_stack_trap(
        processes,
        make_dir,
        _stack_trap_with_body(_SIGNAL_TRAP, body.replace(word.group(0), new_word, 1)),
    )
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", f"SHELL={shell}")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    status, text = gate.finish()
    assert signalled.exists(), text
    assert _teardowns(text) == ["start", "done", "start", "done"], text
    assert "slow end" not in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _EXIT_TRAP_PLACES)
@pytest.mark.parametrize("failing", [False, True], ids=["green", "failing"])
def test_a_signal_inside_the_exit_trap_never_tears_a_green_run_down(
    processes, make_dir, shell, place, failing
):
    # Issue #1949. A SIGTERM to the shell at each place of the EXIT trap in turn, with
    # `$?` as it is there. After a green run the EXIT trap tears nothing down, signal or
    # not; after a failed one it tears down once, and the TERM trap tears down first
    # when the signal lands before the EXIT trap has marked its own teardown. dash hands
    # a command that a nested trap run follows, inside a trap, the status the outer trap
    # found, not its own: an EXIT trap that chose its branch with `if [ "$ok" != 1 ]`
    # tore a green run's stack down when the signal landed right after the test (the
    # exit status, 0, stood for the test's 1), and skipped its teardown on a failed run.
    # A `case` on `$ok` chooses by the word alone.
    signalled = _with_a_second_signal(processes, make_dir, place, "EXIT")
    run = processes.start(
        _make(make_dir, "everything", "SLOW=0", f"INNER_STATUS={int(failing)}", f"SHELL={shell}"),
        stderr=subprocess.STDOUT,
    )
    status, text = run.wait(), run.text()
    if not failing:
        assert status == 0, text
        assert _teardowns(text) == [], text
        assert _EVERYTHING_DONE in text, text
        return
    body = _trap_body("EXIT")
    mark = re.search(r"\bteardown ?= ?1\b", body)
    assert mark is not None, body
    before_mark = _trap_places("EXIT")[place] <= mark.start()
    expected = ["start", "done"] * (2 if signalled.exists() and before_mark else 1)
    assert status == 2, text
    assert _teardowns(text) == expected, text
    assert _EVERYTHING_DONE not in text, text


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _at_collection(_places_before_the_teardown, "EXIT"))
@_SIGNAL_KINDS
def test_a_signal_before_the_exit_trap_s_teardown_still_lets_a_cut_of_it_start_it_again(
    processes, make_dir, shell, place, kinds
):
    # Issue #1949. The gate fails by itself, a signal reaches the shell at each place of
    # the EXIT trap before its teardown in turn, with `$?` as it is there, and a group
    # SIGTERM then cuts the EXIT trap's own teardown short: the TERM trap starts it
    # again and it runs to its end. Where the signal finds no teardown marked, the TERM
    # trap tears down first; that teardown is let run to its end, and the cut lands on
    # the EXIT trap's. (An EXIT trap that marked its teardown with `teardown=1` as a
    # command of its own, before the teardown, let a signal handled between the two
    # find 1 with `$?` 0 and settle it to 2, so the cut teardown was not started again
    # and the stack stayed up: 1 start, 0 done.)
    signalled = _with_a_second_signal(processes, make_dir, place, "EXIT", kinds)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=0", "INNER_STATUS=1", f"SHELL={shell}")
    body = _trap_body("EXIT")
    mark = re.search(r"\bteardown ?= ?1\b", body)
    assert mark is not None, body
    before_mark = _trap_places("EXIT")[place] <= mark.start()
    own = 1
    if before_mark:
        gate.wait_for_teardown(1)
        gate.end_the_running_teardown(shell)
        own = 2
    gate.wait_for_teardown(own)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(own + 1)
    status, text = gate.finish()
    assert signalled.exists(), text
    first = ["start", "done"] if before_mark else []
    assert _teardowns(text) == [*first, "start", "start", "done"], text
    assert "========== 3 passed" in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,), long_phase_cut=False)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _at_collection(_places_before_the_teardown, _SIGNAL_TRAP))
@_SIGNAL_KINDS
def test_a_signal_before_the_trap_s_teardown_still_lets_a_cut_of_it_start_it_again(
    processes, make_dir, shell, place, kinds
):
    # Issue #1949. The gate fails by itself, a group SIGTERM cuts the EXIT trap's
    # teardown short, and while the TERM trap starts it again a signal reaches the shell
    # at each place of the trap before its teardown in turn, with `$?` as it is there; a
    # second group SIGTERM then cuts that restarted teardown short: the trap starts it
    # once more and it runs to its end. (A trap that marked its teardown with
    # `teardown=1` as a command of its own, before the teardown, let a signal handled
    # between the two find 1 with `$?` 0 and settle it to 2, so the second cut was not
    # started again and the stack stayed up: 2 starts, 0 done.)
    signalled = _with_a_second_signal(processes, make_dir, place, kinds=kinds)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=0", "INNER_STATUS=1", f"SHELL={shell}")
    for number in (1, 2):
        gate.wait_for_teardown(number)
        gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(3)
    status, text = gate.finish()
    assert signalled.exists(), text
    assert _teardowns(text) == ["start", "start", "start", "done"], text
    assert "========== 3 passed" in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,), long_phase_cut=False)


# The simple commands of HUNG_UP_TERMINAL_TO_NULL as the Makefile defines it: each test
# (with the redirections that follow it), each `echo`, and each `command exec`. A
# signal can be handled right after any one of them.
_HANG_UP_COMMAND = re.compile(r"\[ [^]]*\](?: \d*>>?\S+)*|\becho \w+|\bcommand exec [^;]*?(?=;|$)")


def _hang_up_check() -> str:
    """The right-hand side of the Makefile's HUNG_UP_TERMINAL_TO_NULL, verbatim."""
    (text,) = re.findall(r"^HUNG_UP_TERMINAL_TO_NULL :?= (.*)$", _MAKEFILE.read_text(), re.M)
    return text


def _hang_up_commands() -> list[re.Match[str]]:
    """Where each simple command of `_hang_up_check()` is: every test it makes and at
    least one `command exec`, or the places below would leave one out."""
    text = _hang_up_check()
    found = list(_HANG_UP_COMMAND.finditer(text))
    tests = [m for m in found if m.group(0).startswith("[ ")]
    assert len(tests) == text.count("[ ") > 0, (found, text)
    assert any(m.group(0).startswith("command exec") for m in found), (found, text)
    return found


_HANG_UP_PLACES = range(len(_at_collection(lambda _: _hang_up_commands(), "")))


def _hang_up_with_a_signal(place: int) -> str:
    """The Makefile's HUNG_UP_TERMINAL_TO_NULL line with `_second_signal()` run right
    after its `place`-th simple command, in a `{ ...; }` group that keeps the command's
    status: the trap shell handles that SIGTERM right there (a command inside the
    command substitution sends it to the trap shell, `$$`, which handles it once the
    substitution has ended)."""
    text = _hang_up_check()
    command = _hang_up_commands()[place]
    wrapped = f"{{ {command.group(0)}; {_second_signal()}; }}"
    before, after = text[: command.start()], text[command.end() :]
    return f"HUNG_UP_TERMINAL_TO_NULL := {before}{wrapped}{after}\n"


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _HANG_UP_PLACES)
def test_a_signal_inside_the_hang_up_check_of_the_trap_that_tears_down_loses_no_teardown_line(
    processes, make_dir, shell, place
):
    # Issue #2046. A group SIGTERM during the long phase, and a second SIGTERM handled
    # right after each command of HUNG_UP_TERMINAL_TO_NULL in turn, inside the TERM
    # trap that tears down (the first trap to run it here), the way make's own copy of
    # the group SIGTERM would land if it came late (inferred from the CI logs and
    # reproduced by delaying that copy): the log, a file, keeps both teardowns' lines.
    # (`[ -t 1 ] || [ ! -c /dev/fd/1 ] || command exec >/dev/null` in the trap's own
    # shell lost them under dash when the signal landed right after the second test:
    # the nested trap run handed that test the status found on entry to the trap, so
    # the `||` went on to the redirection and every later line went to the null device;
    # the CI runs gave up waiting for the teardown's `teardown start`.)
    (make_dir / "Makefile").write_text(
        _FAKE_EVERYTHING.format(
            wrapper=_wrapper_rule(),
            stack_trap=_stack_trap(),
            variables=_hang_up_with_a_signal(place),
        )
    )
    signalled = processes.tmp_path / "second-signal-sent"
    processes.env["SIGNALLED"] = str(signalled)
    gate = _HeldTeardowns(processes, make_dir, "SLOW=300", f"SHELL={shell}")
    _wait_for_the_slow_phase(processes, gate.run.wait_for)
    gate.signal(signal.SIGTERM)
    gate.wait_for_teardown(1)
    gate.end_the_running_teardown(shell)
    gate.wait_for_teardown(2)
    status, text = gate.finish()
    reached = signalled.exists()
    assert _teardowns(text) == ["start", "done", "start", "done"], (reached, text)
    assert "=== Tearing down ephemeral gate stack ===" in text, text
    assert "slow end" not in text and "=== Integration tests ===" not in text
    _assert_gate_make_ended(text, status, (signal.SIGTERM,))
    # The first command runs on every run, so this place is never one the run skips.
    if place == 0:
        assert reached, text


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_signal_handled_anywhere_in_the_last_statement_fails_the_run_unless_after_it(
    processes, shell, tmp_path
):
    # The shell runs a pending trap between the commands of an `&&` list, so a signal can
    # be handled between any two commands of the line's last statement, the one that sets
    # `ok=1`. Each run here has the line send its own shell a SIGTERM at one of those
    # places, through the real traps, read from the Makefile: handled before the last
    # check, the stack is torn down (by the trap, or by the EXIT trap once the check has
    # set `ok` back to 0) and the run fails with no closing banner; handled after it,
    # nothing is torn down and the run passes. The check used to come before `ok=1`, and
    # a signal handled between the two tore the stack down, then let `ok=1` and the
    # banner through with status 0.
    commands = _last_statement()
    for at in range(len(commands) + 1):
        directory = tmp_path / f"last-{at}"
        directory.mkdir()
        line = [*commands[:at], "kill -s TERM $$$$", *commands[at:]]
        (directory / "Makefile").write_text(
            f"{_real_variables()}everything:\n"
            f"\t{_stack_trap()} \\\n"
            f"\t\ttrue && {' && '.join(line)}\n"
            '\t@echo "=== everything complete ==="\n'
            "_down:\n\t@echo teardown start; echo teardown done\n"
        )
        run = processes.start(
            ["make", "--no-print-directory", "-C", str(directory), "everything", f"SHELL={shell}"],
            stderr=subprocess.STDOUT,
        )
        status, text = run.wait(), run.text()
        if at == len(commands):
            assert status == 0, (at, text)
            assert "teardown start" not in text, (at, text)
            assert "=== everything complete ===" in text, (at, text)
        else:
            assert status == 2, (at, text)
            assert _error_line(_EVERYTHING, "Error 1").search(text), (at, text)
            assert text.count("teardown start") == text.count("teardown done") >= 1, (at, text)
            assert "=== everything complete ===" not in text, (at, text)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_the_runner_reads_a_run_its_stack_line_shell_stopped_alone_as_failed_never_passed(
    processes, shell
):
    # The runner sent no signal here, so its reading comes from the gate's status: make's
    # 2 after the stack line ended with 1. Read as a plain log, the gate's own line names
    # the gate's recipe failing. Neither reading is `passed`.
    recipe = _RECIPES["everything-middle-phase"]
    run = _StubbedRecipe(processes, recipe.target, shell, hold=recipe.hold, wrap=True)
    run.wait_for_hold(1, recipe.hold)
    os.kill(run.shell_pid(), signal.SIGTERM)
    run.release()
    wrapped = run.run
    assert wrapped.wait() == 2, wrapped.text()
    text = wrapped.text()
    lines = _summary_of(text).splitlines()
    assert lines[0].startswith('=== Gate summary: everything FAILED in "Contract tests" '), lines[0]
    assert lines[0].endswith("(exit 2) ===")
    assert re.fullmatch(r"Failing target: everything \(Makefile:\d+, Error 1\)", lines[1]), lines
    plain = summary(text[: text.index("\n=== Gate summary")].splitlines()).splitlines()
    assert plain[1].startswith('=== Gate summary: everything FAILED in "Contract tests" '), plain
    assert _EVERYTHING_DONE not in text


# The three lab recipes boot their lab only when it is not already up, and then must
# leave it as they found it: up, with no bring-up and no teardown. On this host the
# baseline NOS lab is up and detached, so a teardown there would take it down after
# every gate. The tests above never report a lab as up (`running` empty), so they
# reach only the bring-up branch; these report it up.
_LAB_UP = {
    "_gate-ldap-tests": ("ldap-test", "LDAP test server already running; leaving it up afterward."),
    "_gate-oidc-tests": (
        "oidc-test",
        "OIDC test provider already running; leaving it up afterward.",
    ),
    "nos-test-dialect": (
        "nos-test-srl nos-test-frr",
        "NOS test lab already running; leaving it up afterward.",
    ),
}


def _lab_steps(target: _Target) -> tuple[str, str]:
    """The recipe's bring-up and teardown sub-makes."""
    return target.due_from, target.teardown


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_LAB_UP))
def test_a_lab_already_up_is_never_brought_up_or_torn_down_green_failing_or_signalled(
    processes, name, shell
):
    # A green run with the lab up; then one run per step but the probe with that step
    # failing, and one per step with the recipe's shell sent SIGTERM while the step is
    # held. In every run no bring-up and no teardown starts; the green run passes and
    # prints that it leaves the lab up, every other run fails with the recipe's own
    # error line (`Error 1` after a signal, the failing sub-make's status otherwise).
    target = _TARGETS[name]
    running, message = _LAB_UP[name]
    up, down = _lab_steps(target)
    green = _StubbedRecipe(processes, target, shell, running=running)
    status, text, steps = green.finish()
    assert status == 0, text
    assert message in text, text
    main = _started(steps)
    assert main and not any(s.startswith((up, down)) for s in main), main
    runs = {}
    for i, step in enumerate(main):
        # The probe's failure is not a step's: docker fails with no output, which reads as
        # the lab not running, the case the tests above cover.
        if not step.startswith("docker ps "):
            runs[f"step {i + 1} ({step}) failing"] = _StubbedRecipe(
                processes, target, shell, running=running, fail=step
            )
        held = _StubbedRecipe(processes, target, shell, hold_at=i + 1, running=running)
        held.wait_for_hold(1, step)
        os.kill(held.shell_pid(), signal.SIGTERM)
        held.release()
        runs[f"step {i + 1} ({step}) signalled"] = held
    problems = []
    for where, run in runs.items():
        status, text, steps = run.finish()
        started = _started(steps)
        wrong = []
        if status != 2:
            wrong.append(f"make exited {status}")
        if not _error_line(target, "Error [12]").search(text):
            wrong.append("no error line for the recipe")
        if any(s.startswith((up, down)) for s in started):
            wrong.append(f"a bring-up or teardown started: {started}")
        if wrong:
            problems.append(f"{where}: {'; '.join(wrong)}\n{text}")
    assert not problems, "\n".join(problems)


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_LAB_UP))
def test_a_signal_before_the_probe_never_says_the_lab_is_up(processes, name, shell):
    # The shell takes a SIGTERM right after it sets its traps, before it asks docker
    # whether the lab runs: the recipe has not looked, so it must not say the lab is
    # already running (nos-test-dialect did, as its probe loop starts from `running=1`).
    target = _TARGETS[name]
    running, message = _LAB_UP[name]
    run = _StubbedRecipe(processes, target, shell, signal_after_traps="TERM", running=running)
    status, text, steps = run.finish()
    assert status == 2, text
    assert message not in text, text
    assert not any(s.startswith(_lab_steps(target)) for s in _started(steps)), steps


# Issue #2000. Where a run of one of the lab recipes' traps can take a signal: at each
# place `_TRAP_COMMAND_STARTS` finds in the trap's body (its start and its end too), and
# while the word of a `case` on `started` is expanded (a command substitution there
# sends it). The command added sends the signals `kinds` names the first time any trap
# run reaches it and exits with the status it found, so the trap run the signal starts
# reads in `$?` what a signal landing there finds. In an `if [ "$started" = 1 ]; then`
# body, the place after the test's `; ` is the last command of the condition: the `if`
# then decides on the status dash hands a command that a trap run follows.
# Each body comes with whether its place lies in the branch that tears down, which a
# run that found its lab up never reaches.
def _lab_trap_bodies_with_a_signal(body: str, kinds: str) -> dict[str, tuple[str, bool]]:
    send = _second_signal(kinds)
    branch = re.search(r"(?:\bin 1\) |\bthen )(.*?)(?:;;|\bfi\b)", body)
    assert branch is not None, body
    places = [0] + [m.end() for m in _TRAP_COMMAND_STARTS.finditer(body)] + [len(body)]
    bodies = {}
    for at in places:
        added = f"; {send}" if at == len(body) else f"{send}; "
        inside = branch.start(1) <= at <= branch.end(1)
        bodies[f"at {body[:at]!r}"] = (body[:at] + added + body[at:], inside)
    # The word, `$$started` or `"$$started"`: every lab trap chooses by it (issue #2000).
    word = re.search(r'\bcase ("?)\$\$started\1 in\b', body)
    assert word is not None, f"a lab trap that does not choose with a `case` on `started`: {body}"
    kills = "; ".join(f"kill -s {kind} $$$$" for kind in kinds.split())
    expand = f'$$([ -e "$$SIGNALLED" ] || {{ : > "$$SIGNALLED"; {kills}; }}; echo "$$started")'
    quote = word.group(1)
    new_word = f"case {quote}{expand}{quote} in"
    bodies["while its case word expands"] = (
        body[: word.start()] + new_word + body[word.end() :],
        False,
    )
    return bodies


@_needs_make
@pytest.mark.parametrize("kinds", ["TERM", "HUP"])
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_LAB_UP))
def test_a_signal_anywhere_in_a_lab_trap_tears_down_only_a_lab_the_run_started(
    processes, name, shell, kinds
):
    # Issue #2000. A lab recipe tears its lab down only when its own run started it,
    # wherever a signal lands. A signal reaches the shell at each place of its EXIT trap
    # in turn, after a passing run, and at each place of its signal trap in turn, after a
    # SIGTERM to the shell during the suite: with the lab found up, no bring-up and no
    # teardown start; with it found down, a teardown starts and the last one runs to its
    # end. (Traps that chose with `if [ "$started" = 1 ]` tore down, under dash, a lab
    # the run had found up when the signal landed right after the test: the `if` read
    # the status found on entry to the outermost trap, 0 after a passing run, not the
    # test's 1.) A passing run still exits 0, and a run whose shell took the SIGTERM
    # during the suite fails with its line's `Error 1`.
    target = _TARGETS[name]
    running = _LAB_UP[name][0]
    up, down = _lab_steps(target)
    suite = _RECIPES[name].hold
    makefile = _recipe_makefile(name)
    runs = {}
    traps = re.findall(rf"\btrap '([^']*)' (EXIT|{_SIGNAL_TRAP});", makefile)
    assert [named == "EXIT" for _, named in traps] == [True, False], makefile
    for body, signals in traps:
        for where, (new_body, inside) in _lab_trap_bodies_with_a_signal(body, kinds).items():
            assert makefile.count(f"'{body}' {signals};") == 1, makefile
            edited = makefile.replace(f"'{body}' {signals};", f"'{new_body}' {signals};")
            # A place in the teardown branch is reached only when the run started its lab.
            for lab_up in (False,) if inside else (True, False):
                runs[(signals, where, lab_up)] = _StubbedRecipe(
                    processes,
                    target,
                    shell,
                    makefile=edited,
                    running=running if lab_up else "",
                    hold="" if signals == "EXIT" else suite,
                )
    for (signals, _, _), run in runs.items():
        if signals != "EXIT":
            run.wait_for_hold(1, suite)
            os.kill(run.shell_pid(), signal.SIGTERM)
            run.release()
    problems = []
    for (signals, where, lab_up), run in runs.items():
        status, text, steps = run.finish()
        started = _started(steps)
        wrong = []
        if not run.signalled.exists():
            wrong.append("the signal was never sent")
        if lab_up and any(s.startswith((up, down)) for s in started):
            wrong.append(f"a bring-up or teardown of a lab found up: {started}")
        if not lab_up and not (
            any(s.startswith(down) for s in started) and steps[-1] == f"end {down}"
        ):
            wrong.append(f"no teardown that ran to its end: {steps}")
        if signals == "EXIT" and status != 0:
            wrong.append(f"a passing run exited {status}")
        if signals != "EXIT" and (status != 2 or not _error_line(target, "Error 1").search(text)):
            wrong.append(f"a signalled run exited {status} with no `Error 1` line")
        if wrong:
            state = "lab up" if lab_up else "lab down"
            problems.append(f"{signals} trap {where}, {state}: {'; '.join(wrong)}\n{text}")
    assert not problems, "\n".join(problems)


# --- A terminal that hangs up ------------------------------------------------------------
#
# A closed terminal or a dropped SSH session hangs the terminal up: every later write to
# it fails (EIO), and its foreground job gets SIGHUP. The tests below run each of the
# eight trap lines as a terminal's foreground job (`_FOREGROUND`), with the real recipes
# of every cleanup it runs (`_master-stack-down`, `test-e2e-stop`, the three labs'
# teardowns, nos-detach, and the `restore` functions, which are part of their lines)
# over strict stubs, which fail when a write to stdout or stderr fails, as a
# `docker compose` strict about its output would. While a step the cleanup is due at
# is held, the test closes the terminal's master end, which hangs the terminal up, and
# then either sends the job's process group SIGHUP, or sends nothing and lets the held
# step fail (a job left running after its terminal closed, which gets no SIGHUP: its
# line fails by itself and its EXIT trap cleans up). A run of the same recipe with
# stdout and stderr on a file, the same signal or none, is the control. Make's own
# report of the line goes to the hung-up terminal, so `_LINE_SHELL` reports how the
# line ended instead.


class _Terminal:
    """A pseudo-terminal whose master end a thread drains until `hang_up()`."""

    def __init__(self) -> None:
        self.master, self.slave = os.openpty()
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        while not self._stop.is_set():
            if select.select([self.master], [], [], 0.02)[0]:
                try:
                    os.read(self.master, 65536)
                except OSError:  # EIO once no process holds the slave end
                    return

    def given(self) -> None:
        """The job holds the slave end now: the test's own copy is closed."""
        os.close(self.slave)
        self.slave = None

    def hang_up(self) -> None:
        """Closes the master end, which hangs the terminal up. The reader stops first: a
        read in progress would hold the master end open past the close."""
        self._stop.set()
        self._reader.join(DEADLINE)
        assert not self._reader.is_alive()
        os.close(self.master)
        self.master = None

    def close(self) -> None:
        self._stop.set()
        self._reader.join(DEADLINE)
        for fd in (self.master, self.slave):
            if fd is not None:
                os.close(fd)


# One recipe per trap line, held where its cleanup is due (the run started its lab, or
# recreated the stack's auth), and the step that ends one run of that cleanup.
_HANGUP_RECIPES = {
    recipe.target.name: recipe
    for recipe in (
        _RECIPES["everything-middle-phase"],
        _RECIPES["master-middle-phase"],
        *(_RECIPES[name] for name in _RECIPES if name in _TARGETS),
    )
}
_GATE_DOWN = "docker compose -p herd-gate-stub --profile e2e down -v --remove-orphans"
_CLEANUP_ENDS = {
    "everything": _GATE_DOWN,
    "master": _GATE_DOWN,
    "_gate-ldap-tests": "docker compose -p herd-ldap-stub down -v --remove-orphans",
    "_gate-oidc-tests": "docker compose -p herd-oidc-stub down -v --remove-orphans",
    "nos-test-dialect": "docker compose -p herd-nos-stub down -v",
    "nos-test-feature": "docker network disconnect herd-dev-stub_herd-net nos-test-frr",
    "_gate-ldap-stack-tests": "docker compose -p herd-ldap-stub down -v",
    "_gate-oidc-stack-tests": "docker compose -p herd-oidc-stub down -v --remove-orphans",
}
_HANGUPS = {"SIGHUP": 2, "no-SIGHUP": 1}


def _cleanup_problems(run: _StubbedRecipe, end: str, runs: int) -> tuple[list[str], list[str]]:
    """The steps started after the hold, and what is wrong with the run: a write that
    failed, a step started after the hold that never ended, a count of cleanup runs
    other than `runs`, or a trap line that did not fail."""
    steps = run.steps()
    held = next((i for i, s in enumerate(steps) if s.startswith("hold 1 ")), len(steps))
    started = _started(steps[held:])
    ended = Counter(s[len("end ") :] for s in steps[held:] if s.startswith("end "))
    wrong = [s for s in steps if s.startswith("unwritable ")]
    wrong += [f"never ended: {s}" for s, n in Counter(started).items() if ended[s] < n]
    if started.count(end) != runs:
        wrong.append(f"{started.count(end)} cleanup runs, not {runs}: {started}")
    trap_lines = [status for status, script in run.lines() if re.search(r"\btrap\b", script)]
    if len(trap_lines) != 1 or trap_lines[0] == 0:
        wrong.append(f"the trap line ended {trap_lines}, not with one failure")
    return started, wrong


@_needs_make
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the test reads /proc")
@pytest.mark.parametrize("how", list(_HANGUPS))
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("name", list(_HANGUP_RECIPES))
def test_after_a_hangup_every_cleanup_a_trap_line_owes_runs_to_its_end(processes, name, shell, how):
    # Issue #1999. After its terminal hangs up, a trap line runs every cleanup it owes
    # to its end, once per trap that runs it, as it does with its output on a file, and
    # fails. Before, `_master-stack-down` began with two `echo` lines with no `-`
    # prefix: the first failed on the hung-up terminal and ended the recipe, so the
    # stack line's two teardowns never reached `docker compose down`; and every
    # cleanup's commands wrote to the terminal, which a strict command does not survive.
    # Now the traps point the shell's output at the null device first
    # (HUNG_UP_TERMINAL_TO_NULL), and `_master-stack-down`'s `echo` lines are
    # `-`-prefixed. Under "no-SIGHUP" only the EXIT trap runs, so the EXIT traps are
    # pinned too.
    processes.env.pop("COMPOSE_PROJECT_NAME", None)
    recipe = _HANGUP_RECIPES[name]
    makefile = _recipe_makefile(name, _CLEANUP_TARGETS)
    fail = "" if how == "SIGHUP" else recipe.hold
    options = dict(hold=recipe.hold, fail=fail, makefile=makefile, strict=True, report_lines=True)
    terminal = _Terminal()
    try:
        control = _StubbedRecipe(processes, recipe.target, shell, **options)
        hung = _StubbedRecipe(processes, recipe.target, shell, terminal=terminal.slave, **options)
        terminal.given()
        for run in (control, hung):
            run.wait_for_hold(1, recipe.hold)
        terminal.hang_up()
        if how == "SIGHUP":
            for run in (control, hung):
                os.killpg(run.run.proc.pid, signal.SIGHUP)
        for run in (control, hung):
            run.release()
            run.run.wait()
        wait_until(lambda: not _marked_processes(processes.token), "the recipes to end")
    finally:
        terminal.close()
    end, runs = _CLEANUP_ENDS[name], _HANGUPS[how]
    started, wrong = _cleanup_problems(control, end, runs)
    assert not wrong, ("control", wrong, control.steps(), control.run.text())
    hung_started, wrong = _cleanup_problems(hung, end, runs)
    assert not wrong, ("hung up", wrong, hung.steps())
    assert hung_started == started, (hung_started, started)


@_needs_make
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the test reads /proc")
@pytest.mark.parametrize("shell", _SHELLS)
def test_after_a_hangup_under_the_summary_runner_the_teardown_runs_to_its_end(processes, shell):
    # `make everything-withsummary` on a terminal that hangs up: the runner and the
    # outer make get SIGHUP, and the runner sends it on to the gate as SIGTERM. The gate
    # writes to the runner's pipe, not to the terminal, so its traps leave its output
    # alone; the runner keeps reading the pipe after its own writes to the terminal
    # fail, so the stack line's two teardowns, the real `_master-stack-down` over strict
    # stubs, run to their end, and the line fails. The held step is never released: it
    # ends of the SIGTERM the runner sends on. (Released as soon as the runner had its
    # SIGHUP, it let a runner slow to send the SIGTERM find the whole line run to its end,
    # with no teardown.)
    processes.env.pop("COMPOSE_PROJECT_NAME", None)
    recipe = _RECIPES["everything-middle-phase"]
    makefile = _recipe_makefile("everything", _CLEANUP_TARGETS) + "\n" + _wrapper_rule()
    terminal = _Terminal()
    try:
        run = _StubbedRecipe(
            processes,
            _Target("everything-withsummary", _STACK_DOWN),
            shell,
            hold=recipe.hold,
            makefile=makefile,
            strict=True,
            report_lines=True,
            runner_script=True,
            terminal=terminal.slave,
        )
        terminal.given()
        run.wait_for_hold(1, recipe.hold)
        assert run.runs_step(recipe.hold), run.steps()
        terminal.hang_up()
        os.killpg(run.run.proc.pid, signal.SIGHUP)
        wait_until(lambda: not run.runs_step(recipe.hold), "the held step to end of the SIGTERM")
        run.run.wait()
        wait_until(lambda: not _marked_processes(processes.token), "the gate to end")
    finally:
        terminal.close()
    _, wrong = _cleanup_problems(run, _GATE_DOWN, 2)
    assert not wrong, (wrong, run.steps(), run.lines())


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_teardown_whose_banner_cannot_be_written_still_runs_every_command(processes, shell):
    # `_master-stack-down` is `make gate-down` too, which no trap points at the null
    # device. Its two `echo` lines are `-`-prefixed, so on a terminal that has hung up
    # a banner that cannot be written ends nothing: both commands after it run to their
    # end. The stubs here are lenient, as a command that ignores its own output is;
    # without the prefix the first `echo` failed and ended the recipe before them.
    master, slave = os.openpty()
    os.close(master)  # the terminal hangs up before the run starts
    try:
        run = _StubbedRecipe(
            processes,
            _Target("_master-stack-down", ""),
            shell,
            makefile=_recipe_makefile("_master-stack-down", ("test-e2e-stop",)),
            stdout=slave,
            stderr=slave,
        )
    finally:
        os.close(slave)
    _, _, steps = run.finish()
    started = _started(steps)
    assert started == ["docker compose --profile e2e rm -fsv selenium", _GATE_DOWN], steps
    assert all(f"end {step}" in steps for step in started), steps


# A trap that runs HUNG_UP_TERMINAL_TO_NULL, then writes a line to each stream and
# records that it ran (RUNS) and, once a write to stdout passed, that it wrote (WROTE),
# and once a write to stderr passed, that it wrote there (WROTE_ERR).
# `exit-trap`: the EXIT trap of a shell that exits 3, with a TERM trap of its own.
# `signal-trap`: the TERM trap itself, entered with `$?` 7; a signal handled inside it
# runs it again, so it runs twice then.
_HANG_UP_TRAP = (
    'echo run >> "$$RUNS"; $(HUNG_UP_TERMINAL_TO_NULL); '
    'echo visible && echo wrote >> "$$WROTE"; '
    'echo visible-err >&2 && echo wrote >> "$$WROTE_ERR"'
)
_HANG_UP_MAKEFILE = (
    "{variables}\n"
    "exit-trap:\n"
    "\t@trap 'echo inner-trap' TERM; trap '{trap}' EXIT; exit 3\n\n"
    "signal-trap:\n"
    "\t@trap '{trap}' TERM; sh -c 'kill -s TERM $$PPID; exit 7'; exit 3\n"
)


# Where `_hang_up_run` sends the run's stdout and stderr, by test id: a file, a pipe, a
# pseudo-terminal whose master is closed before the run (`hung-up`), one whose master
# stays open and is read (`live`), and a live one in exclusive mode (`exclusive`,
# TIOCEXCL: any open of it but root's fails with EBUSY, so a check that reopened the
# trap shell's stdout instead of duplicating it would find no terminal there). One kind
# on both streams shares one pseudo-terminal, the way a terminal session holds both.
_HANG_UP_OUTPUTS = {
    "file": ("file", "file"),
    "pipe": ("pipe", "pipe"),
    "hung-up": ("hung-up", "hung-up"),
    "file-out-hung-up-err": ("file", "hung-up"),
    "hung-up-out-file-err": ("hung-up", "file"),
    "live": ("live", "live"),
    "live-exclusive": ("exclusive", "exclusive"),
}
_END_OF_RUN = b"end-of-run\n"


def _terminal_text(master: int, slave: int) -> str:
    """Everything the run wrote to a live pseudo-terminal: the test writes a line of its
    own to the slave end once the run has ended and reads the master end up to it (the
    kernel passes slave writes on to the master in order, but not at once)."""
    os.write(slave, _END_OF_RUN)
    got = bytearray()

    def arrived() -> bool:
        while select.select([master], [], [], 0)[0]:
            got.extend(os.read(master, 65536))
        return _END_OF_RUN.rstrip() in got

    wait_until(arrived, "the run's output on the live terminal")
    text = got.decode(errors="replace").replace("\r\n", "\n")
    return text[: text.index(_END_OF_RUN.decode().rstrip())]


def _hang_up_run(tmp_path: Path, shell: str, kind: str, place: int, output: str) -> dict:
    """Runs the `kind` trap of `_HANG_UP_MAKEFILE` under real make and `shell`, with the
    signal of `_hang_up_with_a_signal(place)`, its stdout and stderr sent as
    `_HANG_UP_OUTPUTS[output]` says: what reached each stream, and what it recorded."""
    directory = tmp_path / f"{kind}-{place}-{output}"
    directory.mkdir()
    (directory / "Makefile").write_text(
        _HANG_UP_MAKEFILE.format(variables=_hang_up_with_a_signal(place), trap=_HANG_UP_TRAP)
    )
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
    env.update(
        SIGNALLED=str(directory / "signalled"),
        RUNS=str(directory / "runs"),
        WROTE=str(directory / "wrote"),
        WROTE_ERR=str(directory / "wrote-err"),
    )
    command = ["make", "--no-print-directory", "-C", str(directory), kind, f"SHELL={shell}"]
    start = dict(env=env, stdin=subprocess.DEVNULL, preexec_fn=_default_signals, timeout=DEADLINE)
    kinds = _HANG_UP_OUTPUTS[output]
    if kinds == ("pipe", "pipe"):
        run = subprocess.run(command, capture_output=True, **start)
        out, err = run.stdout.decode(), run.stderr.decode()
    else:
        fds: list[int] = []
        terminals: dict[str, tuple[int, int]] = {}  # kind: (master or -1, slave)
        streams = []
        try:
            for name, what in zip(("out", "err"), kinds):
                if what == "file":
                    streams.append(os.open(directory / name, os.O_WRONLY | os.O_CREAT, 0o644))
                    fds.append(streams[-1])
                    continue
                if what not in terminals:
                    master, slave = os.openpty()
                    fds += [master, slave]
                    if what == "hung-up":
                        os.close(master)  # the terminal hangs up before the run starts
                        fds.remove(master)
                        master = -1
                    elif what == "exclusive":
                        fcntl.ioctl(slave, termios.TIOCEXCL)
                    terminals[what] = (master, slave)
                streams.append(terminals[what][1])
            run = subprocess.run(command, stdout=streams[0], stderr=streams[1], **start)
            texts = {
                what: _terminal_text(*ends) for what, ends in terminals.items() if ends[0] >= 0
            }
        finally:
            for fd in fds:
                os.close(fd)

        def text(name: str, what: str) -> str:
            if what == "file":
                return (directory / name).read_text()
            return texts.get(what, "")

        out, err = text("out", kinds[0]), text("err", kinds[1])

    def lines(name: str) -> int:
        path = directory / name
        return len(path.read_text().splitlines()) if path.exists() else 0

    return {
        "status": run.returncode,
        "out": out,
        "err": err,
        "runs": lines("runs"),
        "wrote": lines("wrote"),
        "wrote_err": lines("wrote-err"),
        "signalled": (directory / "signalled").exists(),
    }


@_needs_make
@pytest.mark.parametrize("output", list(_HANG_UP_OUTPUTS))
@pytest.mark.parametrize("kind", ["exit-trap", "signal-trap"])
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("place", _HANG_UP_PLACES)
def test_a_signal_inside_the_hang_up_check_points_only_a_hung_up_terminal_away(
    tmp_path, shell, kind, place, output
):
    # Issue #2046. HUNG_UP_TERMINAL_TO_NULL runs inside the traps, where a signal can be
    # handled right after any one of its commands (a trap's own shell handles a pending
    # one there, and under dash the trap then runs again inside the running one). Here a
    # SIGTERM is handled right after each command in turn, in an EXIT trap and in the
    # TERM trap itself: a log file, a pipe, and a live terminal keep every line of every
    # run of the trap, on both streams, and a terminal that has hung up still gets
    # pointed at the null device, so every write after the check passes. Each stream is
    # judged by itself: with one stream on a file and the other on a hung-up terminal,
    # only the hung-up one is pointed away, and a live terminal in exclusive mode, which
    # no unprivileged reopen can reach, is still found live. (`[ -t 1 ] || [ ! -c /dev/fd/1 ] ||
    # command exec >/dev/null` in the trap's own shell sent a file or a pipe to the null
    # device under dash when the signal was handled right after `[ ! -c /dev/fd/1 ]`: the
    # nested trap run handed it the status found on entry to the outer trap, 3 or 7, and
    # the `||` went on to the redirection. Its first replacement reopened the trap
    # shell's stdout through /proc for `test -t`, which pointed a live terminal it could
    # not reopen at the null device.)
    found = _hang_up_run(tmp_path, shell, kind, place, output)
    assert found["status"] != 0, found
    # The signal trap ran once more for the signal sent from inside it.
    runs = 1 + (kind == "signal-trap" and found["signalled"])
    assert found["runs"] == runs, found
    assert found["wrote"] == runs, found
    assert found["wrote_err"] == runs, found
    out_kind, err_kind = _HANG_UP_OUTPUTS[output]
    if out_kind != "hung-up":
        assert found["out"].count("visible\n") == runs, found
    if err_kind != "hung-up":
        assert found["err"].count("visible-err\n") == runs, found
    # The first command runs on every run, so this place is never one the run skips.
    if place == 0:
        assert found["signalled"], found


@_needs_make
@pytest.mark.parametrize(
    "signum",
    [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGPIPE],
    ids=["SIGINT", "SIGTERM", "SIGHUP", "SIGPIPE"],
)
@pytest.mark.parametrize("shell", _SHELLS)
def test_check_image_lock_removes_its_temporary_directory_when_a_signal_ends_it(
    processes, shell, signum
):
    # check-image-lock's EXIT trap removes its temporary directory, and dash, make's
    # /bin/sh on Ubuntu, runs no EXIT trap when a signal it does not trap kills it: so
    # it also traps HUP, INT, PIPE, and TERM with `exit 1`, the shape of
    # scripts/make_certs.sh, and a signal to its process group while it exports the lock
    # leaves no directory behind and runs no later step. Its `docker` and `uv` are the
    # stubs: no image is read and no registry called. (The stub ignores SIGPIPE, as
    # Python does, so the test releases it; make dies by SIGPIPE at once.)
    tmp = processes.tmp_path / "tmp"
    tmp.mkdir()
    processes.env["TMPDIR"] = str(tmp)
    run = _StubbedRecipe(processes, _Target("check-image-lock", ""), shell, hold="uv export")
    run.wait_for_hold(1, "uv export")
    assert len(list(tmp.iterdir())) == 1, "the recipe made no temporary directory"
    os.killpg(run.run.proc.pid, signum)
    status, text, steps = run.finish()
    assert status != 0, text
    assert list(tmp.iterdir()) == [], (steps, text)
    assert not any(s.startswith("docker run") for s in _started(steps)), steps


_CERTS_SCRIPT = _REPO_ROOT / "scripts" / "make_certs.sh"
# A pair of cleanup traps: an EXIT trap that removes a temporary directory and a trap for
# HUP, INT, PIPE, and TERM that exits 1, after `<name>=$(mktemp -d ...)`.
_CLEANUP_TRAPS = re.compile(
    r"(?P<name>\w+)=\$\(mktemp -d[^)]*\).*?"
    r"(?P<traps>trap '[^']*' EXIT;?\s*trap '[^']*' HUP INT PIPE TERM)",
    re.S,
)


def _cleanup_traps(source: str) -> tuple[str, str]:
    """(the directory's variable, the two `trap` commands as the shell runs them) of
    check-image-lock's recipe or of scripts/make_certs.sh, verbatim (the recipe's `$$`
    read as make passes it on, `$`)."""
    if source == "check-image-lock":
        text = "".join(recipe_lines(_MAKEFILE.read_text(), source)).replace("$$", "$")
    else:
        text = _CERTS_SCRIPT.read_text()
    found = _CLEANUP_TRAPS.search(text)
    assert found is not None, f"{source} sets no EXIT trap and HUP INT PIPE TERM trap pair"
    return found.group("name"), re.sub(r";?\s*\n\s*", "; ", found.group("traps"))


def _cleanup_trap_places() -> list[tuple[str, str, int]]:
    """(source, trap, offset) for each place of each cleanup trap's body where a command
    can start: its start, and after each `; ` (the signal trap's end follows its `exit`
    and is never reached)."""
    places = []
    for source in ("check-image-lock", "make_certs.sh"):
        _, traps = _cleanup_traps(source)
        for body, trap in re.findall(r"trap '([^']*)' (EXIT|HUP INT PIPE TERM)", traps):
            offsets = [0] + [m.end() for m in re.finditer(r"; ", body)]
            if trap == "EXIT":
                offsets.append(len(body))
            places.extend((source, trap.split()[0], at) for at in offsets)
    return places


def _cleanup_trap_places_at_collection() -> list[tuple[str, str, int]]:
    """`_cleanup_trap_places()`, or one place when a source has no such trap pair, so the
    test fails with `_cleanup_traps`'s message instead of the module failing to collect."""
    try:
        return _cleanup_trap_places()
    except AssertionError:
        return [("check-image-lock", "EXIT", 0)]


@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize(("source", "trap", "at"), _cleanup_trap_places_at_collection())
def test_a_signal_handled_anywhere_in_a_cleanup_trap_still_removes_its_directory(
    tmp_path, shell, source, trap, at
):
    # Issue #2046. check-image-lock's recipe and scripts/make_certs.sh each remove their
    # temporary directory from an EXIT trap and exit 1 from a trap for HUP, INT, PIPE,
    # and TERM. A SIGTERM handled at each place of either trap in turn (the shell's run
    # ends normally for the EXIT trap's places, and by a SIGTERM for the signal trap's)
    # still leaves no directory behind, and the run fails. (A signal trap that only ran
    # `exit 1` left it when the signal landed inside the EXIT trap before its `rm`:
    # that `exit` ended the EXIT trap at once. A CI run kept `tmp.XXXXXXXXXX` under
    # bash; that GNU make's own copy of a group SIGTERM, late, landed there is inferred
    # from that run's log, not reproduced.)
    # A place the collection fell back to, when a source's traps could not be read, fails.
    assert (source, trap, at) in _cleanup_trap_places()
    name, traps = _cleanup_traps(source)
    once = '[ -e "$SIGNALLED" ] || { : > "$SIGNALLED"; kill -s TERM $$; }; '
    kind = {"EXIT": "EXIT", "HUP": "HUP INT PIPE TERM"}[trap]
    (body,) = re.findall(rf"trap '([^']*)' {kind}", traps)
    sent = body[:at] + (f"; {once.rstrip('; ')}" if at == len(body) else once) + body[at:]
    traps = traps.replace(f"trap '{body}' {kind}", f"trap '{sent}' {kind}", 1)
    ending = "exit 0" if trap == "EXIT" else "kill -s TERM $$; sleep 5"
    script = f'{name}=$(mktemp -d "$WORK/dir.XXXXXX"); {traps}; {ending}'
    work = tmp_path / "work"
    work.mkdir()
    env = dict(os.environ, WORK=str(work), SIGNALLED=str(tmp_path / "signalled"))
    run = subprocess.run(
        [shell, "-c", script],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        preexec_fn=_default_signals,
        timeout=DEADLINE,
    )
    assert (tmp_path / "signalled").exists(), (script, run)
    assert list(work.iterdir()) == [], (script, run)
    assert run.returncode != 0, (script, run)


# --- The release gate's parallel backend phase --------------------------------------
#
# `everything` runs its backend suites through `_gate-backend-coverage`: every suite
# `coverage` runs, at once (`make -jN -Otarget coverage-parallel`), each started through
# scripts/run_bounded.py with a wall-clock bound. The tests below run that phase from the
# real Makefile, in the repository: the `everything` recipe's own line for the phase,
# verbatim, as the recipe of a one-line outer Makefile run with `-C` the repository, so
# the makes nest as in the gate (the gate's make, the phase target's, the parallel one).
# No suite runs: `uv` is a stub first on PATH, so every recipe's `uv run pytest ...`
# reaches the stub, which logs the suite (its directory under the repository), its
# arguments, and its parent's command line (scripts/run_bounded.py when the bound
# started it), prints a pytest-shaped session in three lines named after the suite, and
# holds, fails, or exits as the test asks, and which ends half a second after a SIGTERM
# or SIGINT (so a make that did not wait for its recipes would be seen to have left
# them); `docker` is the `phase` stub, which logs any call. The real run_bounded.py
# starts each stub. Nothing is written in the repository.

_SUITE_STUB = r"""
import os, signal, sys, time

directory = os.environ["STEP_DIR"]
suite = os.path.relpath(os.getcwd(), os.environ["STEP_REPO"])


def stop(signum, frame):
    # Like pytest finishing its teardown, a suite takes a moment to end of a signal; a
    # make that does not wait for its recipes has exited by then.
    time.sleep(0.5)
    log(f"stopped {suite}")
    os._exit(128 + signum)


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)


def log(line):
    fd = os.open(os.path.join(directory, "steps"), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, (line + "\n").encode())
    finally:
        os.close(fd)


log("start " + suite + " " + " ".join(sys.argv[1:]))
with open(f"/proc/{os.getppid()}/cmdline", "rb") as f:
    log("parent " + suite + " " + f.read().replace(b"\0", b" ").decode(errors="replace"))
log("pythonpath " + suite + " " + os.environ.get("PYTHONPATH", ""))
print("=" * 20 + " test session starts " + "=" * 20, flush=True)
for n in range(3):
    print(f"{suite} line {n}", flush=True)
    time.sleep(0.01)
held = os.environ.get("SUITE_HOLD", "").split()
if "all" in held or suite in held:
    log("hold " + suite)
    end = time.monotonic() + 300
    while not os.path.exists(os.path.join(directory, "release-all")) and time.monotonic() < end:
        time.sleep(0.02)
failing = suite in os.environ.get("SUITE_FAIL", "").split()
result = "1 failed, 2 passed" if failing else "3 passed"
print("=" * 10 + f" {result} in 0.03s " + "=" * 10, flush=True)
log("end " + suite)
sys.exit(int(os.environ.get("SUITE_FAIL_STATUS", "1")) if failing else 0)
"""

# Stands in for `python3`, first on PATH: runs the real one with the arguments it got, but
# with a bound of 1800 s (the gate's own) in place of the one given for every suite but
# ONLY_BOUND's, so how fast the host runs the other suites decides nothing.
_ONE_BOUND = r"""
import os, sys

args = sys.argv[1:]
if "--seconds" in args and args[args.index("--name") + 1] != os.environ["ONLY_BOUND"]:
    args[args.index("--seconds") + 1] = "1800"
os.execv(sys.executable, [sys.executable, *args])
"""

_BACKEND = "Backend tests with coverage (13 services)"
_SERVICES = re.search(r"^SERVICES := (.+)$", _MAKEFILE.read_text(), re.M)[1].split()
# Every suite `coverage` runs, by the directory it runs in: test-root, the restarter,
# the AI mock, and one per SERVICES entry.
_SUITES = {".", "infra/restarter", "infra/ai-mock", *(f"services/{s}" for s in _SERVICES)}


def _phase_line() -> str:
    """The `everything` recipe's command right after the backend phase's header."""
    lines = recipe_lines(_MAKEFILE.read_text(), "everything")
    at = next(i for i, line in enumerate(lines) if "=== Backend tests with coverage (" in line)
    return lines[at + 1]


_PHASE_VARIABLES = {"COV_XML", "COV_HTML", "SUITE_SECONDS", "GATE_SUITE_SECONDS", "GATE_JOBS"}


class _GatePhase:
    """Real make running the gate's backend phase over the stub suites, under `shell`,
    with every suite allowed to start at once (GATE_JOBS=16), or running `target` of
    the real Makefile the same way; `repo` is the directory make runs in (`-C`), the
    repository unless a test gives a copy of the Makefile and the script elsewhere. With
    `only_bound` (a suite target), only that target's suite keeps the bound the phase
    gives every suite (`_ONE_BOUND`)."""

    def __init__(
        self,
        processes: Processes,
        shell: str,
        *args: str,
        hold: str = "",
        fail: str = "",
        target: str | None = None,
        env: dict[str, str] | None = None,
        repo: Path = _REPO_ROOT,
        only_bound: str = "",
    ):
        self.processes = processes
        self.dir = processes.tmp_path / f"phase-{len(processes.popens)}"
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(parents=True)
        for stub, text in (("uv", _SUITE_STUB), ("docker", _STEP)):
            path = bin_dir / stub
            path.write_text(f"#!{sys.executable} -I\n{text}")
            path.chmod(0o755)
        if only_bound:
            path = bin_dir / "python3"
            path.write_text(f"#!{sys.executable} -I\n{_ONE_BOUND}")
            path.chmod(0o755)
        outer = self.dir / "outer.mk"
        outer.write_text(f"everything:\n\t{_phase_line()}\n")
        # The Makefile variables the phase's recipes read, which the pytest running this
        # test inherits from the make above it (CI's `coverage-parallel COV_XML=1`, the
        # gate's COV_HTML=0 and SUITE_SECONDS), are removed; a test sets what it needs.
        environ = {k: v for k, v in processes.env.items() if k not in _PHASE_VARIABLES}
        environ.update(
            PATH=f"{bin_dir}{os.pathsep}{environ.get('PATH', '')}",
            STEP_DIR=str(self.dir),
            STEP_REPO=str(repo),
            SUITE_HOLD=hold,
            SUITE_FAIL=fail,
            ONLY_BOUND=only_bound,
        )
        environ.update(env or {})
        make = ["make", "-C", str(repo)]
        make += [target] if target else ["-f", str(outer), "everything"]
        self.run = processes.start(
            [*make, f"SHELL={shell}", "GATE_JOBS=16", *args],
            stderr=subprocess.STDOUT,
            env=environ,
        )

    def steps(self) -> list[str]:
        try:
            return (self.dir / "steps").read_text().splitlines()
        except FileNotFoundError:
            return []

    def suites(self, kind: str) -> list[str]:
        return [s.split(" ", 2)[1] for s in self.steps() if s.startswith(kind + " ")]

    def bounded(self) -> list[str]:
        """The suites whose `uv` scripts/run_bounded.py started, sorted."""
        return sorted(
            s.split(" ", 2)[1]
            for s in self.steps()
            if s.startswith("parent ") and "scripts/run_bounded.py" in s
        )

    def commands(self) -> list[str]:
        """Each suite's directory and the arguments `uv` got, as one line, sorted."""
        return sorted(s[len("start ") :] for s in self.steps() if s.startswith("start "))

    def wait_held(self, count: int) -> None:
        wait_until(
            lambda: len(self.suites("hold")) == count or self.run.proc.poll() is not None,
            f"{count} suites to hold",
        )
        assert len(self.suites("hold")) == count, (self.steps(), self.run.text())

    def release(self) -> None:
        (self.dir / "release-all").touch()


def _described(pids: list[int]) -> list[str]:
    """Each process with its command line, for a failure message."""
    described = []
    for pid in pids:
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            cmdline = b"(gone)"
        described.append(f"{pid} {cmdline.decode(errors='replace')}")
    return described


def _assert_each_suite_printed_whole(text: str, suites) -> None:
    """Every suite's three lines are in the output, one after another."""
    lines = text.splitlines()
    for suite in suites:
        at = [i for i, line in enumerate(lines) if line.startswith(f"{suite} line ")]
        assert len(at) == 3 and at == list(range(at[0], at[0] + 3)), (suite, text)


def _phase_summary(text: str, status_line: str | None = None) -> str:
    lines = [header(_BACKEND), *text.splitlines()]
    return summary(lines + ([status_line] if status_line else []))


def test_the_gate_runs_its_backend_phase_through_the_parallel_target():
    assert _phase_line() == "$(MAKE) _gate-backend-coverage"
    # The first line checks GATE_SUITE_SECONDS (its behavior is pinned below by
    # test_a_gate_bound_that_is_not_a_positive_whole_number_stops_the_phase_first).
    check, line = recipe_lines(_MAKEFILE.read_text(), "_gate-backend-coverage")
    assert check.startswith("@case '$(GATE_SUITE_SECONDS)' in "), check
    assert line.split() == [
        *"exec python3 -I $(CURDIR)/scripts/run_bounded.py --grace 60 --name $@ --".split(),
        *"$(MAKE) -j$(GATE_JOBS) -Otarget coverage-parallel COV_HTML=0".split(),
        "SUITE_SECONDS=$(GATE_SUITE_SECONDS)",
    ]


@_needs_make
def test_the_gate_phase_runs_every_suite_coverage_runs_with_the_same_command(processes):
    # `make coverage` (the loop the gate ran before) and the gate's phase start the same
    # sixteen suites, each in the same directory with the same arguments, and the
    # summary reads both logs' phase alike: sixteen sessions, the same counts.
    serial = _GatePhase(processes, "/bin/sh", target="coverage")
    assert serial.run.wait() == 0, serial.run.text()
    parallel = _GatePhase(processes, "/bin/sh")
    assert parallel.run.wait() == 0, parallel.run.text()
    assert set(serial.suites("start")) == _SUITES
    assert len(serial.commands()) == len(_SUITES)
    assert parallel.commands() == serial.commands()
    # Both start every suite through the script (issue #1742), only the phase's with a
    # bound.
    assert serial.bounded() == sorted(_SUITES), serial.steps()
    assert parallel.bounded() == sorted(_SUITES), parallel.steps()
    assert not [s for s in serial.steps() if s.startswith("parent ") and "--seconds" in s]
    assert sorted(parallel.suites("end")) == sorted(_SUITES)
    _assert_each_suite_printed_whole(parallel.run.text(), _SUITES)
    expected = f"{3 * len(_SUITES)} 0 0 0 {len(_SUITES)} pytest sessions"
    for run in (serial, parallel):
        # The log ends inside the phase, so its time reads `not recorded`.
        cells = counts_and_notes(_phase_summary(run.run.text()), _BACKEND)
        assert cells == f"not recorded {expected}", cells


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_failing_suite_fails_the_phase_by_name_and_loses_no_other_suite_s_output(
    processes, shell
):
    run = _GatePhase(processes, shell, fail="services/auth")
    status, text = run.run.wait(), run.run.text()
    assert status == 2, text
    assert re.search(r"^make\[2\]: \*\*\* \[Makefile:\d+: coverage-auth\] Error 1$", text, re.M)
    assert re.search(r"^make: \*\*\* \[\S*outer\.mk:2: everything\] Error 2$", text, re.M), text
    assert sorted(run.suites("end")) == sorted(_SUITES)
    _assert_each_suite_printed_whole(text, _SUITES)
    lines = _phase_summary(text).splitlines()
    assert lines[1].startswith(f'=== Gate summary: everything FAILED in "{_BACKEND}" '), lines
    assert re.fullmatch(
        r"Failing target: coverage-auth \(Makefile:\d+, Error 1\), called from "
        r"_gate-backend-coverage \(Makefile:\d+, Error 2\)",
        lines[2],
    ), lines
    expected = f"not recorded {3 * len(_SUITES) - 1} 1 0 0 {len(_SUITES)} pytest sessions"
    assert counts_and_notes("\n".join(lines), _BACKEND) == expected


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_hung_suite_fails_the_phase_by_name_at_its_bound(processes, shell):
    # One suite never ends; with the bound at one second the script stops it, names it,
    # and its target fails with 124 while the others finish and print. Only the hung suite
    # keeps that second: the others finish however long the host takes to run them. Its
    # second runs from its start, so on a slow host it can end before the hung suite has
    # printed its session's header; the summary's note on it is due only when it had.
    run = _GatePhase(
        processes,
        shell,
        "GATE_SUITE_SECONDS=1",
        hold="services/execution",
        only_bound="coverage-execution",
    )
    status, text = run.run.wait(), run.run.text()
    assert status == 2, text
    assert "run_bounded: coverage-execution still running after 1 s; stopping it" in text
    assert re.search(
        r"^make\[2\]: \*\*\* \[Makefile:\d+: coverage-execution\] Error 124$", text, re.M
    )
    assert sorted(run.suites("end")) == sorted(_SUITES - {"services/execution"})
    assert not _marked_processes(processes.token)
    # The others ran under the bound `_ONE_BOUND` gives them, or the race is back.
    others = [s for s in run.steps() if s.startswith("parent ") and "--seconds 1800 " in s]
    assert sorted(s.split(" ", 2)[1] for s in others) == sorted(_SUITES - {"services/execution"})
    lines = _phase_summary(text).splitlines()
    assert lines[2].startswith("Failing target: coverage-execution (Makefile:"), lines
    if run.suites("hold"):
        noted = counts_and_notes("\n".join(lines), _BACKEND)
        assert "1 pytest session(s) with no result line" in noted


@_needs_make
@pytest.mark.parametrize(
    ("value", "how"),
    [
        ("", "command line"),
        ("", "environment"),
        ("0", "command line"),
        ("00", "command line"),
        ("0600", "command line"),
        ("-1", "command line"),
        ("1.5", "command line"),
        ("abc", "command line"),
        ("1 2", "command line"),
    ],
)
def test_a_gate_bound_that_is_not_a_positive_whole_number_stops_the_phase_first(
    processes, value, how
):
    # An empty GATE_SUITE_SECONDS would give every suite no bound at all, and the others
    # would fail in each suite's own script: the phase stops at its first line, naming
    # the value, with no suite started and make failing on that line. A leading zero is
    # refused too, so that `0` and `00` need no separate rule.
    args = (f"GATE_SUITE_SECONDS={value}",) if how == "command line" else ()
    env = {"GATE_SUITE_SECONDS": value} if how == "environment" else None
    run = _GatePhase(processes, "/bin/sh", *args, env=env)
    status, text = run.run.wait(), run.run.text()
    assert status == 2, text
    assert (
        f"_gate-backend-coverage: GATE_SUITE_SECONDS is '{value}'; it must be a whole number "
        "of seconds above 0 with no leading zero (default 1800). No suite was started."
    ) in text, text
    assert re.search(
        r"^make\[1\]: \*\*\* \[Makefile:\d+: _gate-backend-coverage\] Error 2$", text, re.M
    )
    assert run.steps() == [], run.steps()


@_needs_make
@pytest.mark.parametrize("target", ["coverage-parallel", "coverage", "test", "test-root"])
def test_a_suite_seconds_in_the_environment_bounds_no_suite(processes, target):
    # An exported SUITE_SECONDS (a developer's shell, a CI job's env) must give no suite
    # a bound outside the gate's phase; only the phase's own sub-make, which sets it on
    # its command line, does. Every suite still starts through the script (#1742).
    # One suite is held past the exported second, so a bound would stop it.
    run = _GatePhase(
        processes,
        "/bin/sh",
        target=target,
        hold=".",
        env={"SUITE_SECONDS": "1", "GATE_SUITE_SECONDS": "1"},
    )
    run.wait_held(1)
    time.sleep(1.5)
    run.release()
    assert run.run.wait() == 0, run.run.text()
    assert run.suites("start"), run.steps()
    assert run.bounded() == sorted(run.suites("start")), run.steps()
    assert not [s for s in run.steps() if s.startswith("parent ") and "--seconds" in s]
    assert "still running after" not in run.run.text()


_PHASE_SIGNALS = {
    "SIGTERM to make": (signal.SIGTERM, False),
    "SIGTERM to the group": (signal.SIGTERM, True),
    "SIGINT to the group": (signal.SIGINT, True),
}


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("how", list(_PHASE_SIGNALS))
def test_a_signal_during_the_phase_stops_every_suite_and_fails_the_gate(processes, how, shell):
    # Every suite runs (held) when the signal comes. A SIGTERM to the gate's make alone
    # reaches the suites through each make sending it on to its recipe and the bound
    # script sending it on to its suite; a group signal reaches the scripts directly.
    # Either way no suite ends normally, none runs on once make has exited, make fails,
    # and nothing starts a stack (no docker call): this phase runs before the stack.
    # Whether the parallel make waits for its recipes is a race no test here can force
    # (it seldom fails to); that the outer script waits for every suite's script is
    # pinned by test_run_bounded.py's test of the wait after a signal.
    signum, group = _PHASE_SIGNALS[how]
    run = _GatePhase(processes, shell, hold="all")
    run.wait_held(len(_SUITES))
    if group:
        os.killpg(run.run.proc.pid, signum)
    else:
        os.kill(run.run.proc.pid, signum)
    status = run.run.wait()
    left = _described(_marked_processes(processes.token))
    run.release()
    assert status in (-signum, 2), (status, run.run.text())
    assert not left, left
    assert run.suites("end") == [], run.steps()
    assert sorted(run.suites("stopped")) == sorted(_SUITES), run.steps()
    assert not [s for s in run.steps() if s.startswith("start docker")], run.steps()


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_a_sigint_to_make_alone_lets_every_suite_end_then_fails(processes, shell):
    # GNU make sends a SIGINT on to no child, so the suites run to their end; make waits
    # for them, then dies by it, as for the gate's other phases.
    run = _GatePhase(processes, shell, hold="all")
    run.wait_held(len(_SUITES))
    os.kill(run.run.proc.pid, signal.SIGINT)
    run.release()
    status = run.run.wait()
    assert status in (-signal.SIGINT, 2), (status, run.run.text())
    assert sorted(run.suites("end")) == sorted(_SUITES)
    assert not _marked_processes(processes.token)


# --- Every backend suite target runs through the script (issue #1742) -----------------
#
# A SIGTERM to make alone reaches only the shell of the recipe make is running. Each
# suite target `exec`s scripts/run_bounded.py there, and the `test` and `coverage` loops
# run as a shell of their own under the script, so the signal reaches the suite and no
# process of the run is left once make has exited. The same stubs as the phase's: the
# held suite is the one running when the signal comes.

_TEST_TARGETS = [
    "test-root",
    "test-restarter",
    "test-ai-mock",
    *("test-integration-service" if s == "integration" else f"test-{s}" for s in _SERVICES),
]

_TERM_TO_MAKE = {
    # target: the suite (by directory) that runs when the signal comes
    "test (its first prerequisite)": ("test", "."),
    "test (a suite of its loop)": ("test", "services/acl"),
    "coverage (a prerequisite)": ("coverage", "infra/restarter"),
    "coverage (a suite of its loop)": ("coverage", "services/acl"),
    "test-root": ("test-root", "."),
    "test-restarter": ("test-restarter", "."),
    "test-ai-mock": ("test-ai-mock", "."),
    "test-acl": ("test-acl", "services/acl"),
    "test-integration-service": ("test-integration-service", "services/integration"),
    "coverage-restarter": ("coverage-restarter", "infra/restarter"),
    "coverage-ai-mock": ("coverage-ai-mock", "infra/ai-mock"),
    "coverage-acl": ("coverage-acl", "services/acl"),
}


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("case", list(_TERM_TO_MAKE))
def test_a_sigterm_to_make_alone_leaves_no_suite_running(processes, case, shell):
    target, held = _TERM_TO_MAKE[case]
    run = _GatePhase(processes, shell, target=target, hold=held)
    run.wait_held(1)
    os.kill(run.run.proc.pid, signal.SIGTERM)
    run.run.wait()
    left = _described(_marked_processes(processes.token))
    run.release()
    assert not left, left
    assert run.suites("stopped") == [held], run.steps()
    assert run.suites("start")[-1] == held, run.steps()
    assert held not in run.suites("end"), run.steps()
    assert run.bounded() == sorted(run.suites("start")), run.steps()


@_needs_make
def test_make_test_starts_every_suite_its_targets_start(processes):
    # The loop's suites run the commands the test-<svc> targets run, and every one of
    # them, the prerequisites' too, starts through the script with no bound.
    loop = _GatePhase(processes, "/bin/sh", target="test")
    assert loop.run.wait() == 0, loop.run.text()
    targets = _GatePhase(processes, "/bin/sh", *_TEST_TARGETS[1:], target=_TEST_TARGETS[0])
    assert targets.run.wait() == 0, targets.run.text()
    assert len(loop.commands()) == len(_TEST_TARGETS)
    assert loop.commands() == targets.commands()
    for run in (loop, targets):
        assert run.bounded() == sorted(run.suites("start")), run.steps()
        assert not [s for s in run.steps() if s.startswith("parent ") and "--seconds" in s]
    assert [s for s in loop.run.text().splitlines() if s.startswith(">>> test ")] == [
        f">>> test {s}" for s in _SERVICES
    ]


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("target", ["test", "coverage"])
def test_a_failing_suite_ends_the_loop_with_its_status(processes, target, shell):
    # `|| exit $?` keeps its meaning under the script: the loop stops at the failing
    # suite, starts none after it, and make's line names the loop with the suite's own
    # status, as before.
    # The suite fails with a status of its own, 5 (pytest's "no tests collected"), so a
    # loop that ended with a fixed `exit 1` instead would be seen.
    run = _GatePhase(
        processes, shell, target=target, fail="services/acl", env={"SUITE_FAIL_STATUS": "5"}
    )
    status, text = run.run.wait(), run.run.text()
    assert status == 2, text
    assert re.search(rf"^make: \*\*\* \[Makefile:\d+: {target}\] Error 5$", text, re.M), text
    started = [s for s in run.suites("start") if s.startswith("services/")]
    assert started == [f"services/{s}" for s in _SERVICES[: _SERVICES.index("acl") + 1]]
    assert run.suites("end")[-1] == "services/acl", run.steps()


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("failing", ["services/acl", "infra/ai-mock", ""])
def test_the_recursion_census_goes_on_past_a_failing_suite_and_fails(processes, shell, failing):
    # `make recursion-census` (issue #2036) is a check only if it fails when a suite
    # does: unlike the loops above it goes on to the last suite, names the failing one
    # with its status, and then fails, whether that suite was the last or not. With no
    # failing suite it exits 0.
    run = _GatePhase(
        processes,
        shell,
        target="recursion-census",
        fail=failing,
        env={"SUITE_FAIL_STATUS": "5"},
    )
    status, text = run.run.wait(), run.run.text()
    assert sorted(run.suites("end")) == sorted(_SUITES), run.steps()
    shown = {s: "passed" for s in {*_SUITES, "tests/unit"} - {"."}}
    if failing:
        shown[failing] = "FAILED (exit 5)"
    summed = text.split("recursion census covered these suites:\n", 1)[1]
    assert dict(re.findall(r"^  (\S+): (.+), \d+ s$", summed, re.M)) == shown, text
    ended = re.findall(r"^make: \*\*\* \[Makefile:\d+: recursion-census\] (.+)$", text, re.M)
    assert (status, ended) == ((2, ["Error 1"]) if failing else (0, [])), text


@_needs_make
@pytest.mark.parametrize("target", ["test", "coverage"])
def test_ctrl_c_stops_the_loop_s_suite_and_leaves_nothing(processes, target):
    # A SIGINT to make's whole process group, as Ctrl-C in a terminal sends: the loop's
    # suite runs in a session of its own and gets the signal through the scripts, ends
    # of it, and no suite after it starts.
    run = _GatePhase(processes, "/bin/sh", target=target, hold="services/acl")
    run.wait_held(1)
    os.killpg(run.run.proc.pid, signal.SIGINT)
    run.run.wait()
    left = _described(_marked_processes(processes.token))
    run.release()
    assert not left, left
    assert run.suites("stopped") == ["services/acl"], run.steps()
    assert run.suites("start")[-1] == "services/acl", run.steps()


def _checkout_copy(processes: Processes, name: str) -> Path:
    """A directory named `name` holding a copy of the Makefile and the script, and the
    directories the suites run in: enough for make to run every backend suite target
    over the stub suites."""
    copy = processes.tmp_path / name
    (copy / "scripts").mkdir(parents=True)
    shutil.copy(_MAKEFILE, copy / "Makefile")
    shutil.copy(_REPO_ROOT / "scripts" / "run_bounded.py", copy / "scripts" / "run_bounded.py")
    for suite in _SUITES:
        (copy / suite).mkdir(parents=True, exist_ok=True)
    return copy


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("target", ["test-acl", "coverage-acl", "test-root", "test", "coverage"])
def test_a_checkout_path_with_a_space_and_a_quote_runs_every_suite(processes, target, shell):
    # The script's path is the checkout's own: a space or a single quote in it must
    # reach python3 as one word, in a suite target's recipe and inside a loop's quoted
    # script alike, as the suites ran before the script stood in front of them.
    copy = _checkout_copy(processes, "it's a checkout")
    run = _GatePhase(processes, shell, target=target, repo=copy)
    assert run.run.wait() == 0, run.run.text()
    # `test` runs test-root, test-restarter, and test-ai-mock from the root, and
    # `coverage` the restarter's and the AI mock's suites in their own directories.
    services = [f"services/{s}" for s in _SERVICES]
    expected = {
        "test-acl": ["services/acl"],
        "coverage-acl": ["services/acl"],
        "test-root": ["."],
        "test": [".", ".", ".", *services],
        "coverage": sorted(_SUITES),
    }[target]
    assert sorted(run.suites("start")) == sorted(expected), run.steps()
    assert sorted(run.suites("end")) == sorted(expected), run.steps()
    parents = [s for s in run.steps() if s.startswith("parent ")]
    script = f"python3 -I {copy}/scripts/run_bounded.py "
    assert len(parents) == len(expected) and all(script in s for s in parents), parents


@_needs_make
@pytest.mark.parametrize("shell", _SHELLS)
def test_the_recursion_census_finds_its_plugin_in_any_checkout_path(processes, shell):
    # The census's suites load the plugin from the checkout's scripts/ on PYTHONPATH,
    # ahead of what the caller has there: a space, a quote, or a `$` in the checkout's
    # path must reach them as written.
    copy = _checkout_copy(processes, "it's a $HOME checkout")
    run = _GatePhase(
        processes, shell, target="recursion-census", repo=copy, env={"PYTHONPATH": "/callers/own"}
    )
    assert run.run.wait() == 0, run.run.text()
    paths = [s.split(" ", 2)[2] for s in run.steps() if s.startswith("pythonpath ")]
    assert paths == [f"{copy}/scripts:/callers/own"] * len(_SUITES), run.steps()
