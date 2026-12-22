"""The recursion census: a pytest plugin that finds code running near the recursion
limit with the cyclic garbage collector on (issue #2036).

Usage, from a suite's own directory (the way `make recursion-census` runs every
backend suite):

    PYTHONPATH=<repo>/scripts uv run --frozen pytest -p recursion_census -p no:randomly tests/

Why. An automatic collection runs the finalizers of whatever garbage is waiting in the
frame whose bytecode runs when it starts (since Python 3.12, soon after the allocation
that called for it); a few frames under the limit such a finalizer has no frame for its
first call, and the report of that failure can fail a test that found no
defect (docs/specs/TESTING.md, the rule on the cyclic garbage collector near the
recursion limit). The rule is that code a test drives to the limit runs with the
collector off, through `herd_common.collector_off.collector_off()`. This plugin checks
the rule's own predicate at run time, since no reading of a test's text can tell
whether the code it calls recurses (a two-key schema, `{"$ref": "#"}`, does).

What it checks. Through `sys.monitoring` (Python 3.12 or newer) it sees every start of
a Python function and every resume of a generator or coroutine, by a value or by an
exception thrown into it (`throw()`, `close()`, a task's cancellation), in every
thread, in every phase of the run: collection, a test's setup, call, and teardown,
the reporting around those phases, and the session outside any test, from just before
pytest imports the first conftest.py to the end of the `pytest_sessionfinish` hooks.
At each one it compares the number of Python frames on that thread's stack with
`sys.getrecursionlimit()` as it is at that moment, so a test that lowers the limit
is judged against the lowered limit. A moment counts when that function has
at most MARGIN frames left (default 150; the option `--recursion-census-margin N`
changes it) and `gc.isenabled()` is true. It looks only at depth, never at what the
code allocates, so a deep call that makes no object is seen as well as one that
makes many. Each moment is kept under the test, the phase, and the thread it
happened in (by the name the thread has then; threads of one name share an entry),
with the fewest frames left and the function that started or resumed there. A
deep call in a worker thread is charged to the test and phase the main thread is in.

The result. At the end it prints every counted moment, `<test id> [<phase>] thread
<name>: <N> frames left with the collector on, at <function> (<file>:<line>)`, then
the exempt ones, then one line with the margin and the counts. A run with any
counted moment ends with exit status 1 where it would otherwise have ended with 0; a
run that fails for another reason keeps its own status. Exempt moments never change
the status. Moments with the collector off are counted in the last line only.

The exemption. `EXEMPT` below is the whole mechanism: a set of (test file, test
function) pairs. The file is its path relative to the repository root, or its
absolute path when it lies outside the repository; the function is the name it is
defined with, after its class and `::` when it is a method, so every parametrized case
of it is exempt and no other test is. A moment is exempt when it happens while that
test's setup, call, teardown, or the reporting around them runs, in any thread. Today
it names one test, the one that shows the hazard on purpose: with the collector on it
runs a collection at the frame next to the limit.

Its limits:

- It sees Python frames only. Recursion inside C code (the `json` module's encoder
  and decoder, the parser, `repr` of a nested container) counts against other limits
  and makes no Python frame, so a test that is deep only in C is not seen.
- It looks when a function starts or resumes, not between: code that goes on in a deep
  frame after a `collector_off()` block there closed, or after the limit was lowered
  there, and calls no Python function is not seen.
- It sees only the suites it is run over: `make recursion-census` runs the backend
  suites the gate's coverage phase runs, and never the stack suites (integration,
  contract, e2e, load, the NOS lab) or the frontend.
- The live-Postgres suites (`*_live_pg.py`) run under it only when `HERD_TEST_PG_DSN`
  names a database; otherwise they skip and it sees nothing of them. The same holds
  for every other test that skips: auth's live LDAP and OIDC tests without a server
  for them, ai-orchestrator's live vLLM tests without `HERD_VLLM_BASE_URL`.
- A subprocess a test starts is another interpreter, and it is not seen; nor is what
  runs after the session's end (an `atexit` function, a thread still running then).
- Its own callback is a Python call, so under it a recursion reaches the limit a
  frame or so sooner than it would without it; and it makes a suite slower
  (`make recursion-census` reports each suite's time).

Standard library and pytest only, so it runs in every suite's environment. It never
changes the collector, the recursion limit, or the thresholds.
"""

