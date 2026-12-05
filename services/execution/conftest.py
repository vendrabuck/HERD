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


@pytest.fixture
def private_temp_root(tmp_path, monkeypatch):
    """A temp root of the test's own, checked for leftovers when the test ends.

    Everything that makes temporary files for the test uses it instead of the
    system's shared temp root, where other suites on this host write too: the
    `tempfile` module in this process (driver package directories, the sandbox's
    context and transcript files), every child the test starts with the
    inherited environment (`TMPDIR`), and every sandbox child (`TMPDIR` added to
    the environment `driver_sandbox._run_child` is given; the child itself runs
    unchanged). When the test ends, nothing but the driver package directories
    the test made (`herd_test_driver_*`) may be left in it: a temporary file or
    directory that a driver, a process it started, the runner, or the sandbox
    left behind fails the test.
    """
    from app.services import driver_sandbox

    root = tmp_path / "temp-root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    monkeypatch.setenv("TMPDIR", str(root))
    real_run_child = driver_sandbox._run_child

    def _run_child_with_private_tmpdir(cmd, *, env, **kwargs):
        return real_run_child(cmd, env={**env, "TMPDIR": str(root)}, **kwargs)

    monkeypatch.setattr(driver_sandbox, "_run_child", _run_child_with_private_tmpdir)
    yield root
    leftovers = sorted(p.name for p in root.iterdir() if not p.name.startswith(DRIVER_DIR_PREFIX))
    assert leftovers == [], f"left in the temp root: {leftovers}"
