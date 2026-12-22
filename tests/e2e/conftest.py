"""Selenium E2E test fixtures using Docker Selenium (standalone-chrome).

The Selenium container runs on the same Docker network as HERD,
so it reaches the app via the Traefik container hostname.
Tests connect to the remote WebDriver at http://localhost:4444.
"""

import io
import json
import os
import re
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.command import Command
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from tests._stack_aim import refuse_half_aimed_run


def _load_repo_env() -> None:
    """Populate os.environ from the repo-root .env, matching docker-compose.

    docker-compose auto-loads .env when bringing up the stack, but pytest
    does not. Without this, the seeded admin (from .env SUPERADMIN_*) and
    the credentials this conftest tries to log in with can disagree.
    Existing env vars win so callers can still override per-run.
    """
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_repo_env()


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a run whose addresses name different stacks (tests/_stack_aim.py)."""
    refuse_half_aimed_run("e2e")


# Base URL as seen by the Selenium container (inside Docker network).
BASE_URL = os.environ.get("E2E_BASE_URL", "https://traefik")

# Base URL as seen by the pytest process (host-side). Used for direct API calls
# made by test fixtures to seed or tear down data without going through the browser.
HOST_BASE_URL = os.environ.get("E2E_HOST_BASE_URL", "https://localhost")

# Selenium Hub URL (exposed to host via port mapping).
SELENIUM_HUB = os.environ.get("SELENIUM_HUB", "http://localhost:4444/wd/hub")

REDACTED = "[redacted]"


class _Secret(str):
    """A password that pytest never prints (issue #1266).

    pytest renders traceback arguments (`--tb=long`, the first and last frames
    under `--tb=auto`) and `-l` locals through saferepr, which calls repr(),
    so a frame holding a _Secret shows `'[redacted]'` there and in the
    traceback.txt the failure-artifact hook writes. Everything that USES the
    value sees the real text: it is a str, so typing it, `str(secret)`,
    f-strings, comparison, and JSON encoding are unchanged.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return repr(REDACTED)


# Admin credentials. Fall back through E2E_* (per-run override) to SUPERADMIN_*
# (matches what the stack actually seeds from .env) to a generic default.
ADMIN_EMAIL = os.environ.get("E2E_EMAIL") or os.environ.get("SUPERADMIN_EMAIL", "admin@example.com")
ADMIN_PASSWORD = _Secret(
    os.environ.get("E2E_PASSWORD") or os.environ.get("SUPERADMIN_PASSWORD", "admin123!")
)

WAIT_TIMEOUT = 15

# -- Seeded-stack skip gate (issue #629) --------------------------------------
#
# On an unseeded stack every test gated on an available device
# (transient_reservation above, pw_two_devices_with_ports, the fork tests'
# _pw_create_reserved_topology helper, ...) skips by design. The unseeded pass of
# the everything recipe and nightly.yml (`make test-e2e E2E_MARK_EXPR=empty_stack`)
# runs only the tests marked empty_stack, the empty-stack UI paths (issue #1307).
# HERD_E2E_REQUIRE_NO_SKIP=1 (set by `make test-e2e-seeded`) runs the whole suite
# against a seeded stack and turns any remaining skip into a failure, so a silent
# skip regression on the seeded pass shows up red instead of a quiet pass.
HERD_E2E_REQUIRE_NO_SKIP = "HERD_E2E_REQUIRE_NO_SKIP"

# A test carrying @pytest.mark.seeded_skip_ok("reason") is expected to keep
# skipping even on a seeded stack (an environmental gate the seed can't
# satisfy, e.g. AUTH_METHOD=local, or a deliberately opt-in/manual case). Its
# skip is excluded from the failing count but still surfaced, in a separate
# "exempt" block, so the log doesn't hide it. Registered in the root
# pyproject.toml `markers` list; filterwarnings=["error"] would otherwise turn
# the unregistered-marker warning into a collection error.
_exempt_reasons: dict[str, str] = {}
_skip_reports: list[tuple[str, str]] = []
_exempt_reports: list[tuple[str, str]] = []


def _skip_reason(report: pytest.TestReport) -> str:
    """Best-effort human-readable reason from a skipped test's longrepr."""
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2])
    if longrepr:
        return str(longrepr)
    return "skipped"


def format_skip_block(skips: list[tuple[str, str]]) -> str:
    """Render collected (nodeid, reason) pairs as the failure-mode report block.

    Pure and stack-free (no pytest hook machinery) so it can be unit tested
    directly, in tests/unit/test_e2e_seed_gate.py, without importing this
    module's Selenium/Playwright fixtures. Unchanged by the seeded_skip_ok
    exemption: callers pass only the non-exempt skips in here.
    """
    lines = [f"HERD_E2E_REQUIRE_NO_SKIP=1: {len(skips)} test(s) skipped on a seeded stack:"]
    for nodeid, reason in skips:
        lines.append(f"  {nodeid}: {reason}")
    return "\n".join(lines)


def format_exempt_block(exempt: list[tuple[str, str]]) -> str:
    """Render seeded_skip_ok-exempted skips as their own labeled block.

    Kept separate from format_skip_block (which stays unchanged) so an
    exempted skip never inflates the failing count; this is visibility only,
    an empty list renders as the empty string so callers can skip it cleanly.
    """
    if not exempt:
        return ""
    lines = ["exempt (seeded_skip_ok):"]
    for nodeid, reason in exempt:
        lines.append(f"  {nodeid}: {reason}")
    return "\n".join(lines)


def format_sessionfinish_report(skips: list[tuple[str, str]], exempt: list[tuple[str, str]]) -> str:
    """Render the full sessionfinish log output from the two report lists.

    Pure and stack-free, mirroring format_skip_block/format_exempt_block, so
    it can be unit tested directly. Returns the empty string when both lists
    are empty (nothing to print). The failing block (format_skip_block) is
    included only when skips is non-empty, so an all-exempt run prints just
    the exempt block rather than a "0 test(s) skipped" header with nothing
    under it.
    """
    if not skips and not exempt:
        return ""
    blocks = []
    if skips:
        blocks.append(format_skip_block(skips))
    exempt_block = format_exempt_block(exempt)
    if exempt_block:
        blocks.append(exempt_block)
    return "\n" + "\n\n".join(blocks) + "\n"


# -- Failure artifacts (durable evidence on disk) -----------------------------
#
# An e2e failure against the gate stack previously left no trace beyond
# .pytest_cache/v/cache/lastfailed: one nodeid, no screenshot, no page state,
# no console log, and a full replay could not always reproduce it. This hook
# captures what the browser fixtures can still tell us at the moment a test
# fails, best-effort, and writes it to disk so the failure is diagnosable
# after the fact without needing to catch it live.

# Console/pageerror messages collected per Playwright Page, keyed by id(page)
# since Page itself is not hashable in a way we want to rely on. The pw_page
# fixture below registers the listeners and pops its own entry on teardown,
# so this never grows across a session and never leaks staled pages.
_pw_console_log: dict[int, list[str]] = {}