from __future__ import annotations

import gc
import sys
import threading
from pathlib import Path

import pytest

DEFAULT_MARGIN = 150

REPO_ROOT = Path(__file__).resolve().parent.parent

EXEMPT: frozenset[tuple[str, str]] = frozenset(
    {
        (
            "services/common/tests/test_collector_off.py",
            "test_without_it_a_collection_at_the_limit_runs_a_finalizer_with_no_frame",
        ),
    }
)

# Tool ids sys.monitoring leaves free for tools like this one; 0, 1, 2, and 5 are the
# debugger's, coverage's, the profiler's, and the optimizer's by convention.
_TOOL_IDS = (3, 4)
_TOOL_NAME = "recursion-census"

_OUTSIDE = "<session>"


def exemption_key(path: Path, function: str) -> tuple[str, str]:
    """The EXEMPT key of a test: its file relative to the repository root (absolute
    outside it) and the name its function is defined with (`Class::function` for a
    method)."""
    resolved = path.resolve()
    try:
        shown = resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        shown = resolved.as_posix()
    return (shown, function)


class _Census:
    def __init__(self, margin: int) -> None:
        self.margin = margin
        # (test id, phase, exempt) of what the main thread is running now.
        self.where: tuple[str, str, bool] = (_OUTSIDE, "session start", False)
        # (test id, phase, thread name) to [fewest left with the collector on, the
        # function there, exempt]; and the same with the collector off. The name is read
        # at the moment itself: the system gives a dead thread's ident to a later one.
        self.on: dict[tuple[str, str, str], list] = {}
        self.off: dict[tuple[str, str, str], int] = {}
        self.lock = threading.Lock()
        self.tool: int | None = None
        self.exempt_now = False

    # The callback. It runs at every start, resume, and throw (which passes the
    # exception too), so the shallow path is two C calls; it calls no Python function at
    # all (a Python call near the limit could itself be refused), only C functions and
    # attribute reads.
    def seen(self, code, offset, exception=None):
        limit = sys.getrecursionlimit()
        try:
            sys._getframe(max(limit - self.margin, 0))
        except ValueError:
            return
        frame, depth = sys._getframe(1), 0
        while frame is not None:
            frame, depth = frame.f_back, depth + 1
        left = limit - depth
        ident = threading.get_ident()
        test, phase, exempt = self.where
        name = getattr(threading._active.get(ident), "_name", None) or f"thread {ident}"
        key = (test, phase, name)
        with self.lock:
            if gc.isenabled():
                kept = self.on.get(key)
                if kept is None or left < kept[0]:
                    place = f"{code.co_qualname} ({code.co_filename}:{code.co_firstlineno})"
                    self.on[key] = [left, place, exempt]
            else:
                kept_off = self.off.get(key)
                if kept_off is None or left < kept_off:
                    self.off[key] = left

    def start(self) -> None:
        monitoring = sys.monitoring
        for tool in _TOOL_IDS:
            if monitoring.get_tool(tool) is None:
                break
        else:
            raise pytest.UsageError(
                f"recursion census: sys.monitoring tool ids {_TOOL_IDS} are all taken"
            )
        monitoring.use_tool_id(tool, _TOOL_NAME)
        self.tool = tool
        events = 0
        for event in self.events():
            monitoring.register_callback(tool, event, self.seen)
            events |= event
        monitoring.set_events(tool, events)

    @staticmethod
    def events() -> tuple[int, ...]:
        events = sys.monitoring.events
        return (events.PY_START, events.PY_RESUME, events.PY_THROW)

    def stop(self) -> None:
        if self.tool is None:
            return
        monitoring = sys.monitoring
        monitoring.set_events(self.tool, 0)
        for event in self.events():
            monitoring.register_callback(self.tool, event, None)
        monitoring.free_tool_id(self.tool)
        self.tool = None

    def lines(self) -> tuple[list[str], list[str]]:
        counted, exempt = [], []
        with self.lock:
            entries = sorted(self.on.items(), key=lambda item: (item[1][0], item[0][:2]))
        for (test, phase, name), (left, place, is_exempt) in entries:
            line = (
                f"{test} [{phase}] thread {name}: {left} frames left"
                f" with the collector on, at {place}"
            )
            (exempt if is_exempt else counted).append(line)
        return counted, exempt


