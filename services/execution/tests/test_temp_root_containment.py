"""The execution suite's temp files stay under each test's own `tmp_path`.

The autouse `_temp_root_in_tmp_path` fixture in `services/execution/conftest.py`
redirects the temp root for the test process, for children that inherit its
environment, and for sandbox children. These tests pin each of the three: a
test (old or new) that calls `tempfile.mkdtemp` leaves nothing in the system's
shared temp root, where other suites on the host write too.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from app.services.driver_sandbox import execute_driver_method

_REPORT_TEMP_ROOT = "import tempfile; print(tempfile.gettempdir())"

_TEMP_ROOT_DRIVER = """
import tempfile


class Driver:
    def __init__(self, context):
        pass

    def login(self):
        return {"success": True, "temp_root": tempfile.gettempdir()}
"""


def test_the_temp_root_is_a_directory_under_the_test_tmp_path(tmp_path, _temp_root_in_tmp_path):
    root = Path(_temp_root_in_tmp_path)

    assert root.parent == tmp_path
    assert root.is_dir()
    assert tempfile.gettempdir() == str(root)
    assert os.environ["TMPDIR"] == str(root)


def test_mkdtemp_and_mkstemp_in_the_test_process_land_in_the_temp_root(_temp_root_in_tmp_path):
    made_dir = Path(tempfile.mkdtemp(prefix="herd_test_containment_"))
    fd, made_file = tempfile.mkstemp(prefix="herd_test_containment_")
    os.close(fd)

    assert made_dir.parent == _temp_root_in_tmp_path
    assert Path(made_file).parent == _temp_root_in_tmp_path


def test_a_child_with_the_inherited_environment_uses_the_temp_root(_temp_root_in_tmp_path):
    out = subprocess.run(
        [sys.executable, "-c", _REPORT_TEMP_ROOT],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    assert out == str(_temp_root_in_tmp_path)


def test_a_sandbox_child_uses_the_temp_root(tmp_path, _temp_root_in_tmp_path):
    driver_dir = tmp_path / "driver"
    driver_dir.mkdir()
    (driver_dir / "driver.py").write_text(_TEMP_ROOT_DRIVER)

    result = execute_driver_method(str(driver_dir), "login", {}, timeout=20)

    assert result["success"] is True, result
    assert result["output"]["temp_root"] == str(_temp_root_in_tmp_path)
