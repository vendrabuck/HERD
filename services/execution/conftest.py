import os

os.environ["DB_SCHEMA"] = ""
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["SECRET_KEY"] = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
os.environ["INTERNAL_API_TOKEN"] = "test-token"

import tempfile  # noqa: E402

import pytest  # noqa: E402

# The prefix of the driver package directories the tests make themselves; they are
# the one thing a test may leave in its private temp root.
DRIVER_DIR_PREFIX = "herd_test_driver_"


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


SANDBOX_NPROC_MARKER = "sandbox_nproc_limit"


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{SANDBOX_NPROC_MARKER}: the test keeps the shipped driver_rlimit_nproc "
        "(see _sandbox_nproc_unlimited)",
    )


@pytest.fixture(autouse=True)
def _sandbox_nproc_unlimited(request, monkeypatch):
    """Every test's sandbox children run with RLIMIT_NPROC off, unless the test is
    marked `sandbox_nproc_limit`.

    It changes ONE setting, `settings.driver_rlimit_nproc`, to 0 (the product's own
    "leave this limit off"), for the test's duration; nothing else about the sandbox
    or the child changes, and the other three limits keep their shipped values. Why:
    Linux counts RLIMIT_NPROC per user across the whole host (every thread of every
    process of that user), and the shipped 1024 is applied to each sandbox child. On a
    build host whose user already runs about 900 threads, a child that starts one
    thread or process fails ("can't start new thread", BlockingIOError) as soon as a
    few other suites run beside this one, as the release gate runs them
    (`_gate-backend-coverage`). The count is not what those tests are about.

    The tests that ARE about the limit carry the marker and keep the shipped value:
    test_sandbox_isolation.py::test_the_shipped_limits_reach_the_child (the child sees
    each shipped limit as both soft and hard limit). The others set the values they
    assert themselves, which this fixture does not undo:
    test_driver_sandbox_edges.py::test_rlimit_pairs_reads_settings_live (444) and
    ::test_execute_passes_rlimit_policy_to_child_env (0), and the address-space and CPU
    tests of test_sandbox_isolation.py.
    """
    if request.node.get_closest_marker(SANDBOX_NPROC_MARKER) is not None:
        return
    from app.services import driver_sandbox

    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 0)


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