_KEY = pytest.StashKey[_Census]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--recursion-census-margin",
        type=int,
        default=DEFAULT_MARGIN,
        help="recursion census: count a moment with at most this many frames left "
        f"(default {DEFAULT_MARGIN})",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    # Before pytest_configure: the conftest.py files of the suite's own directories are
    # imported in between, and what they run at import is watched too.
    margin = early_config.known_args_namespace.recursion_census_margin
    if margin < 1:
        raise pytest.UsageError("--recursion-census-margin must be 1 or more")
    if not hasattr(sys, "monitoring"):
        raise pytest.UsageError("the recursion census needs Python 3.12 or newer")
    census = _Census(margin)
    early_config.stash[_KEY] = census
    census.start()


def pytest_collectstart(collector: pytest.Collector) -> None:
    collector.config.stash[_KEY].where = (collector.nodeid or "<root>", "collection", False)


def pytest_collection_finish(session: pytest.Session) -> None:
    session.config.stash[_KEY].where = (_OUTSIDE, "between tests", False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem):
    census = item.config.stash[_KEY]
    function = getattr(item, "originalname", None) or item.name
    classes = [node.name for node in item.listchain() if isinstance(node, pytest.Class)]
    key = exemption_key(item.path, "::".join([*classes, function]))
    census.exempt_now = key in EXEMPT
    census.where = (item.nodeid, "before setup", census.exempt_now)
    try:
        return (yield)
    finally:
        census.where = (_OUTSIDE, "between tests", False)
        census.exempt_now = False


def _phase(item: pytest.Item, phase: str):
    census = item.config.stash[_KEY]
    census.where = (item.nodeid, phase, census.exempt_now)
    try:
        return (yield)
    finally:
        census.where = (item.nodeid, f"after {phase}", census.exempt_now)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item):
    return (yield from _phase(item, "setup"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item: pytest.Item):
    return (yield from _phase(item, "call"))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem):
    return (yield from _phase(item, "teardown"))


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus) -> None:
    census = session.config.stash[_KEY]
    census.stop()
    counted, _ = census.lines()
    if counted and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config: pytest.Config) -> None:
    census = config.stash[_KEY]
    counted, exempt = census.lines()
    write = terminalreporter.write_line
    terminalreporter.section("recursion census")
    if counted:
        write(
            f"{len(counted)} moment(s) within {census.margin} frames of the recursion "
            "limit with the collector on; wrap the call in "
            "herd_common.collector_off.collector_off():"
        )
        for line in counted:
            write(f"  {line}")
    if exempt:
        write("exempt (named in EXEMPT in scripts/recursion_census.py):")
        for line in exempt:
            write(f"  {line}")
    with census.lock:
        off = len(census.off)
    write(
        f"recursion census: margin {census.margin} frames; {len(counted)} counted, "
        f"{len(exempt)} exempt, {off} (test, phase, thread) with the collector off"
    )


def pytest_unconfigure(config: pytest.Config) -> None:
    census = config.stash.get(_KEY, None)
    if census is not None:
        census.stop()
