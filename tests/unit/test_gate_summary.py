"""Unit and functional tests for scripts/gate_summary.py, the `make everything` summary.

The script lives under scripts/, not inside a package, so it is loaded by path (and
registered in sys.modules first, which its dataclasses need).

Unit tests run the parser and the summary over recorded gate output: green.txt is cut
from a real green `make everything` log (every phase header, every pytest and vitest
summary line, the seeded e2e exempt block, both locust runs with a periodic table
before each shutdown), and seeded_e2e_failure_tail.txt from a real red one (a seeded
e2e failure, make's error lines, the trapped teardown). The other cases (a truncated
log, a no-load run, a failure in gate-clean or in a sub-step) are built from those
recorded lines. Times are fed as numbers; no test reads the clock or asserts a
wall-clock bound.

Where the producer of a format can be called, the input comes from it, not from a
copy, so a format change fails here instead of the summary quietly reading `not
found`: the seeded e2e blocks from tests/e2e/conftest.py, pytest's summary line from
an inner pytest run, and locust's tables from locust's own formatters (in a
subprocess, so gevent's monkey patching never touches this process).

Functional tests run the real CLI as a subprocess over a fake gate (passthrough
bytes, exit status, signal forwarding, environment and stdin, a summary that
raises, a gate that leaves its output pipe open), and run the Makefile's real
`everything-withsummary` recipe with real make over a fake `everything` target.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.e2e.conftest import format_exempt_block, format_sessionfinish_report, format_skip_block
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
OIDC_MODE = "OIDC-mode stack tests (gate auth switched to OIDC)"
TAKE_OFF_MOCK = "Taking the stack off the AI mock (the stack left up uses .env's provider)"
OIDC_LOAD_LINE = (
    "OIDC sign-in load (locust 2.47.0, 5 users, 30 s): 1310 requests, 0 failures (0.00%), "
    "44.59 req/s; median 7 ms, p95 73 ms, p99 80 ms, max 130 ms"
)
LOAD_LINE = (
    "Load (locust 2.47.0, 20 users, 60 s): 798 requests, 0 failures (0.00%), 13.32 req/s; "
    "median 14 ms, p95 220 ms, p99 340 ms, max 580 ms"
)
WALL_START = datetime(2026, 12, 1, 22, 12, 0, tzinfo=UTC)
WALL_END = datetime(2026, 12, 1, 23, 40, 5, tzinfo=UTC)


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
    "E2E tests": "319 0 0 64",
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
        "E2E tests",
        "LDAP-mode stack tests (gate auth switched to LDAP)",
        OIDC_MODE,
        "Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres)",
        "Seeding gate stack",
        SEEDED,
        "Load / stress tests",
        TAKE_OFF_MOCK,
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
    lines = upto(GREEN, header("E2E tests")) + ["=" * 30 + " test session starts " + "=" * 29]
    interrupted = gs.Outcome(exit_status=143, signal=15, started_at=0.0, ended_at=5.0)
    text = summary(lines, interrupted, {})
    assert text.splitlines()[1] == (
        '=== Gate summary: everything INTERRUPTED (signal 15) during "E2E tests" after 0:00:05 '
        "(exit 143) ==="
    )
    assert row_status(text)["E2E tests"] == "INTERRUPTED"
    assert counts_and_notes(text, "E2E tests") == (
        "0:00:05 not found counts not found; 1 pytest session(s) with no result line"
    )
    assert "(no counts for 1 phase(s) that run tests)" in text
    logged = summary(lines)
    assert row_status(logged)["E2E tests"] == "incomplete"
    assert "not found counts not found" in counts_and_notes(logged, "E2E tests")


def test_a_multi_session_phase_cut_mid_session_says_one_session_has_no_result():
    backend = header("Backend tests with coverage (13 services)")
    start = GREEN.index(backend)
    lines = GREEN[: start + 7] + ["=" * 30 + " test session starts " + "=" * 29]
    text = summary(lines)
    assert counts_and_notes(text, "Backend tests with coverage (13 services)") == (
        "not recorded 3080 0 0 0 3 pytest sessions; 1 pytest session(s) with no result line"
    )


def test_a_green_test_phase_with_no_results_is_flagged_not_failed():
    # The contract phase prints no pytest line at all (as a `-q` run would not).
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


def test_a_missing_percentile_table_keeps_the_request_figures():
    title = next(
        i for i, line in enumerate(GREEN) if line == "Response time percentiles (approximated)"
    )
    lines = GREEN[:title] + GREEN[title + 7 :]
    assert "Response time percentiles (approximated)" in lines  # only the load run's remains
    text = summary(lines)
    assert (
        "OIDC sign-in load (locust 2.47.0, 5 users, 30 s): 1310 requests, 0 failures (0.00%), "
        "44.59 req/s; percentiles not found"
    ) in text.splitlines()


# --- EVERYTHING_LOAD=0 --------------------------------------------------------------


def _no_load_run() -> list[str]:
    oidc_load = GREEN.index(header("OIDC sign-in load (locust OidcLoginUser, 30 s)"))
    oidc_e2e = GREEN.index(header("OIDC browser e2e against the gate stack"))
    load = GREEN.index(header("Load / stress tests"))
    take_off = GREEN.index(header(TAKE_OFF_MOCK))
    return (
        GREEN[:oidc_load]
        + [header("Skipping the OIDC sign-in load (OIDC_STACK_LOAD=0)"), ""]
        + GREEN[oidc_e2e:load]
        + [header("Skipping load tests (EVERYTHING_LOAD=0)"), ""]
        + GREEN[take_off:]
    )


def test_a_no_load_run_shows_both_load_runs_skipped():
    times = {header("Skipping load tests (EVERYTHING_LOAD=0)"): 10.0, header(TAKE_OFF_MOCK): 13.0}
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
        "5 passed in 0.10s",  # the -q form, without separators (a stated limit)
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
            "$(GATEWAY_URL)", "https://localhost"
        )
        before = parser.current
        parser.feed(header(title) + "\n")
        opened.append((entry.title, parser.current != before or entry.end or entry.skips))
        # A header already passed, a pytest separator, and an unknown header are sub-steps.
        for stray in (
            "Checking uv.lock is in sync (fails instead of rewriting it)",
            "short test summary info",
            "Restoring gate auth to local mode",
        ):
            current = parser.current
            parser.feed(header(stray) + "\n")
            assert parser.current == current or stray == entry.title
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
    assert gs.title_pattern("costs $$5 ${X}").fullmatch("costs $5 anything")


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


@pytest.mark.parametrize("errors", [1, 2])
def test_a_real_pytest_run_s_summary_line_and_short_summary_are_read(tmp_path, errors):
    error_tests = "\n\n".join(f"def test_error_{n}(broken):\n    pass" for n in range(errors))
    (tmp_path / "test_inner.py").write_text(_INNER_TESTS.format(errors=error_tests))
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
    lines = upto(GREEN, header("Contract tests")) + run.stdout.splitlines()
    parser = parse(lines)
    row = parser.row
    assert row.pytest_sessions == 1
    assert row.pytest_open_sessions == 0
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
    stats.log_request("POST", "/api/b", 5000, 0)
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
        "max": total.get_response_time_percentile(1.0),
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


# --- The CLI over a fake gate -----------------------------------------------------

_FAKE_GATE = r"""
import json, os, signal, subprocess, sys