# Browser objects created while the current test runs (issue #1266), as
# (kind, object) pairs: kind "playwright" holds a Page, kind "selenium" a
# WebDriver. A login helper that times out inside a fixture raises before the
# test function receives the page or driver, so item.funcargs never holds it
# and the setup-failure branch of the artifact hook has nothing to look up;
# pw_page and _open_selenium_driver register the object here the moment it
# exists instead. pytest_runtest_makereport clears the list after every phase
# of every test (passed, skipped, or failed, in setup, call, or teardown), so
# nothing one test registered is ever seen while the next test runs.
_setup_browsers: list[tuple[str, object]] = []


def register_setup_browser(kind: str, browser) -> None:
    """Record a page ("playwright") or driver ("selenium") a fixture just created.

    The failure-artifact hook captures every registered object when the
    test's SETUP phase fails. Registration is cheap and never read on a
    passing test; the hook empties the list after each phase.
    """
    _setup_browsers.append((kind, browser))


# One <input ...> start tag, quote-aware so a `>` inside a quoted attribute
# value does not end the match early.
_INPUT_TAG_RE = re.compile(r"""<input\b(?:"[^"]*"|'[^']*'|[^'">])*>""", re.IGNORECASE)
# One attribute after the tag name: whitespace, a name, and an optional value
# (double-quoted, single-quoted, or bare), read left to right from the tag name.
_ATTR_RE = re.compile(r"""\s+([^\s"'<>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'=<>`]+))?""")


def _scrub_input_tag(tag: str) -> str:
    """Redact the `value` attribute of one <input> start tag when its `type` is password.

    The attributes are tokenized in order, so text that only looks like
    `value=` or `type=password` inside another attribute's quoted value is
    never mistaken for the attribute itself.
    """
    pos = len("<input")
    is_password = False
    value_spans = []
    while (match := _ATTR_RE.match(tag, pos)) is not None:
        name, raw = match.group(1).lower(), match.group(2)
        if raw is not None:
            if name == "type" and raw.strip("\"'").lower() == "password":
                is_password = True
            elif name == "value":
                value_spans.append(match.span(2))
        pos = match.end()
    if not is_password:
        return tag
    for start, end in reversed(value_spans):
        tag = f'{tag[:start]}"{REDACTED}"{tag[end:]}'
    return tag


def redact_password_values(html: str) -> str:
    """Replace the value attribute of every password input with `[redacted]`.

    React reflects a controlled input's value into its `value` ATTRIBUTE
    (react-dom sets `defaultValue` on every update), so the serialized DOM of
    a login page that timed out after the form was filled carries the typed
    password in plain text. Every page.html the artifact hook writes goes
    through this first. Inputs of any other type are left exactly as they
    were; a password input with no value attribute is left as it was.
    """
    return _INPUT_TAG_RE.sub(lambda match: _scrub_input_tag(match.group(0)), html)


@dataclass
class FailureCapture:
    """Best-effort snapshot of browser state at the moment a test failed.

    Every field is optional: any capture step (screenshot, page source, ...)
    can fail on its own, and a failure there is recorded in `errors` rather
    than raised, so one broken capture step never hides the others or the
    original test failure.
    """

    url: str | None = None
    html: str | None = None
    screenshot_png: bytes | None = None
    console: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]")
_MAX_DIR_NAME_LEN = 200


def artifact_dir_for(nodeid: str, root: Path) -> Path:
    """Map a test nodeid to a filesystem-safe directory under root.

    Every character outside [A-Za-z0-9._-] becomes `_` (nodeid separators
    `/`, `::`, `[`, `]`, and any spaces included), and the result is
    truncated to 200 chars so a heavily parametrized nodeid cannot exceed
    typical filename length limits.
    """
    sanitized = _SANITIZE_RE.sub("_", nodeid)[:_MAX_DIR_NAME_LEN]
    return root / sanitized


def save_failure_artifacts(root: Path, nodeid: str, capture: FailureCapture, longrepr: str) -> Path:
    """Write a FailureCapture to disk under root, keyed by nodeid, and return the dir.

    Pure aside from filesystem writes (no pytest or browser objects), so it is
    unit-testable directly. Creates the directory (including parents) and
    overwrites on rerun: a fresh run of the same failing test replaces the
    prior artifacts rather than accumulating stale ones alongside them.
    Always writes traceback.txt, console.log (even when empty), and
    meta.txt; page.html and screenshot.png are written only when present.
    """
    out_dir = artifact_dir_for(nodeid, root)
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "traceback.txt").write_text(longrepr, encoding="utf-8")

    if capture.html is not None:
        (out_dir / "page.html").write_text(capture.html, encoding="utf-8")

    if capture.screenshot_png is not None:
        (out_dir / "screenshot.png").write_bytes(capture.screenshot_png)

    (out_dir / "console.log").write_text(
        "\n".join(capture.console) + ("\n" if capture.console else ""), encoding="utf-8"
    )

    meta_lines = [f"url: {capture.url}", f"timestamp: {datetime.now(timezone.utc).isoformat()}"]
    meta_lines.extend(capture.errors)
    (out_dir / "meta.txt").write_text("\n".join(meta_lines) + "\n", encoding="utf-8")

    return out_dir


def artifact_root() -> Path:
    """The root directory failure artifacts are written under.

    Resolved at call time (not import time) from HERD_E2E_ARTIFACT_DIR, so a
    test can set the env var via monkeypatch and see it take effect; falls
    back to a `herd-e2e-artifacts` directory under the platform temp dir.
    """
    override = os.environ.get("HERD_E2E_ARTIFACT_DIR")
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / "herd-e2e-artifacts"


def format_artifact_block(dirs: list[Path]) -> str:
    """Render the sessionfinish summary of failure-artifact directories written this run.

    Pure and stack-free, mirroring format_skip_block, so it is unit
    testable. Callers are expected to only invoke this when dirs is
    non-empty; an empty list still renders a well-formed (if unhelpful)
    header with no following lines.
    """
    lines = [f"e2e failure artifacts written for {len(dirs)} test(s):"]
    for d in dirs:
        lines.append(f"  {d}")
    return "\n".join(lines)


_artifact_dirs_written: list[Path] = []


def _capture_playwright(page) -> FailureCapture:
    capture = FailureCapture(console=list(_pw_console_log.get(id(page), [])))
    try:
        capture.url = page.url
    except Exception as exc:
        capture.errors.append(f"url: {exc}")
    try:
        capture.html = redact_password_values(page.content())
    except Exception as exc:
        capture.errors.append(f"content: {exc}")
    try:
        capture.screenshot_png = page.screenshot(full_page=True)
    except Exception as exc:
        capture.errors.append(f"screenshot: {exc}")
    return capture


def _capture_selenium(driver) -> FailureCapture:
    capture = FailureCapture()
    try:
        capture.url = driver.current_url
    except Exception as exc:
        capture.errors.append(f"current_url: {exc}")
    try:
        capture.html = redact_password_values(driver.page_source)
    except Exception as exc:
        capture.errors.append(f"page_source: {exc}")
    try:
        capture.screenshot_png = driver.get_screenshot_as_png()
    except Exception as exc:
        capture.errors.append(f"screenshot: {exc}")
    try:
        capture.console = [str(entry) for entry in _selenium_browser_log(driver)]
    except Exception as exc:
        capture.errors.append(f"console: {exc}")
    return capture


