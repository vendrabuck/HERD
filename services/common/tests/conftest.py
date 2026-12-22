import gc

import jsonschema
import pytest
from herd_common import device_config
from herd_common.collector_off import collector_off


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_schema_clocks: the test sees the published-schema clocks the module binds, "
        "not the clock that stands still (see _schema_clocks_stand_still)",
    )


def _still_clock() -> float:
    """A reading far along (2**30 seconds, exact): a deadline that is not counted
    from the start of the judgment or the read is already past."""
    return 2.0**30


@pytest.fixture(autouse=True)
def _schema_clocks_stand_still(request, monkeypatch):
    """Every judgment and every read of a published schema in this suite reads a
    processor-time clock that stands still (`device_config._cpu_clock` and
    `_read_cpu_clock`), so no test's outcome depends on how fast the host runs: a
    judgment ends at its step budget, its cap on errors, or its cap on one match,
    never at a ceiling. A test of a ceiling drives a clock of its own (it patches one
    of the two names, or passes `clock=` to `_published_judgment`); the fixture runs
    first, so the test's own clock is the one read. A test marked
    `real_schema_clocks` sees the clocks the module binds, and judges nothing."""
    if request.node.get_closest_marker("real_schema_clocks") is None:
        monkeypatch.setattr(device_config, "_cpu_clock", _still_clock)
        monkeypatch.setattr(device_config, "_read_cpu_clock", _still_clock)


@pytest.fixture(autouse=True)
def _judgments_run_with_the_collector_off(monkeypatch):
    """Every judgment in this suite runs with the cyclic garbage collector off. The
    schema library's walk runs inside `jsonschema.exceptions.best_match`, the call
    both of `herd_common.device_config`'s judgments make (the published schema's and
    the registry's), so the fixture wraps that name with `collector_off()`, the one
    helper for this (`herd_common.collector_off`, issue #2036): the collector is turned
    off when the walk starts and, unless another block is open, put back as it was when
    the walk ends, however it ends. Some tests here judge to the interpreter's recursion
    limit (CFG-SCHEMA-5); no automatic collection runs there, so no finalizer of garbage
    an earlier test left is called where it gets no frame. A finalizer the walk itself
    sets off still runs, and its exception still reaches `sys.unraisablehook`; garbage
    waits for the next collection after the walk. Every test gets it, so a judgment of
    any shape needs nothing of its own."""
    library_best_match = jsonschema.exceptions.best_match

    def best_match(*args, **kwargs):
        with collector_off():
            return library_best_match(*args, **kwargs)

    monkeypatch.setattr(jsonschema.exceptions, "best_match", best_match)


@pytest.fixture(autouse=True)
def _anyio_backend():
    """All async tests use asyncio."""
    return "asyncio"


@pytest.fixture(autouse=True)
def _collect_garbage_after_each_test():
    """Force a GC pass after every test (issue #534).

    The root `filterwarnings = ["error"]` setting turns any warning into a
    test failure, including `PytestUnraisableExceptionWarning`. A leaked
    resource (e.g. an aiosqlite `Connection` never closed via
    `engine.dispose()`) only raises that warning when the garbage collector
    finally collects it, which can happen at an arbitrary later point, so the
    failure lands on whatever unrelated test happens to be running at the
    time, not on the test that actually leaked the resource (issue #534:
    `test_gated_defers_then_starts_when_table_appears` failed this way on a
    frontend-only dependency bump PR that could not have touched a SQLite
    connection). Collecting after every test pins any future leak to its
    actual culprit instead of an arbitrary victim.
    """
    yield
    gc.collect()


pytest_plugins = []