mode, status, path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
out, err = sys.stdout.buffer, sys.stderr.buffer
if mode == "payload":
    with open(path, "rb") as source:
        data = source.read()
    for index, line in enumerate(data.splitlines(keepends=True)):
        stream = out if index % 2 == 0 else err
        stream.write(line)
        stream.flush()
elif mode == "env":
    with open(path, "w") as dump:
        json.dump(dict(os.environ), dump)
    out.write(b"stdin: " + sys.stdin.buffer.readline())
    out.flush()
elif mode == "signal":
    with open(path, "w") as pid_file:
        pid_file.write(str(os.getpid()))

    # os.write, not the buffered stdout: the signal may land while READY is being
    # flushed, and a buffered write from the handler would re-enter that flush.
    def on_signal(signum, frame):
        os.write(1, b"\n=== Tearing down ephemeral gate stack ===\nteardown done\n")
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    os.write(1, b"\n=== Contract tests ===\n\n=== Integration tests ===\nREADY\n")
    while True:
        signal.pause()
elif mode == "holder":
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    with open(path, "w") as pid_file:
        pid_file.write(str(holder.pid))
    out.write(b"gate done\n")
    out.flush()
sys.exit(status)
"""


@pytest.fixture
def fake_gate(tmp_path) -> Path:
    path = tmp_path / "fake_gate.py"
    path.write_text(_FAKE_GATE)
    return path


def _runner(*args: str) -> list[str]:
    return [sys.executable, "-I", str(_SCRIPT_PATH), *args]


# Recorded output with the bytes a byte-exact passthrough must keep: a line that is not
# UTF-8, a CRLF line, a line with an escape sequence, and a last line with no newline.
_PAYLOAD = (
    (_FIXTURES / "green.txt").read_bytes()
    + b"not utf-8: \xff\xfe\n"
    + b"crlf line\r\n"
    + b"\x1b[31mred\x1b[0m\n"
    + b"no newline at the end"
)


@pytest.mark.parametrize("status", [0, 2])
def test_the_gate_s_bytes_pass_through_unchanged_then_the_summary_and_its_status(
    tmp_path, fake_gate, status
):
    payload = tmp_path / "payload.bin"
    payload.write_bytes(_PAYLOAD)
    run = subprocess.run(
        _runner(
            "run", "--", sys.executable, "-I", str(fake_gate), "payload", str(status), str(payload)
        ),
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == status
    assert run.stdout.startswith(_PAYLOAD)
    tail = run.stdout[len(_PAYLOAD) :].decode()
    verdict = "passed in " if status == 0 else f'FAILED in "{TAKE_OFF_MOCK}" after '
    assert tail.startswith(f"\n=== Gate summary: everything {verdict}"), tail
    assert tail.splitlines()[1].endswith(f"(exit {status}) ===")
    assert LOAD_LINE in tail.splitlines()
    assert re.search(r"^Started \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC, ended ", tail, re.M)
    assert run.stderr == b""


def test_the_gate_gets_the_runner_s_environment_and_stdin_unchanged(tmp_path, fake_gate):
    dump = tmp_path / "env.json"
    env = {**os.environ, "GATE_SUMMARY_TEST_MARKER": "kept as is", "PYTHONDONTWRITEBYTECODE": "1"}
    run = subprocess.run(
        _runner("run", "--", sys.executable, "-I", str(fake_gate), "env", "0", str(dump)),
        input=b"from stdin\n",
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0
    assert run.stdout.startswith(b"stdin: from stdin\n")
    assert json.loads(dump.read_text()) == env


@pytest.mark.parametrize(("signum", "status"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_to_the_runner_reaches_the_gate_and_its_teardown_is_logged(
    tmp_path, fake_gate, signum, status
):
    pid_file = tmp_path / "gate.pid"
    proc = subprocess.Popen(
        _runner("run", "--", sys.executable, "-I", str(fake_gate), "signal", "0", str(pid_file)),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        seen = []
        while not seen or seen[-1] != b"READY\n":
            line = proc.stdout.readline()
            assert line, b"".join(seen)
            seen.append(line)
        proc.send_signal(signum)
        rest, _ = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        # A failing run must not leave the fake gate waiting for a signal forever.
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
    text = (b"".join(seen) + rest).decode()
    assert proc.returncode == status
    assert "=== Tearing down ephemeral gate stack ===\nteardown done\n" in text
    summary_lines = text[text.index("=== Gate summary") :].splitlines()
    assert summary_lines[0] == (
        f"=== Gate summary: everything INTERRUPTED (signal {int(signum)}) during "
        f'"Integration tests" after {summary_lines[0].split(" after ")[1].split(" ")[0]} '
        f"(exit {status}) ==="
    )
    rows = row_status("\n".join(summary_lines))
    assert rows["Integration tests"] == "INTERRUPTED"
    assert rows["E2E tests"] == "not run"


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


@pytest.mark.parametrize("broken", ["render", "parser"])
@pytest.mark.parametrize("status", [0, 2])
def test_a_summary_that_raises_never_changes_the_gate_s_status_or_its_output(
    tmp_path, fake_gate, broken, status
):
    payload = tmp_path / "payload.bin"
    payload.write_bytes(_PAYLOAD)
    run = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _BREAKER,
            str(_SCRIPT_PATH),
            broken,
            "run",
            "--",
            sys.executable,
            "-I",
            str(fake_gate),
            "payload",
            str(status),
            str(payload),
        ],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == status
    assert (
        run.stdout
        == _PAYLOAD
        + (
            f"\n=== Gate summary could not be built (RuntimeError); the gate's exit status "
            f"{status} stands ===\n"
        ).encode()
    )
    assert b"RuntimeError: forced" in run.stderr


def test_a_gate_that_leaves_its_output_open_does_not_hold_the_summary(tmp_path, fake_gate):
    pid_file = tmp_path / "holder.pid"
    try:
        run = subprocess.run(
            _runner(
                "run",
                "--drain-seconds",
                "1",
                "--",
                sys.executable,
                "-I",
                str(fake_gate),
                "holder",
                "0",
                str(pid_file),
            ),
            capture_output=True,
            # A liveness bound, not a speed bound: the holder sleeps 300 seconds.
            timeout=120,
            check=False,
        )
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert run.returncode == 0
    text = run.stdout.decode()
    assert text.startswith("gate done\n")
    assert (
        "(gate output still open 1 s after the gate exited; the summary does not wait for it)"
        in text
    )
    assert "=== Gate summary: everything passed in " in text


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


# --- The real recipe under real make ------------------------------------------------

_needs_make = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _wrapper_rule() -> str:
    """The Makefile's own `everything-withsummary` rule line and recipe, verbatim."""
    text = _MAKEFILE.read_text()
    rule = next(line for line in text.splitlines() if line.startswith("everything-withsummary:"))
    recipe = recipe_lines(text, "everything-withsummary")
    return rule + "\n" + "".join(f"\t{line}\n" for line in recipe)