def _selenium_browser_log(driver) -> list:
    """The browser console log of a remote Chrome session (issue #1266).

    The fixtures create `webdriver.Remote`, which has no `get_log` method
    (only the local Chromium drivers do), so the log is read with the
    getLog command itself. It holds entries only because
    _make_chrome_options asks for `goog:loggingPrefs` browser ALL. A Grid
    that refuses the command raises, and the caller writes the error into
    meta.txt as a `console:` line instead of leaving console.log silently
    empty.
    """
    return driver.execute(Command.GET_LOG, {"type": "browser"})["value"]


def _write_and_annotate(report: pytest.TestReport, nodeid: str, capture: FailureCapture) -> None:
    """Write one capture to disk and append its section to the report."""
    longrepr = str(report.longrepr) if report.longrepr else "(no longrepr)"
    out_dir = save_failure_artifacts(artifact_root(), nodeid, capture, longrepr)
    _artifact_dirs_written.append(out_dir)
    written = ["traceback.txt", "console.log", "meta.txt"]
    if capture.html is not None:
        written.append("page.html")
    if capture.screenshot_png is not None:
        written.append("screenshot.png")
    report.sections.append(("e2e failure artifacts", "\n".join([str(out_dir), *written])))


def _capture_failure_artifacts(item: pytest.Item, report: pytest.TestReport, nodeid: str) -> bool:
    """Locate the browser fixture(s) a failing test used and write artifacts for each.

    Order of precedence: pw_page (one page), then pw_contexts (the test
    built its own contexts through the pool, so every open page of every
    context is captured, one directory per page, suffixed [page<n>]), then
    the Selenium drivers. A test that creates contexts straight from
    pw_browser and closes them in its own finally block is invisible here:
    that finally runs inside the call phase, before this hook, so the pages
    are gone by the time it fires. Use pw_contexts instead. The Selenium
    lookup order is arbitrary but safe: no e2e test requests more than one
    of those three fixtures. `nodeid` names the directory (the report's own
    nodeid for a call failure, the `setup-` one for a setup failure).
    Returns whether anything was written.
    """
    funcargs = getattr(item, "funcargs", {})

    pw_page = funcargs.get("pw_page")
    if pw_page is not None:
        _write_and_annotate(report, nodeid, _capture_playwright(pw_page))
        return True

    pool = funcargs.get("pw_contexts")
    if pool is not None:
        pages = [page for context in pool.contexts for page in context.pages]
        for index, page in enumerate(pages, start=1):
            _write_and_annotate(report, f"{nodeid}[page{index}]", _capture_playwright(page))
        return bool(pages)

    for fixture_name in ("browser", "logged_in_browser", "admin_browser"):
        driver = funcargs.get(fixture_name)
        if driver is not None:
            _write_and_annotate(report, nodeid, _capture_selenium(driver))
            return True
    return False


SETUP_ARTIFACT_PREFIX = "setup-"
NO_BROWSER_NOTE = (
    "no page or driver was registered or resolved for this test (none existed yet, "
    "or pytest re-raised a cached module-scoped fixture error without resolving "
    "the fixture again)"
)
_CAPTURERS = {"playwright": _capture_playwright, "selenium": _capture_selenium}
_KIND_LABELS = {"playwright": "page", "selenium": "driver"}


def _capture_setup_failure_artifacts(item: pytest.Item, report: pytest.TestReport) -> None:
    """Write artifacts for a test whose SETUP phase failed (issue #1266).

    The directory is the report's nodeid with a `setup-` prefix, so a setup
    failure never overwrites or is mistaken for a call failure's directory.
    Lookup order: every page or driver registered in _setup_browsers during
    this test (one directory, or with more than one object a [page<n>] or
    [driver<n>] suffix each); else what the test's already-resolved fixtures
    hold (item.funcargs, the call-phase lookup: `pw_page`, every open page of
    `pw_contexts`, or a Selenium driver, which is how a module-scoped driver
    an EARLIER test created is found when this test's setup resolved it
    before another fixture raised); else traceback.txt, an empty
    console.log, and a meta.txt whose last line is NO_BROWSER_NOTE.
    """
    nodeid = f"{SETUP_ARTIFACT_PREFIX}{report.nodeid}"
    targets = list(_setup_browsers)
    if targets:
        for index, (kind, browser) in enumerate(targets, start=1):
            suffix = f"[{_KIND_LABELS[kind]}{index}]" if len(targets) > 1 else ""
            _write_and_annotate(report, nodeid + suffix, _CAPTURERS[kind](browser))
        return
    if _capture_failure_artifacts(item, report, nodeid):
        return
    _write_and_annotate(report, nodeid, FailureCapture(errors=[NO_BROWSER_NOTE]))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """Capture browser state to disk when a test fails in its setup or call phase.

    A CALL failure writes under the sanitized nodeid; a SETUP failure (a
    fixture that raised, the login helpers' timeouts above all, issue #1266)
    writes under the same name prefixed `setup-`, see
    _capture_setup_failure_artifacts. Nothing is written for a passing
    phase, a skip, or a teardown failure. After every phase, whatever the
    outcome, _setup_browsers is emptied in a `finally`, so a page or driver
    registered for one test is never captured for another.

    Every browser interaction is wrapped in FailureCapture's helpers, and
    the whole capture-and-write step sits under one `except Exception`, so a
    capture failure never masks the original test failure or turns it into
    an error. New-style `wrapper=True` (pytest 8+) rather than the old
    `hookwrapper=True`: with the old style an escaping BaseException (Ctrl-C
    mid-screenshot) surfaced as a pluggy teardown warning, which
    `filterwarnings = ["error"]` turned into an INTERNALERROR that destroyed
    the whole session's results; with the new style a KeyboardInterrupt
    propagates as an ordinary interrupt.
    """
    try:
        report = yield

        if report.failed and report.when in ("setup", "call"):
            try:
                if report.when == "setup":
                    _capture_setup_failure_artifacts(item, report)
                else:
                    _capture_failure_artifacts(item, report, report.nodeid)
            except Exception as exc:
                report.sections.append(
                    ("e2e failure artifacts", f"failed to write artifacts: {exc}")
                )

        return report
    finally:
        _setup_browsers.clear()


