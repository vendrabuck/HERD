import os

os.environ["DB_SCHEMA"] = ""
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["SECRET_KEY"] = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
os.environ["INTERNAL_API_TOKEN"] = "test-token"

import tempfile  # noqa: E402
import uuid  # noqa: E402

import jsonschema  # noqa: E402
import pytest  # noqa: E402
from herd_common import device_config  # noqa: E402
from herd_common.collector_off import collector_off  # noqa: E402

# The prefix of the driver package directories the tests make themselves; they are
# the one thing a test may leave in its private temp root.
DRIVER_DIR_PREFIX = "herd_test_driver_"


@pytest.fixture(autouse=True)
def _cabling_protects_no_port(monkeypatch):
    """Every test's protected-port read (ADR 0019, BB-PROT-5) answers that no port of
    any device asked is protected, without a request to cabling.

    The read is `app.services.wiring.upstream.fetch_protected_ports`, which every
    wiring apply and every manual port action now makes before it drives a port; a test
    written before it, or one whose subject is not protection, would otherwise send a
    request to a cabling that is not there and see the read fail closed. Replaced here,
    at the one name both readers look up, so the answer is the same through an
    UpstreamReader (`read_protected_ports`) and through `run_driver_action`. A test of
    protection replaces the name again (its own `monkeypatch.setattr` runs after this
    fixture), or stubs the reader's `protected_ports` table; a test of the fetcher
    itself calls the function object it imported, which this fixture does not touch.
    Returns the answer function, so a test can count or inspect the reads.
    """
    from app.services.wiring import upstream

    asked: list[list[str]] = []

    async def nothing_protected(device_ids, client=None):
        ids = [str(uuid.UUID(str(d))) for d in device_ids]
        asked.append(ids)
        return {device_id: frozenset() for device_id in ids}

    nothing_protected.asked = asked
    monkeypatch.setattr(upstream, "fetch_protected_ports", nothing_protected)
    return nothing_protected


@pytest.fixture(autouse=True)
def _inventory_names_no_switch(monkeypatch):
    """Every test's switch name read for the wiring status (issue #2139) answers no
    names, without a request to inventory.

    The read is `app.services.device_names.fetch_device_names`, which the wiring status
    route makes once per call; a test written before it, or one whose subject is not
    the name, would otherwise send a request to an inventory that is not there. It
    fails open either way, so the answer is the same as that request's: every
    `switch_name` null. A test of the name replaces the name again (its own
    `monkeypatch.setattr` runs after this fixture); a test of the fetcher itself calls
    the function object it imported, which this fixture does not touch. Returns the
    answer function, so a test can count or inspect the reads.
    """
    from app.services import device_names

    asked: list[list[str]] = []

    async def no_names(device_ids):
        asked.append([str(d) for d in device_ids])
        return {}

    no_names.asked = asked
    monkeypatch.setattr(device_names, "fetch_device_names", no_names)
    return no_names


@pytest.fixture(autouse=True)
def _temp_root_in_tmp_path(tmp_path, monkeypatch):
    """Every test's temporary files land under its own `tmp_path`, never in /tmp.

    Test helpers here make driver package directories with `tempfile.mkdtemp`
    and never remove them; before this fixture a full run left one directory
    per call in the system's shared temp root (tens of thousands on a busy
    host). Redirecting the root makes that leak impossible to reintroduce in
    this service for anything the test process itself makes, whatever a new test
    calls: the directories are kept under pytest's own retention policy for
    `tmp_path` (the last three runs) instead of in the shared temp root.

    The root is redirected in this process only: `tempfile.tempdir`, and `TMPDIR`
    for every child the test starts with the inherited environment. Sandbox
    children are NOT touched: they run with the environment production builds
    (no `TMPDIR`), so a test that checks that environment, or a child that
    depends on a variable production never sets, still fails. A test whose
    sandbox child makes temporary files asks for `private_temp_root`. Returns the
    root.
    """
    root = tmp_path / "temp-root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.setenv("TMPDIR", str(root))
    return root


@pytest.fixture
def private_temp_root(_temp_root_in_tmp_path, monkeypatch):
    """The test's temp root, for sandbox children too, checked for leftovers.

    On top of `_temp_root_in_tmp_path`, adds `TMPDIR` to the environment
    `driver_sandbox._run_child` is given, so a temporary file a sandbox child
    makes lands in the root as well (the child itself runs unchanged). When the
    test ends, nothing but the driver package directories the test made
    (`herd_test_driver_*`) may be left in the root: a temporary file or directory
    that a driver, a process it started, the runner, or the sandbox left behind
    fails the test. A test that asserts the environment the sandbox spawns the
    child with must not use it.
    """
    from app.services import driver_sandbox

    root = _temp_root_in_tmp_path
    real_run_child = driver_sandbox._run_child

    def _run_child_with_private_tmpdir(cmd, *, env, **kwargs):
        return real_run_child(cmd, env={**env, "TMPDIR": str(root)}, **kwargs)

    monkeypatch.setattr(driver_sandbox, "_run_child", _run_child_with_private_tmpdir)
    yield root
    leftovers = sorted(p.name for p in root.iterdir() if not p.name.startswith(DRIVER_DIR_PREFIX))
    assert leftovers == [], f"left in the temp root: {leftovers}"


def _still_clock() -> float:
    """A reading far along (2**30 seconds, exact): a deadline that is not counted
    from the start of the judgment or the read is already past."""
    return 2.0**30


@pytest.fixture(autouse=True)
def _schema_clocks_stand_still(monkeypatch):
    """Every judgment and every read of a published schema in this suite reads a
    processor-time clock that stands still (`device_config._cpu_clock` and
    `_read_cpu_clock`), so no test's outcome depends on how fast the host runs: a
    judgment ends at its step budget, its cap on errors, or its cap on one match,
    never at a ceiling. A test of a ceiling patches one of the two names with a clock
    of its own; the fixture runs first, so the test's own clock is the one read."""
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