_FAKE_EVERYTHING = """
SUBMAKE := $(MAKE)
GATEWAY_URL := https://localhost

{wrapper}
everything:
\t@echo ran > ran.marker
\t@echo ""
\t@echo "=== Checking uv.lock is in sync (fails instead of rewriting it) ==="
\t@echo ""
\t@echo "=== Starting ephemeral stack for integration + e2e + load ==="
\t@ok=0; trap 'if [ "$$ok" != 1 ]; then echo ""; \\
\t\techo "=== Tearing down ephemeral gate stack ==="; fi' EXIT; \\
\t\techo "" && echo "=== Contract tests ===" && \\
\t\t$(MAKE) inner && \\
\t\tif [ "$(EVERYTHING_LOAD)" != "0" ]; then \\
\t\t\techo "" && echo "=== Load / stress tests ==="; \\
\t\telse \\
\t\t\techo "" && echo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \\
\t\tfi && \\
\t\tok=1
\t@echo ""
\t@echo "=== everything complete: gate stack left running and seeded at $(GATEWAY_URL) ==="

inner:
\t@echo "========== 3 passed in 0.10s =========="
\t@exit $(INNER_STATUS)
"""


@pytest.fixture
def make_dir(tmp_path) -> Path:
    (tmp_path / "scripts").mkdir()
    shutil.copy2(_SCRIPT_PATH, tmp_path / "scripts" / "gate_summary.py")
    (tmp_path / "Makefile").write_text(_FAKE_EVERYTHING.format(wrapper=_wrapper_rule()))
    return tmp_path