def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    """Record which collected items carry @pytest.mark.seeded_skip_ok.

    Runs regardless of HERD_E2E_REQUIRE_NO_SKIP; it only populates a lookup
    table that pytest_runtest_logreport consults, so it is cheap and inert
    when the gate itself is off.
    """
    for item in items:
        marker = item.get_closest_marker("seeded_skip_ok")
        if marker is None:
            continue
        reason = marker.args[0] if marker.args else marker.kwargs.get("reason", "")
        _exempt_reasons[item.nodeid] = str(reason)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Collect every skipped test, including setup-phase skips.

    A test skipped by a fixture (most of this gate's cases: transient_reservation,
    pw_two_devices_with_ports, _pw_create_reserved_topology) reports skipped at
    "setup"; a test that calls pytest.skip() itself reports at "call". Only one
    of the two phases is ever skipped for a given test, so no dedup is needed.
    A node id recorded in _exempt_reasons (seeded_skip_ok) routes to the
    exempt list instead of the failing one.
    """
    if not (report.skipped and report.when in ("setup", "call")):
        return
    entry = (report.nodeid, _skip_reason(report))
    if report.nodeid in _exempt_reasons:
        _exempt_reports.append(entry)
    else:
        _skip_reports.append(entry)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the whole run if HERD_E2E_REQUIRE_NO_SKIP=1 and anything non-exempt skipped.

    Inert (a no-op) without the env var, so a plain `make test-e2e` run is
    unaffected. seeded_skip_ok exemptions never fail the run and are always
    printed when present; the failing block is printed only when at least
    one non-exempt skip occurred, so an all-exempt run doesn't show a
    "0 test(s) skipped" header with nothing under it.
    """
    if os.environ.get(HERD_E2E_REQUIRE_NO_SKIP) != "1":
        _print_artifact_block()
        return
    output = format_sessionfinish_report(_skip_reports, _exempt_reports)
    if not output:
        _print_artifact_block()
        return
    print(output)
    if _skip_reports:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    _print_artifact_block()


def _print_artifact_block() -> None:
    """Print the failure-artifact summary if anything was written this session.

    Factored out so pytest_sessionfinish's original skip-gate control flow
    (its two early returns) stays intact; this is called from every exit
    path of that function instead of the skip-gate logic being restructured
    around it.
    """
    if _artifact_dirs_written:
        print("\n" + format_artifact_block(_artifact_dirs_written) + "\n")


def _make_chrome_options():
    options = Options()
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    # Keep the browser console log so a failure's console.log has entries (#1266).
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    return options


def _wait_for_selenium(url, retries=12, delay=5):
    """Wait for the Selenium Hub to be reachable."""
    status_url = url.replace("/wd/hub", "/wd/hub/status")
    for i in range(retries):
        try:
            resp = urllib.request.urlopen(status_url, timeout=5)
            if resp.status == 200:
                return
        except (urllib.error.URLError, OSError):
            pass
        if i < retries - 1:
            time.sleep(delay)
    raise RuntimeError(f"Selenium Hub not reachable at {status_url} after {retries} attempts")


AUTHOR_CREDIT_TEXT = "Designed and built by Lane Nelms"
AUTHOR_LINKEDIN_URL = "https://www.linkedin.com/in/lane-nelms/"
_AUTHOR_CREDIT_SELECTOR = "[data-testid='author-credit']"

# The card's bottom and the credit footer's top, from the footer's previous
# sibling (the card it follows), and the page's scroll and client widths.
_AUTHOR_CREDIT_LAYOUT_JS = (
    f"const f = document.querySelector({json.dumps(_AUTHOR_CREDIT_SELECTOR)}).closest('footer');"
    "const card = f.previousElementSibling.getBoundingClientRect();"
    "return [card.bottom, f.getBoundingClientRect().top,"
    " document.documentElement.scrollWidth, document.documentElement.clientWidth];"
)


def assert_author_credit_under_card(driver, wait_seconds=15):
    """On a page the driver has open, assert the author credit (AuthorCredit)
    renders under the page's card, clear of it, with no sideways scroll, and
    links to the author's LinkedIn profile in a new tab without an opener or
    referrer. jsdom has no layout, so the placement is proven here only."""
    link = WebDriverWait(driver, wait_seconds).until(
        EC.visibility_of_element_located((By.CSS_SELECTOR, f"{_AUTHOR_CREDIT_SELECTOR} a"))
    )
    credit = driver.find_element(By.CSS_SELECTOR, _AUTHOR_CREDIT_SELECTOR)
    assert " ".join(credit.text.split()) == AUTHOR_CREDIT_TEXT
    assert link.get_attribute("href") == AUTHOR_LINKEDIN_URL
    assert link.get_attribute("target") == "_blank"
    assert link.get_attribute("rel") == "noopener noreferrer"
    card_bottom, footer_top, scroll_width, client_width = driver.execute_script(
        _AUTHOR_CREDIT_LAYOUT_JS
    )
    assert footer_top >= card_bottom, (
        f"the author credit overlaps its card: footer top {footer_top}, card bottom {card_bottom}"
    )
    assert scroll_width <= client_width, (
        f"the page scrolls sideways: scroll width {scroll_width}, client width {client_width}"
    )


LOGIN_FORM_TIMEOUT_MESSAGE = "the login form (#login-email) did not render"

# The HTTP status of every `POST /api/auth/login` the page has an answer for,
# from the Resource Timing buffer (`responseStatus`, Chrome 109 and later).
# A request still in flight has no entry, so an empty list means no login
# response arrived. Plain `function` expressions, not arrow functions, so the
# source keeps to the repository's no-arrow style rule.
_LOGIN_STATUSES_JS = (
    "return performance.getEntriesByType('resource')"
    ".filter(function (e) { return e.name.split('?')[0].endsWith('/api/auth/login'); })"
    ".map(function (e) { return e.responseStatus; });"
)


def _do_login(driver, url, email, password):
    """Navigate to the login page, sign in, and wait for the URL to reach /topology.

    The login page navigates to /topology only after `POST /api/auth/login`
    answered 2xx (LoginPage.tsx), so the final wait is on the URL change,
    not on an element of the next page. Selenium cannot wait on the POST
    itself the way pw_login does, so when the URL wait times out the
    TimeoutException names where the page is and the status of every login
    response the page received (issue #1266); see
    _raise_selenium_login_timeout. `password` is rebound as a _Secret at
    entry, so this frame never prints it even when a caller passes a plain str.
    """
    password = _Secret(password)
    driver.get(f"{url}/login")
    wait = WebDriverWait(driver, WAIT_TIMEOUT)

    email_input = wait.until(
        EC.presence_of_element_located((By.ID, "login-email")), LOGIN_FORM_TIMEOUT_MESSAGE
    )
    password_input = driver.find_element(By.ID, "login-password")

    email_input.clear()
    email_input.send_keys(email)
    password_input.clear()
    password_input.send_keys(password)

    submit = driver.find_element(By.CSS_SELECTOR, "button[type='submit']")
    submit.click()

    try:
        wait.until(EC.url_contains("/topology"))
        return
    except TimeoutException:
        pass
    _raise_selenium_login_timeout(driver)


def _raise_selenium_login_timeout(driver) -> None:
    """Raise the post-login TimeoutException with what the page shows (issue #1266).

    A separate function, raising outside any `except` block, on purpose:
    pytest prints the arguments of the first and last traceback frames
    under its default `--tb=auto` (and of every frame under `--tb=long`),
    so the frame that raises must not be one that holds the password, and
    no chained exception may carry _do_login's frame as the first frame of
    its own traceback. Each probe is best-effort: a browser that no longer
    answers turns into "(unavailable: <class name>)" in the message.
    """
    try:
        where = driver.current_url
    except Exception as exc:
        where = f"(unavailable: {type(exc).__name__})"
    try:
        statuses = driver.execute_script(_LOGIN_STATUSES_JS)
    except Exception as exc:
        statuses = f"(unavailable: {type(exc).__name__})"
    if statuses == []:
        statuses = "none"
    raise TimeoutException(
        f"login did not reach /topology within {WAIT_TIMEOUT}s; the page is at {where}; "
        f"POST /api/auth/login statuses the page received: {statuses}"
    )