def _make(make_dir: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
    return subprocess.run(
        ["make", "--no-print-directory", "-C", str(make_dir), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@_needs_make
def test_the_real_recipe_fails_exactly_when_the_gate_does_and_names_the_failing_target(make_dir):
    red = _make(make_dir, "everything-withsummary", "INNER_STATUS=1", "EVERYTHING_LOAD=1")
    assert red.returncode == 2
    assert "=== Tearing down ephemeral gate stack ===" in red.stdout
    lines = red.stdout[red.stdout.index("=== Gate summary") :].splitlines()
    assert lines[0].startswith('=== Gate summary: everything FAILED in "Contract tests" after ')
    assert lines[0].endswith("(exit 2) ===")
    assert re.fullmatch(r"Failing target: inner \(Makefile:\d+, Error 1\)", lines[1])
    assert "everything-withsummary] Error 2" in red.stderr
    green = _make(make_dir, "everything-withsummary", "INNER_STATUS=0", "EVERYTHING_LOAD=1")
    assert green.returncode == 0, green.stdout + green.stderr
    assert "=== Gate summary: everything passed in " in green.stdout
    assert "Load: load figures not found" in green.stdout


@_needs_make
def test_command_line_variables_reach_the_gate_so_load_0_reads_skipped(make_dir):
    run = _make(make_dir, "everything-withsummary", "INNER_STATUS=0", "EVERYTHING_LOAD=0")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "=== Skipping load tests (EVERYTHING_LOAD=0) ===" in run.stdout
    summary_text = run.stdout[run.stdout.index("=== Gate summary") :]
    assert row_status(summary_text)["Load / stress tests"] == "skipped"
    assert "Load: skipped" in summary_text.splitlines()


@_needs_make
def test_a_dry_run_of_the_real_recipe_prints_the_command_and_starts_nothing(make_dir):
    run = _make(make_dir, "-n", "everything-withsummary")
    assert run.returncode == 0, run.stderr
    assert run.stdout == "python3 -I scripts/gate_summary.py run -- make everything\n"
    assert not (make_dir / "ran.marker").exists()


def test_the_fake_everything_used_above_prints_only_table_headers():
    # The fake gate must speak the real table, or the tests above prove nothing.
    titles = re.findall(r'"=== (.+?) ==="', _FAKE_EVERYTHING)
    for title in titles:
        expanded = title.replace("$(GATEWAY_URL)", "https://localhost")
        assert any(p.fullmatch(expanded) for p in PATTERNS) or title.startswith("Tearing down"), (
            title
        )