def _get_jwt_from_browser(driver):
    """Extract the current access token from the browser's localStorage.

    HERD stores the access token under the key `access_token`; refresh under
    `refresh_token`. Returns None if not logged in.
    """
    return driver.execute_script("return window.localStorage.getItem('access_token');")


def api_request(driver, method, path, **kwargs):
    """Make an authenticated HERD API request from the pytest process.

    Uses the host-side HERD URL (not the Selenium-visible one). Pulls the JWT
    from the browser's localStorage so the call runs as whichever user the
    browser is logged in as.

    Raises on non-2xx unless `allow_errors=True` is passed.
    """
    allow_errors = kwargs.pop("allow_errors", False)
    token = _get_jwt_from_browser(driver)
    headers = kwargs.pop("headers", {}) or {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{HOST_BASE_URL}/api{path}"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.request(method, url, headers=headers, **kwargs)
    if not allow_errors:
        resp.raise_for_status()
    return resp


def driver_tarball() -> bytes:
    """A minimal no-op Management driver, enough to back a device template.

    Shared by every test module that only needs a template's driver_id
    requirement satisfied, not real device behavior: the produced package
    never provisions anything (its Driver class has no methods), so it is
    cabling/validate-safe only. Was duplicated byte-for-byte across
    test_tier2_playwright.py, test_topology_validator.py, and
    test_connections_bulk_playwright.py before being hoisted here (#670
    review).
    """
    body = b"class Driver:\n    pass\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def log_cleanup_failure(resource: str, resource_id: str, resp) -> None:
    """Print a non-2xx cleanup response instead of letting allow_errors=True hide it.

    Best-effort cleanup (allow_errors=True) must never mask the test's real
    failure by raising during teardown, but silently swallowing a non-2xx
    DELETE (a 409 from another service's reverse-reference guard, a 503 from
    a dependency being unreachable, ...) leaves the resource on the shared
    stack with no trace. This keeps the best-effort semantics and makes the
    leak visible in the run's output instead. `resp` need only expose
    `.status_code` and `.text`, so this serves both the httpx responses
    api_request/pw_api return and any requests-shaped equivalent. Was
    duplicated byte-for-byte across test_topology_validator.py and
    test_connections_bulk_playwright.py before being hoisted here (#670
    review).
    """
    if resp.status_code // 100 != 2:
        print(f"cleanup left {resource} {resource_id} behind: {resp.status_code} {resp.text}")


@pytest.fixture(scope="session")
def pw_browser():
    """Playwright Chromium (headless), shared across the session.

    Plain playwright sync API rather than the pytest-playwright plugin: the
    plugin's `browser` fixture chain is shadowed by this conftest's Selenium
    `browser` fixture (a local conftest fixture overrides same-named plugin
    fixtures for everything under tests/e2e/), so the plugin's page/context
    fixtures would receive a Selenium WebDriver and crash. The pw_ prefix
    keeps the two stacks side by side. Playwright runs in the pytest process
    on the HOST, so its tests target HOST_BASE_URL, not the in-Docker
    BASE_URL the Selenium container uses.
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


def _register_console_listeners(page) -> None:
    log: list[str] = []
    _pw_console_log[id(page)] = log
    page.on("console", lambda msg: log.append(f"[{msg.type}] {msg.text}"))
    page.on("pageerror", lambda exc: log.append(f"[pageerror] {exc}"))


class _ContextPool:
    """Contexts a test opened through pw_contexts, closed at fixture teardown.

    Teardown runs after pytest_runtest_makereport for the call phase, which
    is the whole point: pages are still open when the failure-artifact hook
    looks for them. Every page opened in a pooled context gets the same
    console/pageerror listeners as pw_page.
    """

    def __init__(self, browser):
        self._browser = browser
        self.contexts = []

    def new(self, **kwargs):
        context = self._browser.new_context(**kwargs)
        context.on("page", _register_console_listeners)
        self.contexts.append(context)
        return context

    def close_all(self) -> None:
        for context in self.contexts:
            for page in context.pages:
                _pw_console_log.pop(id(page), None)
            context.close()
        self.contexts.clear()


@pytest.fixture
def pw_contexts(pw_browser):
    """Factory for tests that need more than one browser context (two sessions).

    `pool.new(ignore_https_errors=True)` returns a BrowserContext; all of
    them are closed at teardown, so the test must NOT close them itself,
    or the failure-artifact hook finds nothing to capture.
    """
    pool = _ContextPool(pw_browser)
    try:
        yield pool
    finally:
        pool.close_all()


@pytest.fixture
def pw_page(pw_browser):
    """Fresh Playwright context and page per test, trusting the dev TLS cert.

    Registers console/pageerror listeners into the module-level
    _pw_console_log dict, keyed by id(page), so pytest_runtest_makereport can
    attach the browser console transcript to a failure's artifacts; the
    entry is popped on teardown so nothing leaks across tests. The page is
    also registered with register_setup_browser, so a fixture that logs in
    on it and raises during setup still leaves its artifacts (issue #1266):
    this teardown runs after the setup report, so the page is still open
    when the hook captures it.
    """
    context = pw_browser.new_context(ignore_https_errors=True)
    page = context.new_page()
    try:
        register_setup_browser("playwright", page)
        _register_console_listeners(page)
        yield page
    finally:
        _pw_console_log.pop(id(page), None)
        context.close()


@contextmanager
def pw_tracked_page(context):
    """A new page in an existing `context`, with pw_page's bookkeeping (issue #1303).

    For a module that keeps ONE signed-in context for many tests (the smoke
    pass signs in once, not once per page, because of the shared login
    allowance, IAM-LOGIN-7): the page gets the console and pageerror
    listeners and is registered for the setup-failure artifacts, as pw_page's
    is; on exit its console entry is dropped and the page, not the context,
    is closed. A fixture that yields from inside this block keeps the page
    open until its own teardown, which runs after the failure-artifact hook,
    so a failing test's page is still there to capture. The hook finds a call
    failure's page only under the fixture name `pw_page`, so such a fixture
    must be named that.
    """
    page = context.new_page()
    try:
        register_setup_browser("playwright", page)
        _register_console_listeners(page)
        yield page
    finally:
        _pw_console_log.pop(id(page), None)
        page.close()


# The address the OIDC test provider (infra/oidc-test) publishes on, which the
# Makefile's _gate-oidc-stack-tests passes: the gateway bind address, or
# 127.0.0.1 when that is unset or 0.0.0.0.
OIDC_TEST_HOST_ENV = "HERD_TEST_OIDC_HOST"
OIDC_TEST_HOST = os.environ.get(OIDC_TEST_HOST_ENV, "127.0.0.1")


@pytest.fixture(scope="session")
def pw_oidc_browser(pw_browser):
    """A second headless Chromium that resolves the OIDC lab's issuer host (ADR 0016 D12).

    The issuer is http://oidc-test:5556/dex for every client, the gate's auth
    container included, so the browser must reach the same name: the Chromium
    switch `--host-resolver-rules=MAP oidc-test <OIDC_TEST_HOST>` maps it to the
    address the lab publishes on, and the URL, the Host header, and every
    redirect still name `oidc-test`. A DEDICATED browser so the shared
    pw_browser stays untouched: it is launched from pw_browser's own
    BrowserType (one Playwright driver per session; a second sync_playwright()
    inside the same session is not supported), and closed at session end.
    """
    browser = pw_browser.browser_type.launch(
        args=[f"--host-resolver-rules=MAP oidc-test {OIDC_TEST_HOST}"]
    )
    yield browser
    browser.close()


@pytest.fixture
def pw_oidc_page(pw_oidc_browser):
    """pw_page's shape on pw_oidc_browser: a fresh context trusting the dev TLS
    certificate, console listeners, and the setup-failure registry."""
    context = pw_oidc_browser.new_context(ignore_https_errors=True)
    page = context.new_page()
    try:
        register_setup_browser("playwright", page)
        _register_console_listeners(page)
        yield page
    finally:
        _pw_console_log.pop(id(page), None)
        context.close()


def pw_login(page, email: str = ADMIN_EMAIL, password: str = ADMIN_PASSWORD) -> None:
    """Log in through the main app UI (Playwright), waiting for the post-login redirect.

    Shared by the Playwright test modules under issue #388 (groups, connections,
    templates, roles). Uses the same #login-email/#login-password/submit ids as
    the Selenium `_do_login` above so both stacks exercise the identical login
    form; kept as a plain function (not a fixture) since each test needs to
    choose its own pw_page and, for the roles test, log in as a specific user.

    Anchored on the login action's own response (the #1169 rule, issue
    #1266): the click sits INSIDE `page.expect_response` on `POST
    /api/auth/login`, so the listener exists before the request leaves. A
    login that never answers fails in expect_response; a non-200 fails at
    once with an AssertionError naming the status and the response body
    (the password redacted); only a 200 goes on to wait for /topology, with
    `wait_until="commit"`, because the login page moves there with a
    client-side navigate and no document load belongs to the login. A 200's
    body carries the tokens and is never read. No current caller expects a
    login to fail; a test that does should submit the form itself and
    assert on the response, not call this helper. `password` is rebound as a
    _Secret at entry, so this frame never prints it even when a caller passes
    a plain str.
    """
    password = _Secret(password)
    page.goto(f"{HOST_BASE_URL}/login")
    page.fill("#login-email", email)
    page.fill("#login-password", password)
    with page.expect_response(pw_is_login_post) as info:
        page.click("button[type='submit']")
    response = info.value
    if response.status != 200:
        _fail_login(response.status, _redacted_login_body(response, password))
    page.wait_for_url("**/topology**", wait_until="commit")


# Issue #1420: what the login page must never insert before GET
# /api/auth/login-options has confirmed it (the password form's fields and the
# Register link). Read by pw_watch_login_page.
_LOGIN_FORM_SELECTOR = "#login-email, #login-password, a[href='/register']"
_LOGIN_FORM_WATCH_JS = (
    "(() => {"
    "  window.__herdLoginFormInserted = false;"
    f"  const selector = {json.dumps(_LOGIN_FORM_SELECTOR)};"
    "  new MutationObserver((records) => {"
    "    for (const record of records) {"
    "      for (const node of record.addedNodes) {"
    "        if (node.nodeType === 1 && (node.matches(selector) || node.querySelector(selector))) {"
    "          window.__herdLoginFormInserted = true;"
    "        }"
    "      }"
    "    }"
    "  }).observe(document, { childList: true, subtree: true });"
    "})();"
)
_LOGIN_FORM_READ_JS = (
    "() => new Promise((resolve) =>"
    "  setTimeout(() => resolve(window.__herdLoginFormInserted === true), 0))"
)


def pw_watch_login_page(page) -> None:
    """Record, from the first byte of every document `page` loads, whether the
    password form or the Register link is EVER inserted, even when a later
    render removes it (issue #1420). Call before `page.goto`; read the record
    with pw_login_form_was_inserted. A MutationObserver installed by an init
    script sees every insertion, so a flash between two auto-waits is caught,
    which `to_have_count(0)` after the page settled cannot see."""
    page.add_init_script(_LOGIN_FORM_WATCH_JS)


def pw_login_form_was_inserted(page) -> bool:
    """True when the current document inserted the password form or the
    Register link at any point since it loaded (see pw_watch_login_page)."""
    # Read on a later task, so the observer has had every queued record.
    return bool(page.evaluate(_LOGIN_FORM_READ_JS))


def pw_is_login_post(response) -> bool:
    """True for the response to `POST /api/auth/login` (the query string ignored)."""
    return response.request.method == "POST" and response.url.split("?", 1)[0].endswith(
        "/api/auth/login"
    )


def _redacted_login_body(response, password: str) -> str:
    """A non-200 login response's body with the password replaced by `[redacted]`.

    FastAPI's 422 echoes the offending request input, which can be the
    password or the whole body, so the raw password and both of its JSON
    forms are replaced: ASCII-escaped, and escaped with ensure_ascii=False
    (how FastAPI serializes, which differs for a non-ASCII password that also
    holds a quote, a backslash, or a control character). Called only for a
    non-200.
    """
    try:
        body = response.text()
    except Exception as exc:
        return f"(body unavailable: {type(exc).__name__})"
    forms = (
        password,
        json.dumps(password)[1:-1],
        json.dumps(password, ensure_ascii=False)[1:-1],
    )
    for form in forms:
        if form:
            body = body.replace(form, REDACTED)
    return body


def _fail_login(status: int, body: str) -> None:
    """Raise the non-200 login failure.

    Its own frame on purpose: pytest prints the arguments of the last
    traceback frame under `--tb=auto`, and this one holds no password.
    """
    raise AssertionError(f"POST /api/auth/login answered {status}, expected 200: {body}")


def pw_token(page) -> str | None:
    """The current access token from the browser's localStorage (Playwright)."""
    return page.evaluate("() => window.localStorage.getItem('access_token')")


def pw_api(page, method, path, **kwargs):
    """Authenticated host-side HERD API request, using the browser's own JWT (Playwright).

    Shared by every Playwright module that needs host-side API calls under
    the browser's own session (issue #517 review item 10 moved this out of
    test_connections_playwright.py, the original single owner, so
    test_wiring_dialog_playwright.py does not duplicate it).
    """
    allow_errors = kwargs.pop("allow_errors", False)
    token = pw_token(page)
    headers = kwargs.pop("headers", {}) or {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{HOST_BASE_URL}/api{path}"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.request(method, url, headers=headers, **kwargs)
    if not allow_errors:
        resp.raise_for_status()
    return resp


_WHOLE_FILTER = object()


def pw_prefs_patch_carries(response, page_key: str, expected, key=_WHOLE_FILTER) -> bool:
    """True for a preferences PATCH whose parsed body saves exactly `expected` (issue #1070).

    Compares `saved_filters[page_key]` (or, with `key`, that one key of it) by
    equality on the parsed JSON body, never by a substring of the raw body: a
    substring test matched an earlier PATCH whose search merely started with the
    awaited value, so the real PATCH landed after the test's restore and leaked
    the search into every later test. A test that changes a saved filter through
    the UI waits on this for its final value before it restores the baseline.
    """
    request = response.request
    if request.method != "PATCH" or "/user-profile/preferences" not in response.url:
        return False
    try:
        body = json.loads(request.post_data or "{}")
    except ValueError:
        return False
    saved = (body.get("saved_filters") or {}).get(page_key)
    if key is _WHOLE_FILTER:
        return saved == expected
    return isinstance(saved, dict) and saved.get(key) == expected


# The page's own preferences calls (GET and PATCH /api/user-profile/preferences).
PREFERENCES_ROUTE = "**/api/user-profile/preferences**"


def pw_refuse_preference_write(route) -> None:
    """Route handler: the page may read the user's preferences, never write them."""
    if route.request.method == "GET":
        route.continue_()
    else:
        route.abort()


def pw_refuse_preference_writes(page) -> None:
    """Refuse every preference write `page` sends from now until its context closes.

    The pages save a changed search, filter, sort, or page size as a debounced
    PATCH (a typed search waits 300 ms, then the store waits 200 ms more), so a
    write can leave the page after the test's last line. Nothing removes this
    route: a test that unrouted it in its `finally` let such a late write save
    its typed search for the shared admin, and the Selenium Inventory tests that
    ran later met a filtered empty list (nightly runs 48197259884 and
    48219229231). Once the context is closing, Playwright stalls an intercepted
    request instead of handing it to the handler, so a write sent then never
    leaves either.

    Two uses: from the start of a test whose UI actions must persist nothing,
    and as the first step of a `finally` (or fixture teardown) that restores a
    preference baseline through the API, so the restore follows every write the
    page can still send. A write already on the wire when the route is added
    can still land, at most one network round trip later; that window is
    accepted. A closed page sends nothing, so on one this returns without
    routing, and the restore that follows it in a `finally` still runs. So does
    a page whose `route` raises Playwright's `Error` (a crashed target): this
    prints one line and returns.
    `tests/unit/test_e2e_preference_writes.py` keeps both uses in place.
    """
    from playwright.sync_api import Error as PlaywrightError

    if page.is_closed():
        return
    try:
        page.route(PREFERENCES_ROUTE, pw_refuse_preference_write)
    except PlaywrightError as exc:
        first_line = (str(exc).splitlines() or [""])[0]
        print(f"preference writes not refused: page.route raised {first_line}")


# A point clear of the bottom-centre toast stack (issue #942): a toast is
# centred and far narrower than any e2e viewport (a success toast at most 350 px,
# the fork save custom toast about 450 px), so the left edge is never over one.
PW_OFF_TOASTER = (5, 400)


def pw_click_for_response(page, target, method, url_end, *, status=200, timeout=15_000):
    """Click `target` and return the response THIS click caused (issue #1169).

    The ordering anchor for an API read-back after a UI mutation. A wait that
    orders a read-back must be something only the action under test can
    produce. A toast is not that when an earlier action already put the same
    text on screen (a custom toast stays 4 s, a success toast 2 s): the wait
    returns at once on the stale toast and the read-back races the request
    still in flight. The request's own response is: the server commits before
    it answers, so a read-back that starts after this returns sees the write.

    The click sits INSIDE expect_response, so the listener is registered before
    the request can leave; a response that arrives before the caller's next
    line is still caught. `target` is waited on until enabled first, so a
    control that is still loading does not spend the response timeout. That
    timeout still covers more than the request: the click's own actionability
    wait, and anything the page does between the click and the request (in the
    fork editor, a Commit that adds devices sends a device-set PATCH ahead of
    the save POST, TopologyEditorPage.tsx handleCommitToReservation). Matches
    on the request method and on the URL without its query string ending in
    `url_end`. Fails with the response body when the status is not `status`.

    It returns the FIRST response the predicate matches. The main axios client
    replays a request once after a 401 and a token refresh
    (frontend/src/api/client.ts), so a test that outlives its access token
    (30 minutes; pw_page gives each test a fresh browser context and every
    current caller signs in at its start, so none does) would capture the 401 and
    fail the status assertion here although the replay succeeds. Such a test
    should not use this helper as is: it writes its own expect_response whose
    predicate also requires `r.status != 401`, so the replay's response is the
    one captured.
    """
    from playwright.sync_api import expect

    expect(target).to_be_enabled(timeout=timeout)
    with page.expect_response(
        lambda r: r.request.method == method and r.url.split("?", 1)[0].endswith(url_end),
        timeout=timeout,
    ) as info:
        target.click()
    response = info.value
    assert response.status == status, (
        f"{method} {url_end} answered {response.status}, expected {status}: {response.text()}"
    )
    return response


def pw_toast_gone(page, text, *, timeout=10_000):
    """Wait until no toast with exactly `text` is left in the page (issue #1169).

    Call this before repeating an action whose toast text is the same as the
    earlier one's, so the next toast assertion can only be satisfied by the
    new toast and never matches two elements (a strict mode violation). The
    pointer is parked off the toaster first, because react-hot-toast pauses a
    toast's timer while the pointer is over it. Count zero, not hidden: a
    dismissed toast stays in the DOM for its exit animation. The match is the
    whole page on purpose: if anything else carries the same exact text this
    times out loudly instead of passing without having waited for the toast.
    """
    from playwright.sync_api import expect

    page.mouse.move(*PW_OFF_TOASTER)
    expect(page.get_by_text(text, exact=True)).to_have_count(0, timeout=timeout)


def pw_two_devices_with_ports(page, min_ports: int = 1):
    """Find two distinct seeded devices, of the SAME topology_type, that each
    have at least min_ports ports.

    Scans devices via the inventory API (the same data ConnectionsPage's
    device search and the wiring dialog both hit) until two qualifying
    devices are found, capped so a slow or empty inventory skips rather than
    hangs. Must be called after login: it needs the browser's JWT to call the
    API. Returns ((device_a, ports_a), (device_b, ports_b)); a caller that
    only needs one port per device (min_ports=1, the default) indexes
    ports_a[0]/ports_b[0].

    Matching topology_type is required (issue #517 review round 3 item
    12.10): TopologyEditorPage's isValidConnection refuses to even open the
    wiring surface for a PHYSICAL-to-CLOUD draw ("topology types must
    match"), so a mismatched pair would make any test built on this helper
    fail before it reached the behavior under test.
    """
    devices = pw_api(page, "GET", "/inventory/devices", params={"skip": 0, "limit": 100}).json()[
        "items"
    ]
    by_type: dict[str, list] = {}
    for d in devices:
        ports = pw_api(page, "GET", f"/inventory/devices/{d['id']}/ports").json()
        if len(ports) < min_ports:
            continue
        bucket = by_type.setdefault(d["topology_type"], [])
        bucket.append((d, ports))
        if len(bucket) >= 2:
            return bucket[0], bucket[1]
    pytest.skip(
        f"fewer than two seeded devices of the same topology_type with at least "
        f"{min_ports} port(s) available"
    )


@pytest.fixture(scope="session", autouse=True)
def _ensure_config_seeded():
    """Seed the config service so LoginPage isn't gated on the setup wizard.

    The LoginPage disables its inputs when `/api/config/status` returns
    `configured: false`, which is the case on a fresh volume even when `.env`
    already drives the backend. We POST directly to the config service's
    /login + /settings endpoints to materialize config.json; no /apply is
    needed since the stack is already running with the right env values.

    The seeded values are read from the test process env (populated from the
    repo-root .env above) so they match what the stack is running with: a
    config-UI save outranks the environment at runtime, so seeding hardcoded
    defaults would poison a stack whose .env differs.
    """
    with httpx.Client(base_url=HOST_BASE_URL, verify=False, timeout=15.0) as client:
        try:
            status_resp = client.get("/api/config/status")
            if status_resp.status_code == 200 and status_resp.json().get("configured"):
                return
            login_resp = client.post(
                "/api/config/login",
                json={"password": os.environ.get("CONFIG_ADMIN_PASSWORD") or "admin123!"},
            )
            if login_resp.status_code != 200:
                return
            token = login_resp.json()["token"]
            headers = {"Authorization": f"Bearer {token}"}
            # The database credentials are not config settings (issue #1755).
            values = {
                "AUTH_SECRET_KEY": os.environ.get(
                    "AUTH_SECRET_KEY", "change-me-in-production-use-a-long-random-string"
                ),
                "INTERNAL_API_TOKEN": os.environ.get(
                    "INTERNAL_API_TOKEN", "change-me-internal-token"
                ),
            }
            client.put(
                "/api/config/settings",
                json={"values": values},
                headers=headers,
            )
        except httpx.HTTPError:
            # Don't block E2E if config service is unreachable; tests will
            # surface the real issue.
            pass


@pytest.fixture(scope="session")
def base_url():
    return BASE_URL


@pytest.fixture(scope="session")
def host_base_url():
    return HOST_BASE_URL


def _open_selenium_driver(request, base_url, credentials=None):
    """Start a remote Chrome session whose quit() cannot be skipped (issue #1266).

    The quit is registered with `request.addfinalizer` BEFORE anything that
    can raise after the session exists (implicitly_wait, the login). pytest
    runs a fixture's finalizers at the end of its scope even when the
    fixture raised after adding them, so a login that times out in a
    module-scoped fixture no longer leaks one of the `standalone-chrome`
    container's three sessions; the old `yield driver` then `driver.quit()`
    shape skipped the quit whenever the login raised before the yield.
    The quit waits for the module's end rather than running at once, so the
    driver is still open when the setup-failure artifact hook captures it
    (the driver is also registered with register_setup_browser). pytest
    caches a module-scoped fixture's error and raises it again for every
    later test of the module that requests the fixture, without running the
    fixture again, so the held session is never asked for twice.
    `credentials` is an (email, password) pair to sign in with, or None for
    a driver that stays signed out; its password is rebound as a _Secret at
    entry so this frame never prints it.
    """
    if credentials is not None:
        credentials = (credentials[0], _Secret(credentials[1]))
    _wait_for_selenium(SELENIUM_HUB)
    driver = webdriver.Remote(command_executor=SELENIUM_HUB, options=_make_chrome_options())
    request.addfinalizer(driver.quit)
    register_setup_browser("selenium", driver)
    driver.implicitly_wait(5)
    if credentials is not None:
        email, password = credentials
        _do_login(driver, base_url, email, password)
    return driver


@pytest.fixture(scope="module")
def browser(request, base_url):
    """Module-scoped remote Chrome WebDriver (not logged in)."""
    return _open_selenium_driver(request, base_url)


@pytest.fixture(scope="module")
def logged_in_browser(request, base_url):
    """Browser logged in as admin (always available, no seed needed)."""
    return _open_selenium_driver(request, base_url, (ADMIN_EMAIL, ADMIN_PASSWORD))


@pytest.fixture(scope="module")
def admin_browser(request, base_url):
    """Browser session logged in as admin."""
    return _open_selenium_driver(request, base_url, (ADMIN_EMAIL, ADMIN_PASSWORD))


@pytest.fixture(scope="session")
def admin_credentials():
    """Return admin email and password."""
    return ADMIN_EMAIL, ADMIN_PASSWORD


@pytest.fixture
def transient_reservation(admin_browser):
    """Create a short reservation via API, yield it, then best-effort cancel it.

    Picks the first available exclusive device. Skips the test if none exist.
    """
    from datetime import datetime, timedelta, timezone

    devices_resp = api_request(
        admin_browser,
        "GET",
        "/inventory/devices?limit=100&dut_only=true",
        allow_errors=True,
    )
    if devices_resp.status_code != 200:
        pytest.skip(f"cannot list devices: {devices_resp.status_code}")

    payload = devices_resp.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    available = [d for d in items if d.get("status") == "AVAILABLE" and d.get("exclusive", True)]
    if not available:
        pytest.skip("no available exclusive devices to reserve")

    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [available[0]["id"]],
        "purpose": "e2e transient reservation",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(minutes=30)).isoformat(),
    }
    create = api_request(admin_browser, "POST", "/reservations/", json=body, allow_errors=True)
    if create.status_code != 201:
        pytest.skip(f"reservation create failed: {create.status_code} {create.text}")
    reservation = create.json()

    yield reservation

    api_request(
        admin_browser,
        "DELETE",
        f"/reservations/{reservation['id']}",
        allow_errors=True,
    )


@pytest.fixture
def transient_driver(admin_browser):
    """Upload a minimal driver package via API, yield its id, delete after test."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        driver_py = b"class Driver:\n    def status(self, *a, **k):\n        return {}\n"
        info = tarfile.TarInfo(name="driver.py")
        info.size = len(driver_py)
        tar.addfile(info, io.BytesIO(driver_py))
    buf.seek(0)

    files = {"file": ("e2e-driver.tar.gz", buf.getvalue(), "application/gzip")}
    data = {
        "name": f"e2e-driver-{int(time.time() * 1000)}",
        "description": "transient e2e driver",
        "connection_type": "Management",
    }
    resp = api_request(
        admin_browser,
        "POST",
        "/inventory/drivers",
        files=files,
        data=data,
        allow_errors=True,
    )
    if resp.status_code != 201:
        pytest.skip(f"driver upload failed: {resp.status_code} {resp.text}")
    driver_pkg = resp.json()

    yield driver_pkg

    api_request(
        admin_browser,
        "DELETE",
        f"/inventory/drivers/{driver_pkg['id']}",
        allow_errors=True,
    )
