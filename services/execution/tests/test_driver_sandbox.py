import asyncio
import contextlib
import functools
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from app.services import driver_sandbox
from app.services.driver_sandbox import context_to_env_vars, execute_driver_method

from tests._stray_output_cases import FIND_ANSWER_FD, STRAY_CASES, driver_source

# Every test here runs real children; a defect that leaves the parent waiting on a
# child (a kill dropped, a wait with no deadline) fails within this bound instead
# of hanging until a driver's own two-minute sleep ends. The slowest passing test
# takes about 5 seconds.
pytestmark = pytest.mark.timeout(60)


def _make_driver_dir(driver_code: str) -> str:
    """Create a temp directory with driver.py and return the path."""
    tmpdir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(tmpdir, "driver.py"), "w") as f:
        f.write(driver_code)
    return tmpdir


VALID_L1_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def connect_ports(self, port_a, port_b):
        return {"success": True, "port_a": port_a, "port_b": port_b}

    def disconnect_ports(self, port_a, port_b):
        return {"success": True, "port_a": port_a, "port_b": port_b}

    def status(self):
        return {"reachable": True, "uptime": 1234}
"""

FAILING_DRIVER = """
class Driver:
    def __init__(self, context):
        pass

    def login(self):
        raise RuntimeError("Connection refused")

    def logout(self):
        return {"success": True}

    def connect_ports(self, port_a, port_b):
        return {"success": True}

    def disconnect_ports(self, port_a, port_b):
        return {"success": True}

    def status(self):
        return {"reachable": False}
"""

SLOW_DRIVER = """
import time

class Driver:
    def __init__(self, context):
        pass

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def connect_ports(self, port_a, port_b):
        return {"success": True}

    def disconnect_ports(self, port_a, port_b):
        return {"success": True}

    def status(self):
        time.sleep(30)
        return {"reachable": True}
"""

CONTEXT_READER = """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def connect_ports(self, port_a, port_b):
        return {"success": True}

    def disconnect_ports(self, port_a, port_b):
        return {"success": True}

    def status(self):
        return {
            "reachable": True,
            "device_id": self.context.get("HERD_device_id"),
            "ip": self.context.get("HERD_ip_address"),
        }
"""


def test_execute_login():
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"}, timeout=10)
    assert result["success"] is True
    assert result["output"]["success"] is True
    assert result["duration_ms"] >= 0


def test_execute_connect_ports():
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(
        driver_dir,
        "connect_ports",
        {"HERD_device_id": "test"},
        port_a="1/1/1",
        port_b="1/1/2",
        timeout=10,
    )
    assert result["success"] is True
    assert result["output"]["port_a"] == "1/1/1"
    assert result["output"]["port_b"] == "1/1/2"


def test_execute_status():
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "status", {"HERD_device_id": "test"}, timeout=10)
    assert result["success"] is True
    assert result["output"]["reachable"] is True
    assert result["output"]["uptime"] == 1234


def test_execute_failing_driver():
    """A driver method that raises (issue #840): 'error' is class-name-only,
    never the raw message (which can carry secret-adjacent text), and the raw
    message survives only in the new exception_message field for the caller
    to log."""
    driver_dir = _make_driver_dir(FAILING_DRIVER)
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"}, timeout=10)
    assert result["success"] is False
    assert result["error"] == "driver raised RuntimeError"
    assert "Connection refused" not in result["error"]
    assert result["exception_class"] == "RuntimeError"
    assert result["exception_message"] == "Connection refused"


def test_execute_timeout():
    driver_dir = _make_driver_dir(SLOW_DRIVER)
    result = execute_driver_method(driver_dir, "status", {"HERD_device_id": "test"}, timeout=2)
    assert result["success"] is False
    assert "timed out" in result["error"]


def test_execute_context_passed():
    driver_dir = _make_driver_dir(CONTEXT_READER)
    context = {
        "HERD_device_id": "abc-123",
        "HERD_ip_address": "10.0.1.50",
        "HERD_password": "secret",
    }
    result = execute_driver_method(driver_dir, "status", context, timeout=10)
    assert result["success"] is True
    assert result["output"]["device_id"] == "abc-123"
    assert result["output"]["ip"] == "10.0.1.50"


def test_execute_nonexistent_driver():
    result = execute_driver_method("/nonexistent/path", "login", {}, timeout=5)
    assert result["success"] is False
    assert result["error"] is not None


def test_execute_default_timeout_status():
    """When timeout is None and action is 'status', uses status_check_timeout_seconds."""
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "status", {"HERD_device_id": "test"})
    assert result["success"] is True
    assert result["duration_ms"] >= 0


def test_execute_default_timeout_login():
    """When timeout is None and action is not 'status', uses execution_timeout_seconds."""
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"})
    assert result["success"] is True
    assert result["duration_ms"] >= 0


def test_requirements_txt_skipped_when_pip_install_disabled(monkeypatch, caplog):
    """With allow_driver_pip_install off (the default), a requirements.txt is
    NOT installed: no _deps dir is created, the skip is logged, and the driver
    still runs."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", False)
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    reqs_path = os.path.join(driver_dir, "requirements.txt")
    with open(reqs_path, "w") as f:
        f.write("# empty requirements\n")
    with caplog.at_level("INFO"):
        result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"}, timeout=15)
    assert result["success"] is True
    assert not os.path.exists(os.path.join(driver_dir, "_deps"))
    assert any("allow_driver_pip_install is off" in rec.message for rec in caplog.records)


def test_requirements_txt_installed_when_pip_install_enabled(monkeypatch):
    """With allow_driver_pip_install on, the install subprocess is invoked for a
    driver that ships a requirements.txt, through `_run_child` (so nothing pip
    starts outlives it, issue #1407) with its 60 second timeout and byte output.
    `_run_child` is stubbed for the pip command so no real network install
    happens; the driver child still runs for real."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", True)
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    with open(os.path.join(driver_dir, "requirements.txt"), "w") as f:
        f.write("# empty requirements\n")

    real_run = driver_sandbox._run_child
    pip_calls = []
    pip_envs = []
    pip_kwargs = []

    def fake_run(cmd, *args, **kwargs):
        if "pip" in cmd:
            pip_calls.append(cmd)
            pip_envs.append(kwargs["env"])
            pip_kwargs.append({k: v for k, v in kwargs.items() if k != "env"})

            class _Done:
                returncode = 0

            return _Done()
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox, "_run_child", fake_run)
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"}, timeout=15)
    assert result["success"] is True
    assert len(pip_calls) == 1
    # pip runs in isolated mode too (issue #1180), so no `sitecustomize.py` or
    # stdlib-shadowing module in the package or the current directory can run
    # inside it, and it gets no PYTHONPATH; `-B` as for the child.
    assert pip_calls[0] == [
        "python",
        "-I",
        "-B",
        "-m",
        "pip",
        "install",
        "-r",
        os.path.join(driver_dir, "requirements.txt"),
        "--target",
        os.path.join(driver_dir, "_deps"),
        "-q",
    ]
    assert "PYTHONPATH" not in pip_envs[0]
    assert pip_kwargs[0] == {"timeout": 60, "text": False}
    # Issue #1495: pip gets PATH only, none of the device context the child gets.
    assert set(pip_envs[0]) == {"PATH"}


# --- prepare_driver_dependencies: the install, once per caller (issue #1495) ---


def _pip_fake(monkeypatch, behaviour):
    """Stub `_run_child` for the pip command only; `behaviour(cmd)` returns the
    CompletedProcess or raises. Returns the list of pip commands seen."""
    real_run = driver_sandbox._run_child
    seen = []

    def fake_run(cmd, *args, **kwargs):
        if cmd[:6] == ["python", "-I", "-B", "-m", "pip", "install"]:
            seen.append(cmd)
            return behaviour(cmd)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox, "_run_child", fake_run)
    return seen


def _with_requirements(driver_code=VALID_L1_DRIVER) -> str:
    driver_dir = _make_driver_dir(driver_code)
    with open(os.path.join(driver_dir, "requirements.txt"), "w") as f:
        f.write("# empty requirements\n")
    return driver_dir


def _done(returncode):
    return subprocess.CompletedProcess(["pip"], returncode, b"", b"")


def _timed_out(cmd):
    raise subprocess.TimeoutExpired(cmd, driver_sandbox.DRIVER_PIP_INSTALL_TIMEOUT_SECONDS)


def _cannot_start(cmd):
    raise OSError("no python")


def test_the_install_timeout_is_sixty_seconds():
    """The constant the wiring claim budget counts once per action (issue #1495)."""
    assert driver_sandbox.DRIVER_PIP_INSTALL_TIMEOUT_SECONDS == 60


@pytest.mark.parametrize(
    ("flag", "has_requirements", "has_deps", "behaviour", "expected", "pip_runs"),
    [
        # Not due: no requirements.txt, or _deps already there; the flag does not matter.
        (True, False, False, None, driver_sandbox.DEPS_NOT_NEEDED, 0),
        (True, True, True, None, driver_sandbox.DEPS_NOT_NEEDED, 0),
        (False, False, False, None, driver_sandbox.DEPS_NOT_NEEDED, 0),
        (False, True, True, None, driver_sandbox.DEPS_NOT_NEEDED, 0),
        # Due but off: nothing runs.
        (False, True, False, None, driver_sandbox.DEPS_INSTALL_DISABLED, 0),
        # Due and on: one pip run, whatever it ends in.
        (True, True, False, lambda cmd: _done(0), driver_sandbox.DEPS_INSTALLED, 1),
        (True, True, False, lambda cmd: _done(1), driver_sandbox.DEPS_INSTALL_FAILED, 1),
        (True, True, False, _timed_out, driver_sandbox.DEPS_INSTALL_FAILED, 1),
        (True, True, False, _cannot_start, driver_sandbox.DEPS_INSTALL_FAILED, 1),
    ],
)
def test_prepare_driver_dependencies_answers_every_case(
    monkeypatch, flag, has_requirements, has_deps, behaviour, expected, pip_runs
):
    """The whole space of (flag, requirements.txt, _deps, pip's ending): pip runs
    exactly when the install is due and enabled, and an install that exits non-zero,
    times out, or cannot start answers `failed` and never raises."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", flag)
    driver_dir = _with_requirements() if has_requirements else _make_driver_dir(VALID_L1_DRIVER)
    if has_deps:
        os.makedirs(os.path.join(driver_dir, "_deps"))
    seen = _pip_fake(monkeypatch, behaviour or (lambda cmd: pytest.fail("pip must not run")))
    assert driver_sandbox.prepare_driver_dependencies(driver_dir) == expected
    assert len(seen) == pip_runs


@pytest.mark.parametrize("behaviour", [lambda cmd: _done(0), lambda cmd: _done(2), _timed_out])
def test_install_dependencies_false_never_runs_pip(monkeypatch, behaviour):
    """`install_dependencies=False`, what the wiring path passes on every attempt of an
    action (issue #1495): no pip run even while the install is due and enabled, and
    the driver child still runs."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", True)
    driver_dir = _with_requirements()
    seen = _pip_fake(monkeypatch, behaviour)
    result = execute_driver_method(
        driver_dir, "login", {"HERD_device_id": "test"}, timeout=15, install_dependencies=False
    )
    assert result["success"] is True
    assert seen == []


def test_the_default_still_installs_before_each_call(monkeypatch):
    """The callers that make one sandbox call per action (manual runs, health polls,
    the schema extraction, recipes) keep the default: an install that failed leaves
    no _deps, so each such call tries again."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", True)
    driver_dir = _with_requirements()
    seen = _pip_fake(monkeypatch, _timed_out)
    for _ in range(2):
        result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "t"}, timeout=15)
        assert result["success"] is True
    assert len(seen) == 2


DEPS_IMPORT_DRIVER = """
import herd_vendored_dep

class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"dep": herd_vendored_dep.VALUE, "dep_file": herd_vendored_dep.__file__}
"""


def test_execute_with_existing_deps_dir():
    """A module vendored under _deps/ is importable by the driver: the runner
    puts _deps on the child's sys.path itself (the child runs with `-I`, so no
    PYTHONPATH reaches it, issue #1180)."""
    driver_dir = _make_driver_dir(DEPS_IMPORT_DRIVER)
    deps_dir = os.path.join(driver_dir, "_deps")
    os.makedirs(deps_dir)
    with open(os.path.join(deps_dir, "herd_vendored_dep.py"), "w") as f:
        f.write('VALUE = "from _deps"\n')
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "test"}, timeout=10)
    assert result["success"] is True, result
    assert result["output"] == {
        "dep": "from _deps",
        "dep_file": os.path.join(deps_dir, "herd_vendored_dep.py"),
    }


def test_execute_connect_ports_via_method_kwargs():
    """method_kwargs passes port_a/port_b to connect_ports."""
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(
        driver_dir,
        "connect_ports",
        {"HERD_device_id": "test"},
        method_kwargs={"port_a": "0/0/1", "port_b": "0/0/2"},
        timeout=10,
    )
    assert result["success"] is True
    assert result["output"]["port_a"] == "0/0/1"
    assert result["output"]["port_b"] == "0/0/2"


def test_execute_l2_add_to_vlan():
    """L2 method_kwargs: port, vlan_id, tag passed to add_to_vlan."""
    l2_driver = """
class Driver:
    def __init__(self, context):
        self.context = context
    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        return {"port": port, "vlan_id": vlan_id, "tag": tag}
"""
    driver_dir = _make_driver_dir(l2_driver)
    result = execute_driver_method(
        driver_dir,
        "add_to_vlan",
        {"HERD_device_id": "test"},
        method_kwargs={"port": "eth1", "vlan_id": 100, "tag": "tagged"},
        timeout=10,
    )
    assert result["success"] is True
    assert result["output"]["port"] == "eth1"
    assert result["output"]["vlan_id"] == 100
    assert result["output"]["tag"] == "tagged"


def test_execute_l2_create_vlan():
    """L2 create_vlan with only vlan_id kwarg."""
    l2_driver = """
class Driver:
    def __init__(self, context):
        self.context = context
    def create_vlan(self, vlan_id):
        return {"created": True, "vlan_id": vlan_id}
"""
    driver_dir = _make_driver_dir(l2_driver)
    result = execute_driver_method(
        driver_dir,
        "create_vlan",
        {"HERD_device_id": "test"},
        method_kwargs={"vlan_id": 500},
        timeout=10,
    )
    assert result["success"] is True
    assert result["output"]["vlan_id"] == 500


def test_execute_non_json_stdout():
    """A driver that prints non-JSON text to stdout and returns a string, not a
    dict: the answer is the string, exactly, and the printed text is on the
    child's stderr, not in the answer (issue #1701)."""
    non_json_driver = """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        print("this is not json {")
        return "not-a-dict"
"""
    driver_dir = _make_driver_dir(non_json_driver)
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is True
    assert result["error"] is None
    assert result["output"] == "not-a-dict"
    assert result["stderr"] == "this is not json {\n"


# -- The answer channel: stray output never replaces the answer (issue #1701) --
#
# Every case of tests/_stray_output_cases.py through the real sandbox: the runner,
# the group kill, the parent's parse. The answer is rich on purpose (falsy keys,
# nesting, every JSON type), so "equal" means the driver's own value.

ANSWER = {
    "success": False,
    "reachable": False,
    "error": "device refused",
    "instance_ref": "inst-1",
    "items": [1, "two", None, 3.5, {"nested": True}],
}


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
@pytest.mark.usefixtures("private_temp_root")
def test_stray_output_never_replaces_the_sandbox_answer(case):
    """The parsed output is the method's return value, whatever the driver, a
    library, a thread, or a process it starts wrote; the stray text is nowhere
    in the output, and on the `stderr` key exactly when the case keeps it
    (`StrayCase.kept`)."""
    driver_dir = _make_driver_dir(driver_source(case, {"login": ANSWER}))
    result = execute_driver_method(driver_dir, "login", {}, timeout=60)
    assert result["success"] is True, result
    assert result["error"] is None
    assert result["output"] == ANSWER
    assert case.marker not in json.dumps(result["output"])
    assert (case.marker in (result["stderr"] or "")) is case.kept


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
@pytest.mark.usefixtures("private_temp_root")
def test_stray_output_then_a_raise_still_reports_the_class_name(case):
    """A driver that writes stray text and then raises fails with
    `driver raised ValueError`: the stray text is on stderr, and the runner's
    failure answer is on the answer channel, where nothing else writes."""
    driver_dir = _make_driver_dir(driver_source(case, {}, raises=("login",)))
    result = execute_driver_method(driver_dir, "login", {}, timeout=60)
    assert result["success"] is False
    assert result["output"] is None
    assert result["error"] == "driver raised ValueError"
    assert result["exception_class"] == "ValueError"
    assert result["exception_message"] == "raised after stray output"


# How a stray-output driver's method ends, and what the sandbox records for it
# (`duration_ms`, `transcript`, and `stderr` aside).
_STRAY_ENDINGS = {
    "returns": {"success": True, "output": ANSWER, "error": None},
    "raises": {
        "success": False,
        "output": None,
        "error": "driver raised ValueError",
        "exception_class": "ValueError",
        "exception_message": "raised after stray output",
    },
    "calls_sys_exit_3": {
        "success": False,
        "output": None,
        "error": "driver process exited with status 3",
    },
}


def _stray_driver(case, ending: str) -> str:
    if ending == "returns":
        return driver_source(case, {"login": ANSWER})
    source = driver_source(case, {}, raises=("login",))
    if ending == "calls_sys_exit_3":
        return source.replace('raise ValueError("raised after stray output")', "sys.exit(3)")
    return source


@pytest.mark.parametrize("ending", list(_STRAY_ENDINGS))
@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
@pytest.mark.usefixtures("private_temp_root")
def test_what_is_written_after_the_child_ends_never_changes_what_is_recorded(
    monkeypatch, case, ending
):
    """The parent sees the child's exit and only then kills its process group, so a
    process the driver started that is still running (`helper_still_running`) goes
    on writing to the child's stderr after the child's last write. Here every
    group kill waits 50 milliseconds first, long enough for that helper to write
    several more lines after the child ended, as a slow parent on a loaded host
    can: the run is still recorded the way the method ended, for every case and
    every ending, because the runner's answer, a failure answer included, is on
    the answer channel, which no helper holds."""
    real_kill_group = driver_sandbox._kill_group

    def _kill_group_late(pgid):
        time.sleep(0.05)
        real_kill_group(pgid)

    monkeypatch.setattr(driver_sandbox, "_kill_group", _kill_group_late)
    driver_dir = _make_driver_dir(_stray_driver(case, ending))
    result = execute_driver_method(driver_dir, "login", {}, timeout=60)
    assert _recorded(result) == _STRAY_ENDINGS[ending], result


_EXITS_EARLY = {
    "sys_exit_0": "sys.exit(0)",
    "os_exit_0_after_printing": 'print("STRAY-before-exit", flush=True)\n        os._exit(0)',
}


@pytest.mark.parametrize("exit_code", list(_EXITS_EARLY.values()), ids=list(_EXITS_EARLY))
@pytest.mark.usefixtures("private_temp_root")
def test_a_method_that_exits_zero_before_the_runner_answers_is_a_failed_run(exit_code):
    """Exit 0 with nothing on the answer channel is a failed run with the fixed
    ANSWER_MISSING_ERROR, no output, and the child's stderr on the `stderr` key
    for the caller to log. Before issue #1701 it was a success whose output
    was `{"raw_output": ""}`."""
    driver = f"""
import os, sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        {exit_code}
"""
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=20)
    result.pop("duration_ms")
    expected_stderr = "STRAY-before-exit\n" if "STRAY" in exit_code else None
    assert result == {
        "success": False,
        "output": None,
        "error": driver_sandbox.ANSWER_MISSING_ERROR,
        "stderr": expected_stderr,
        "transcript": [],
    }
    assert driver_sandbox.ANSWER_MISSING_ERROR == "driver process exited 0 without an answer"


_FOREIGN_ANSWERS = {
    # (what the driver writes to the answer channel itself, how its method ends)
    "garbage_then_the_runners_answer": ('b"FOREIGN-not-json"', "return {'ok': True}"),
    "a_garbage_line_then_the_runners_answer": (
        'b"FOREIGN-not-json\\n"',
        "return {'ok': True}",
    ),
    "a_document_then_the_runners_answer": ("b'{\"FOREIGN\": 1}'", "return {'ok': True}"),
    "a_document_line_then_the_runners_answer": (
        "b'{\"FOREIGN\": 1}\\n'",
        "return {'ok': True}",
    ),
    "a_document_then_a_garbage_line_then_exit_0": (
        "b'{\"ok\": true}\\nFOREIGN-not-json\\n'",
        "os._exit(0)",
    ),
    "garbage_then_exit_0": ('b"FOREIGN-not-json\\n"', "os._exit(0)"),
}


@pytest.mark.parametrize(
    "written, ending", list(_FOREIGN_ANSWERS.values()), ids=list(_FOREIGN_ANSWERS)
)
@pytest.mark.usefixtures("private_temp_root")
def test_an_answer_that_is_not_one_json_document_is_a_failed_run(written, ending, caplog):
    """Something other than the runner wrote to the answer channel, so stdout is
    not one JSON document: a failed run with the fixed ANSWER_UNPARSABLE_ERROR.
    One log line names the class of the failure and the answer's length, and neither
    the line nor the result holds the answer's text."""
    driver = (
        FIND_ANSWER_FD
        + f"""
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.write(_find_answer_fd(), {written})
        {ending}
"""
    )
    with caplog.at_level(logging.ERROR, logger="app.services.driver_sandbox"):
        result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=20)
    assert result["success"] is False
    assert result["output"] is None
    assert result["error"] == driver_sandbox.ANSWER_UNPARSABLE_ERROR
    assert result["error"] == "driver process exited 0 with an answer that is not JSON"
    assert "FOREIGN" not in repr(result)
    logged = [r for r in caplog.records if r.name == "app.services.driver_sandbox"]
    assert len(logged) == 1
    line = logged[0].getMessage()
    assert line.startswith(
        "Driver child exited 0 with an answer that is not JSON (JSONDecodeError, "
    )
    assert line.endswith(" characters), from login")
    assert "FOREIGN" not in line


@pytest.mark.usefixtures("private_temp_root")
def test_a_whole_document_a_driver_writes_to_the_channel_itself_is_its_answer():
    """The parent cannot tell who wrote one whole JSON document, and does not
    try: a driver that writes one to the answer channel itself and exits 0
    before the runner answers has stated its own answer, as returning it would."""
    driver = (
        FIND_ANSWER_FD
        + """
import json

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.write(_find_answer_fd(), json.dumps({"written": "by the driver"}).encode())
        os._exit(0)
"""
    )
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=20)
    assert result["success"] is True
    assert result["output"] == {"written": "by the driver"}


@pytest.mark.usefixtures("private_temp_root")
def test_one_document_and_trailing_whitespace_is_still_one_document():
    """Whitespace after the one document is not a second one: a driver that
    writes a document, a newline, and blank lines to the channel and exits 0
    has stated that document."""
    driver = (
        FIND_ANSWER_FD
        + """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.write(_find_answer_fd(), b'{"written": "by the driver"}\\n  \\n\\t\\n')
        os._exit(0)
"""
    )
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=20)
    assert result["success"] is True
    assert result["output"] == {"written": "by the driver"}


# -- One exit rule for every ending of the child (issue #1701) --
#
# The runner ends every call with `os._exit` after running the exit callbacks and
# flushing Python's streams (_runner._entry), never through interpreter shutdown,
# which joins non-daemon threads and can abort on a daemon thread that holds a
# stream's lock. Each driver here ends its method one way (ENDING) after leaving
# something behind; the sandbox records what the method itself said.

# How a method ends, and what the sandbox records for it (`duration_ms` and
# `transcript` aside). ANSWER is the rich answer above.
_METHOD_ENDINGS = {
    "returns": (
        "return ANSWER",
        {"success": True, "output": ANSWER, "error": None},
    ),
    "raises": (
        'raise ValueError("raised at the end")',
        {
            "success": False,
            "output": None,
            "error": "driver raised ValueError",
            "exception_class": "ValueError",
            "exception_message": "raised at the end",
        },
    ),
    "calls_sys_exit_3": (
        "sys.exit(3)",
        {"success": False, "output": None, "error": "driver process exited with status 3"},
    ),
}

_LEFT_BEHIND = {
    # A daemon thread printing in a tight loop: interpreter shutdown aborted on
    # the stream lock it holds (signal 6).
    "daemon_thread_printing": (
        "threading.Thread(\n"
        "    target=lambda: [print('STRAY-daemon') for _ in iter(int, 1)], daemon=True\n"
        ").start()\n"
        "time.sleep(0.05)"
    ),
    # A non-daemon thread that would sleep for minutes: interpreter shutdown
    # joined it until the sandbox timeout.
    "non_daemon_thread_sleeping": "threading.Thread(target=time.sleep, args=(600,)).start()",
}


def _ending_driver(left_behind: str, ending: str) -> str:
    body = textwrap.indent(f"{left_behind}\n{ending}", " " * 8)
    return f"""
import os, sys, threading, time

ANSWER = {ANSWER!r}

class Driver:
    def __init__(self, context):
        pass
    def login(self):
{body}
"""


def _recorded(result: dict) -> dict:
    """The result without its timing, transcript, and the stderr a test
    checks apart."""
    return {k: v for k, v in result.items() if k not in ("duration_ms", "transcript", "stderr")}


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "left_behind, ending, expected",
    [
        pytest.param(_LEFT_BEHIND[t], *_METHOD_ENDINGS[e], id=f"{t}-{e}")
        for t in _LEFT_BEHIND
        for e in _METHOD_ENDINGS
    ],
)
def test_a_thread_the_driver_leaves_never_decides_how_the_child_ends(left_behind, ending, expected):
    """A thread the driver leaves running never changes what is recorded: the
    child ends the way its method did, at once, with no signal and no
    timeout."""
    driver_dir = _make_driver_dir(_ending_driver(left_behind, ending))
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert _recorded(result) == expected, result


_TEMPDIR_DRIVER = """
import asyncio, os, sys, tempfile

# Made beside driver.py, so a directory left behind is visible to the test and
# nowhere else.
_SCRATCH = tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(__file__)))

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        ENDING
"""


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "ending",
    [
        "return {'ok': True}",
        "raise ValueError('raised')",
        "raise KeyboardInterrupt()",
        "raise asyncio.CancelledError()",
        "sys.exit(0)",
        "sys.exit(3)",
    ],
    ids=["returns", "raises", "keyboard_interrupt", "cancelled", "sys_exit_0", "sys_exit_3"],
)
def test_a_module_level_temporary_directory_is_removed_on_every_ending(ending):
    """The exit callbacks run on every ending, so a `TemporaryDirectory` the driver
    holds at module level (removed by its `weakref.finalize` callback) is gone
    when the call returns, however the method ended."""
    driver_dir = _make_driver_dir(_TEMPDIR_DRIVER.replace("ENDING", ending))
    execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert sorted(os.listdir(driver_dir)) == ["driver.py"]


# Objects only a garbage collection frees: the driver module is not in
# `sys.modules`, so its globals are freed only when a collection breaks the cycle
# between the module's namespace and its functions. A `NamedTemporaryFile`
# removes its file in `__del__`, not through `weakref.finalize`.
_COLLECTED_DRIVER = """
import asyncio, os, sys, tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_FILE = tempfile.NamedTemporaryFile(dir=_HERE, prefix="named-")

class _Session:
    def __del__(self):
        open(os.path.join(_HERE, "session-finalized"), "w").close()

_SESSION = _Session()

class DeviceError(Exception):
    def hint(self):
        return "a method keeps this module's namespace alive through the class"

def _raise_with_a_context():
    try:
        raise KeyError("inner")
    except KeyError:
        raise ValueError("raised")

class Driver:
    def __init__(self, context):
        self.me = self
    def login(self):
        ENDING
"""


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "ending",
    [
        "return {'ok': True}",
        "raise ValueError('raised')",
        "raise DeviceError('raised')",
        "_raise_with_a_context()",
        "raise KeyboardInterrupt()",
        "sys.exit(0)",
        "sys.exit(3)",
    ],
    ids=[
        "returns",
        "raises",
        "raises_its_own_class",
        "raises_with_a_context",
        "keyboard_interrupt",
        "sys_exit_0",
        "sys_exit_3",
    ],
)
def test_a_module_level_object_only_a_collection_frees_is_finalized_on_every_ending(ending):
    """The wind-down runs one garbage collection after the runner has let go of
    everything it held of the driver (the exception, its traceback, its
    context's traceback, the class of a driver's own exception), so the
    driver's module-level objects are finalized however the method ended: the
    `NamedTemporaryFile` is removed and the `__del__` marker is written."""
    driver_dir = _make_driver_dir(_COLLECTED_DRIVER.replace("ENDING", ending))
    execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert sorted(os.listdir(driver_dir)) == ["driver.py", "session-finalized"]


@pytest.mark.usefixtures("private_temp_root")
def test_limit_an_object_held_by_a_module_the_driver_imports_is_not_finalized():
    """The stated limit (CFG-SBX-6): a module the driver imports is in
    `sys.modules`, which the runner never tears down, so an object it holds is
    not freed by the collection: its `NamedTemporaryFile` stays on disk."""
    driver_dir = _make_driver_dir(
        """
import helper

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"ok": True}
"""
    )
    with open(os.path.join(driver_dir, "helper.py"), "w") as f:
        f.write(
            "import os, tempfile\n"
            "_FILE = tempfile.NamedTemporaryFile(\n"
            "    dir=os.path.dirname(os.path.abspath(__file__)), prefix='named-'\n"
            ")\n"
        )
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert result["output"] == {"ok": True}
    left = sorted(name for name in os.listdir(driver_dir) if name != "__pycache__")
    assert left[:2] == ["driver.py", "helper.py"]
    assert len(left) == 3 and left[2].startswith("named-"), left


# Executors the driver leaves open: the threading exit hooks the wind-down runs
# shut them down, so their workers stop and the child ends at once; on
# interpreter shutdown they did the same. Without the hooks, multiprocessing's
# own exit handler joins pool workers that were never told to stop, and the call
# waits for the sandbox timeout.
_POOL_DRIVER = """
import os, sys, threading, time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from driver_transcript import record_command

ANSWER = ANSWER_VALUE

# Keeps every pool the method opens alive until the child ends, as a driver that
# holds its pool in a global does; a pool freed when the method returns can stop
# its workers on its own, before the wind-down, and would prove nothing.
_OPEN = []

def _task(i):
    time.sleep(0.2)
    record_command(f"task-{i}")

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        LEAVE
        ENDING
"""

_PROCESS_POOL_WITH_AN_ANSWER = (
    "_OPEN.append(ProcessPoolExecutor(max_workers=1))\n"
    "        assert _OPEN[0].submit(pow, 2, 10).result() == 1024"
)

_THREAD_POOL_WITH_QUEUED_TASKS = (
    "_OPEN.append(ThreadPoolExecutor(max_workers=1))\n"
    "        for i in range(3):\n"
    "            _OPEN[0].submit(_task, i)"
)


def _pool_driver(leave: str, ending: str) -> str:
    return (
        _POOL_DRIVER.replace("ANSWER_VALUE", repr(ANSWER))
        .replace("LEAVE", leave)
        .replace("ENDING", ending)
    )


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize("ending", list(_METHOD_ENDINGS))
def test_a_process_pool_left_open_never_turns_the_call_into_a_timeout(ending):
    """A `ProcessPoolExecutor` the method used and left open: what the method
    said is recorded, as it was before the runner ended every call itself,
    never `Execution timed out`. The sandbox timeout is the test's ceiling: a
    regression records the timeout instead of hanging the suite."""
    code, expected = _METHOD_ENDINGS[ending]
    driver_dir = _make_driver_dir(_pool_driver(_PROCESS_POOL_WITH_AN_ANSWER, code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    assert _recorded(result) == expected, result


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize("ending", list(_METHOD_ENDINGS))
def test_a_thread_pool_left_open_runs_its_queued_tasks_before_the_child_ends(ending):
    """A `ThreadPoolExecutor` left open with tasks still queued: the threading
    exit hooks let its worker finish every queued task before the child ends,
    so each task's `record_command` row is in the transcript, and what the
    method said is recorded."""
    code, expected = _METHOD_ENDINGS[ending]
    driver_dir = _make_driver_dir(_pool_driver(_THREAD_POOL_WITH_QUEUED_TASKS, code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    assert _recorded(result) == expected, result
    assert [row["command"] for row in result["transcript"]] == ["task-0", "task-1", "task-2"]


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize("ending", ["returns", "raises"])
def test_limit_an_executor_task_that_never_finishes_holds_the_child_to_the_timeout(ending):
    """The stated limit (CFG-SBX-6): the threading exit hooks join an executor's
    workers, so a task that never finishes holds the child until the sandbox
    timeout, as interpreter shutdown did."""
    code, _ = _METHOD_ENDINGS[ending]
    leave = (
        "_OPEN.append(ThreadPoolExecutor(max_workers=1))\n        _OPEN[0].submit(time.sleep, 600)"
    )
    driver_dir = _make_driver_dir(_pool_driver(leave, code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=5)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": "Execution timed out after 5s",
    }


# The two private standard library names the runner binds at import
# (`_runner._threading_exit_hooks`, `_runner._run_atexit_callbacks`).
_RUNNER_BINDINGS = {
    "threading_exit_hooks": ("threading", "_threading_atexits"),
    "atexit_callbacks": ("atexit", "_run_exitfuncs"),
}


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "module, name", list(_RUNNER_BINDINGS.values()), ids=list(_RUNNER_BINDINGS)
)
def test_an_interpreter_without_a_name_the_runner_binds_fails_every_call_at_start(
    monkeypatch, module, name
):
    """The runner binds both private names at import: on an interpreter without
    one, every call fails before any driver code runs (the driver's import
    never happens), as an unstructured exit with status 1, and the child's
    stderr names the missing attribute. The cleanup is never skipped in
    silence."""
    driver_dir = _make_driver_dir(
        """
import os
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "driver-ran"), "w").close()

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"ok": True}
"""
    )
    # Started exactly as the sandbox starts the runner, with the name removed
    # first. The wrapper sits in the driver directory, which the test owns.
    wrapper = os.path.join(driver_dir, "runner_without_a_name.py")
    with open(wrapper, "w") as f:
        f.write(
            f"import runpy, {module}\n"
            f"del {module}.{name}\n"
            f"runpy.run_path({driver_sandbox._RUNNER_PATH!r}, run_name='__main__')\n"
        )
    monkeypatch.setattr(driver_sandbox, "_RUNNER_PATH", wrapper)
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": "driver process exited with status 1",
    }
    assert f"has no attribute '{name}'" in result["stderr"]
    assert not os.path.exists(os.path.join(driver_dir, "driver-ran"))


_BASE_EXCEPTIONS = {
    # (the method's ending, what is recorded)
    "keyboard_interrupt": (
        "raise KeyboardInterrupt()",
        {
            "success": False,
            "output": None,
            "error": "driver raised KeyboardInterrupt",
            "exception_class": "KeyboardInterrupt",
            "exception_message": "",
        },
    ),
    "cancelled_error": (
        "raise asyncio.CancelledError('cancelled')",
        {
            "success": False,
            "output": None,
            "error": "driver raised CancelledError",
            "exception_class": "CancelledError",
            "exception_message": "cancelled",
        },
    ),
    "generator_exit": (
        "raise GeneratorExit()",
        {
            "success": False,
            "output": None,
            "error": "driver raised GeneratorExit",
            "exception_class": "GeneratorExit",
            "exception_message": "",
        },
    ),
    "sys_exit_none": (
        "sys.exit()",
        {"success": False, "output": None, "error": driver_sandbox.ANSWER_MISSING_ERROR},
    ),
    "sys_exit_0": (
        "sys.exit(0)",
        {"success": False, "output": None, "error": driver_sandbox.ANSWER_MISSING_ERROR},
    ),
    "sys_exit_3": (
        "sys.exit(3)",
        {"success": False, "output": None, "error": "driver process exited with status 3"},
    ),
    "sys_exit_200": (
        "sys.exit(200)",
        {"success": False, "output": None, "error": "driver process exited with status 200"},
    ),
    "sys_exit_minus_1": (
        "sys.exit(-1)",
        {"success": False, "output": None, "error": "driver process exited with status 255"},
    ),
    "sys_exit_259": (
        "sys.exit(259)",
        {"success": False, "output": None, "error": "driver process exited with status 3"},
    ),
    "sys_exit_2_to_the_40_plus_3": (
        "sys.exit(2**40 + 3)",
        {"success": False, "output": None, "error": "driver process exited with status 3"},
    ),
    "sys_exit_text": (
        "sys.exit('STRAY-exit-text')",
        {"success": False, "output": None, "error": "driver process exited with status 1"},
    ),
}


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "ending, expected", list(_BASE_EXCEPTIONS.values()), ids=list(_BASE_EXCEPTIONS)
)
def test_what_a_base_exception_out_of_the_method_records(ending, expected):
    """CFG-SBX-6's raise is any `BaseException` but `SystemExit`: each is reported
    by its class name, as an `Exception` is. `SystemExit` ends the child with
    no answer: no code or 0 is an exit 0 without an answer, an integer code
    gives its low 8 bits as the status, and any other code is written to
    stderr and gives status 1."""
    driver = f"""
import asyncio, sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        {ending}
"""
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=30)
    assert _recorded(result) == expected, result
    if "STRAY-exit-text" in ending:
        assert result["stderr"] == "STRAY-exit-text\n"


@pytest.mark.usefixtures("private_temp_root")
def test_closing_descriptor_2_then_raising_still_reports_the_class_name_at_once():
    """A driver that closes descriptor 2 and raises: the failure answer goes to
    the answer channel, not to descriptor 2, so the class name is still
    reported, and the child ends at once, never through interpreter shutdown.
    A non-daemon thread that would run once the main thread is done never
    runs."""
    driver = """
import os, threading, time

def _after_main():
    while threading.main_thread().is_alive():
        time.sleep(0.005)
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "thread-ran"), "w").close()

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        threading.Thread(target=_after_main).start()
        os.close(2)
        raise ValueError("raised with descriptor 2 closed")
"""
    driver_dir = _make_driver_dir(driver)
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    result.pop("duration_ms")
    assert result == {
        "success": False,
        "output": None,
        "error": "driver raised ValueError",
        "exception_class": "ValueError",
        "exception_message": "raised with descriptor 2 closed",
        "transcript": [],
    }
    assert sorted(os.listdir(driver_dir)) == ["driver.py"]


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "ending",
    ['return {"success": True}', 'raise ValueError("raised with the channel closed")'],
    ids=["returns", "raises"],
)
def test_an_answer_descriptor_the_driver_closed_ends_at_once_with_status_1(ending):
    """A driver that finds the answer channel and closes it, then returns or
    raises: the runner cannot write the answer or the failure answer, and the
    child still ends at once with status 1, writing nothing (no traceback): an
    unstructured exit, CFG-SBX-7. The wind-down still runs when the write
    fails: the driver's module-level `TemporaryDirectory` is removed."""
    driver = (
        FIND_ANSWER_FD
        + """
import tempfile

_SCRATCH = tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(__file__)))

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.close(_find_answer_fd())
        ENDING
"""
    ).replace("ENDING", ending)
    driver_dir = _make_driver_dir(driver)
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    result.pop("duration_ms")
    assert result == {
        "success": False,
        "output": None,
        "error": "driver process exited with status 1",
        "stderr": None,
        "transcript": [],
    }
    assert sorted(os.listdir(driver_dir)) == ["driver.py"]


_CALLBACK_DRIVER = """
import atexit, os, sys, tempfile, time

ANSWER = ANSWER_VALUE

# Its removal is an exit callback registered before the driver's own, so it runs
# after it: it shows whether the callbacks after a failing one still run.
_SCRATCH = tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(__file__)))

def _callback():
    CALLBACK

atexit.register(_callback)

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        ENDING
"""


def _callback_driver(callback: str, ending: str) -> str:
    return (
        _CALLBACK_DRIVER.replace("ANSWER_VALUE", repr(ANSWER))
        .replace("CALLBACK", callback)
        .replace("ENDING", ending)
    )


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "callback",
    [
        "raise ValueError('callback failed')",
        "sys.exit(4)",
        "raise KeyboardInterrupt()",
    ],
    ids=["raises_value_error", "calls_sys_exit_4", "raises_keyboard_interrupt"],
)
@pytest.mark.parametrize("ending", ["returns", "raises"])
def test_an_exit_callback_that_raises_does_not_change_what_is_recorded(callback, ending):
    """An exit callback that raises (`SystemExit` and `KeyboardInterrupt`
    included) is skipped: the method's own ending is recorded, and the
    callbacks after it still run (the driver's `TemporaryDirectory` is
    removed)."""
    code, expected = _METHOD_ENDINGS[ending]
    driver_dir = _make_driver_dir(_callback_driver(callback, code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert _recorded(result) == expected, result
    assert sorted(os.listdir(driver_dir)) == ["driver.py"]


# The stated limits of the exit rule (CFG-SBX-6): the exit callbacks are driver
# code, and one that ends the process itself, or never returns, still decides
# how the child ends, whether the method returned or raised.


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize("ending", ["returns", "raises"])
def test_limit_an_exit_callback_that_ends_the_process_sets_the_status(ending):
    """`os._exit(3)` in an exit callback: the child exits 3, which the parent
    judges before any answer, so the call fails as an unstructured exit."""
    code, _ = _METHOD_ENDINGS[ending]
    driver_dir = _make_driver_dir(_callback_driver("os._exit(3)", code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": "driver process exited with status 3",
    }


@pytest.mark.usefixtures("private_temp_root")
def test_a_thread_that_ends_the_process_after_a_raise_never_makes_it_a_success():
    """A driver thread that ends the process with status 0 as soon as the answer
    channel closes, so right after the runner writes its failure answer and
    before the runner's own exit: whichever exit wins, status 0 or 1, the run is
    the raise, recorded by its class name, never a success, and the message is
    never its output."""
    driver = (
        FIND_ANSWER_FD
        + """
import threading

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        fd = _find_answer_fd()

        def _end_once_the_channel_closes():
            while True:
                try:
                    os.fstat(fd)
                except OSError:
                    os._exit(0)

        threading.Thread(target=_end_once_the_channel_closes, daemon=True).start()
        raise ValueError("message with host 10.0.0.1")
"""
    )
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=30)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": "driver raised ValueError",
        "exception_class": "ValueError",
        "exception_message": "message with host 10.0.0.1",
    }


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize(
    "code",
    [
        '#driver-raised {"exception_class": "Forged", "message": "m"}',
        '{"exception_class": "Forged", "message": "m"}',
    ],
    ids=["failure_answer_text", "failure_shaped_json"],
)
def test_sys_exit_with_failure_answer_text_is_an_unstructured_exit(code):
    """`sys.exit(<text>)` writes the text to stderr and ends with status 1: text
    shaped like a failure answer, marker included, is still an unstructured
    exit, never `driver raised Forged`, because only the answer channel is read
    for a raise."""
    driver = f"""
import sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        sys.exit({code!r})
"""
    result = execute_driver_method(_make_driver_dir(driver), "login", {}, timeout=30)
    result.pop("duration_ms")
    assert result == {
        "success": False,
        "output": None,
        "error": "driver process exited with status 1",
        "stderr": code + "\n",
        "transcript": [],
    }


@pytest.mark.usefixtures("private_temp_root")
def test_an_exit_callback_that_ends_with_status_0_after_a_raise_is_never_a_success():
    """`os._exit(0)` in an exit callback after the method raised: the runner writes
    its failure answer only after the wind-down, so the child exits 0 with
    nothing on the answer channel, a failed run with the fixed error, and the
    failure answer is never taken for a returned value."""
    code, _ = _METHOD_ENDINGS["raises"]
    driver_dir = _make_driver_dir(_callback_driver("os._exit(0)", code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": driver_sandbox.ANSWER_MISSING_ERROR,
    }


@pytest.mark.usefixtures("private_temp_root")
@pytest.mark.parametrize("ending", ["returns", "raises"])
def test_limit_an_exit_callback_that_never_returns_holds_the_child_to_the_timeout(ending):
    """An exit callback that sleeps for minutes holds the child until the
    sandbox timeout, which the call then reports."""
    code, _ = _METHOD_ENDINGS[ending]
    driver_dir = _make_driver_dir(_callback_driver("time.sleep(600)", code))
    result = execute_driver_method(driver_dir, "login", {}, timeout=5)
    assert _recorded(result) == {
        "success": False,
        "output": None,
        "error": "Execution timed out after 5s",
    }


# -- context_to_env_vars unit tests --


def test_context_to_env_vars_string():
    result = context_to_env_vars({"HERD_ip": "10.0.0.1"})
    assert result == {"HERD_IP": "10.0.0.1"}


def test_context_to_env_vars_int_and_float():
    result = context_to_env_vars({"HERD_port_count": 48, "HERD_weight": 3.5})
    assert result == {"HERD_PORT_COUNT": "48", "HERD_WEIGHT": "3.5"}


def test_context_to_env_vars_bool():
    result = context_to_env_vars({"HERD_managed": True, "HERD_disabled": False})
    assert result == {"HERD_MANAGED": "true", "HERD_DISABLED": "false"}


def test_context_to_env_vars_none():
    result = context_to_env_vars({"HERD_notes": None})
    assert result == {"HERD_NOTES": ""}


def test_context_to_env_vars_list():
    result = context_to_env_vars({"HERD_tags": ["a", "b", "c"]})
    assert result == {"HERD_TAGS": '["a", "b", "c"]'}


def test_context_to_env_vars_dict():
    result = context_to_env_vars({"HERD_meta": {"foo": 1}})
    assert result == {"HERD_META": '{"foo": 1}'}


def test_context_to_env_vars_empty():
    assert context_to_env_vars({}) == {}


def test_context_to_env_vars_exclude_strips_secrets():
    """Keys in `exclude` are dropped (matched case-insensitively against the
    uppercased env key), so device secrets are not copied into the env."""
    context = {
        "HERD_ip": "10.0.0.1",
        "HERD_login": "admin",
        "HERD_password": "secret",
        "HERD_enable_secret": "topsecret",
    }
    result = context_to_env_vars(context, exclude={"HERD_password", "HERD_enable_secret"})
    assert result == {"HERD_IP": "10.0.0.1", "HERD_LOGIN": "admin"}
    assert "HERD_PASSWORD" not in result
    assert "HERD_ENABLE_SECRET" not in result


def test_context_to_env_vars_exclude_none_keeps_everything():
    """exclude=None (the default) preserves the prior behavior: no stripping."""
    context = {"HERD_ip": "10.0.0.1", "HERD_password": "secret"}
    result = context_to_env_vars(context)
    assert result["HERD_PASSWORD"] == "secret"


def test_context_to_env_vars_keys_uppercased():
    result = context_to_env_vars(
        {
            "HERD_ip": "10.0.0.1",
            "HERD_device_id": "abc",
            "HERD_serial_number": "SN123",
        }
    )
    assert set(result.keys()) == {"HERD_IP", "HERD_DEVICE_ID", "HERD_SERIAL_NUMBER"}


def test_context_to_env_vars_mixed():
    """Full context with all supported types."""
    context = {
        "HERD_ip": "10.0.0.1",
        "HERD_login": "admin",
        "HERD_password": "secret",
        "HERD_port_count": 48,
        "HERD_managed": True,
        "HERD_location": "Santa Clara",
        "HERD_notes": None,
        "HERD_device_id": "abc-123",
        "HERD_device_name": "L1-Edge-01",
        "HERD_connection_type": "Layer 1 Switch",
        "HERD_reservation_id": None,
        "HERD_user_id": "user-456",
    }
    result = context_to_env_vars(context)
    assert result["HERD_IP"] == "10.0.0.1"
    assert result["HERD_LOGIN"] == "admin"
    assert result["HERD_PASSWORD"] == "secret"
    assert result["HERD_PORT_COUNT"] == "48"
    assert result["HERD_MANAGED"] == "true"
    assert result["HERD_LOCATION"] == "Santa Clara"
    assert result["HERD_NOTES"] == ""
    assert result["HERD_DEVICE_ID"] == "abc-123"
    assert result["HERD_DEVICE_NAME"] == "L1-Edge-01"
    assert result["HERD_CONNECTION_TYPE"] == "Layer 1 Switch"
    assert result["HERD_RESERVATION_ID"] == ""
    assert result["HERD_USER_ID"] == "user-456"


# -- Integration test: env vars visible inside subprocess --

ENV_READER = """
import os

class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {
            "env_ip": os.environ.get("HERD_IP", ""),
            "env_device_id": os.environ.get("HERD_DEVICE_ID", ""),
            "env_password": os.environ.get("HERD_PASSWORD", "MISSING"),
            "env_managed": os.environ.get("HERD_MANAGED", ""),
            "env_port_count": os.environ.get("HERD_PORT_COUNT", ""),
            "env_notes": os.environ.get("HERD_NOTES", "MISSING"),
            "context_ip": self.context.get("HERD_ip", ""),
            "context_device_id": self.context.get("HERD_device_id", ""),
            "context_password": self.context.get("HERD_password", "MISSING"),
        }

    def logout(self):
        return {"success": True}

    def connect_ports(self, port_a, port_b):
        return {"success": True}

    def disconnect_ports(self, port_a, port_b):
        return {"success": True}

    def status(self):
        return {"reachable": True}
"""


def test_env_vars_visible_in_subprocess():
    """Non-secret HERD_ context values are available as uppercase env vars in
    the driver subprocess (the observability convenience)."""
    driver_dir = _make_driver_dir(ENV_READER)
    context = {
        "HERD_ip": "10.0.0.1",
        "HERD_device_id": "abc-123",
        "HERD_password": "secret",
        "HERD_managed": True,
        "HERD_port_count": 48,
        "HERD_notes": None,
    }
    result = execute_driver_method(driver_dir, "login", context, timeout=10)
    assert result["success"] is True
    output = result["output"]
    # Env vars (uppercased keys, string values)
    assert output["env_ip"] == "10.0.0.1"
    assert output["env_device_id"] == "abc-123"
    assert output["env_managed"] == "true"
    assert output["env_port_count"] == "48"
    assert output["env_notes"] == ""
    # Context dict still works (original mixed-case keys via JSON file)
    assert output["context_ip"] == "10.0.0.1"
    assert output["context_device_id"] == "abc-123"


def test_password_keys_stripped_from_env_but_kept_in_context():
    """When password_keys is provided, secret values are NOT copied into the
    child env (no /proc/<pid>/environ exposure), but the driver still receives
    them via the context temp file so it can authenticate."""
    driver_dir = _make_driver_dir(ENV_READER)
    context = {
        "HERD_ip": "10.0.0.1",
        "HERD_device_id": "abc-123",
        "HERD_password": "secret",
    }
    result = execute_driver_method(
        driver_dir,
        "login",
        context,
        timeout=10,
        password_keys={"HERD_password"},
    )
    assert result["success"] is True
    output = result["output"]
    # Secret is absent from the env (default "MISSING" sentinel comes back).
    assert output["env_password"] == "MISSING"
    # Non-secret env vars are unaffected.
    assert output["env_ip"] == "10.0.0.1"
    # The driver still gets the password from the context dict.
    assert output["context_password"] == "secret"


# -- Every process the run started ends with it (issue #1407) --
#
# These run real children. GROUP_DRIVER starts one grandchild (a Python process
# that ignores SIGTERM and sleeps, its command line marked `herd1407-grandchild`)
# and records its own pid, group, and session, and the grandchild's pid and start
# time, to a file, then ends the way `HERD_mode` says. The start time lets a test
# tell the grandchild from a later process that reuses its pid.

GROUP_DRIVER = """
import json
import os
import signal
import subprocess
import sys
import time

_GRANDCHILD = [
    sys.executable,
    "-I",
    "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)",
    "herd1407-grandchild",
]


def _start_time(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[19])


class Driver:
    def __init__(self, context):
        self.context = context

    def run(self):
        mode = self.context["HERD_mode"]
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        streams = {"stdin": subprocess.DEVNULL}
        if mode != "hold_pipes":
            streams.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        grandchild = subprocess.Popen(
            _GRANDCHILD, start_new_session=(mode == "escape"), **streams
        )
        record = {
            "child": os.getpid(),
            "pgid": os.getpgrp(),
            "sid": os.getsid(0),
            "grandchild": grandchild.pid,
            "grandchild_start": _start_time(grandchild.pid),
        }
        path = self.context["HERD_record"]
        with open(path + ".tmp", "w") as f:
            json.dump(record, f)
        os.replace(path + ".tmp", path)
        if mode == "hang":
            time.sleep(120)
        if mode == "raise":
            raise RuntimeError("helper left behind at 10.9.9.9")
        if mode == "die":
            os.kill(os.getpid(), signal.SIGKILL)
        return {"ok": True}
"""

# Generous: a passing run sees every condition within milliseconds; the bound
# only ends a failing run.
_WITHIN_SECONDS = 30.0


def _proc_state(pid: int, start_time: int) -> str:
    """'gone', 'zombie', or 'alive' for the process `pid` that started at
    `start_time` (clock ticks after boot, /proc/<pid>/stat field 22)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "gone"
    try:
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return "gone"
    if int(fields[19]) != start_time:
        return "gone"  # the pid now names another process
    return "zombie" if fields[0] == "Z" else "alive"


def _wait_until_gone(pid: int, start_time: int) -> str:
    """Poll until the process is gone (killed AND reaped by whoever adopted it),
    or the bound passes; return the last state seen."""
    deadline = time.monotonic() + _WITHIN_SECONDS
    while (state := _proc_state(pid, start_time)) != "gone" and time.monotonic() < deadline:
        time.sleep(0.01)
    return state


def _wait_for_record(path: str) -> dict:
    deadline = time.monotonic() + _WITHIN_SECONDS
    while not os.path.exists(path):
        assert time.monotonic() < deadline, "the driver never wrote its record"
        time.sleep(0.01)
    with open(path) as f:
        return json.load(f)


def _assert_child_reaped(child_pid: int) -> None:
    """The sandbox child is no longer a child of this process: it was reaped,
    so it is neither running nor a zombie."""
    with pytest.raises(ChildProcessError):
        os.waitpid(child_pid, os.WNOHANG)


def _cleanup(record_path: str) -> None:
    """Kill whatever a test's run left alive, even when the test failed."""
    if not os.path.exists(record_path):
        return
    with open(record_path) as f:
        record = json.load(f)
    with contextlib.suppress(ChildProcessError):
        if os.waitpid(record["child"], os.WNOHANG) == (0, 0):
            os.kill(record["child"], signal.SIGKILL)
            os.waitpid(record["child"], 0)
    if _proc_state(record["grandchild"], record["grandchild_start"]) == "alive":
        with contextlib.suppress(ProcessLookupError):
            os.kill(record["grandchild"], signal.SIGKILL)
    _wait_until_gone(record["grandchild"], record["grandchild_start"])


@pytest.fixture
def group_run(tmp_path):
    """(driver dir, context for a mode, record path); cleans up after the test. The
    drivers fork, which the shipped settings allow whatever the host's process count:
    RLIMIT_NPROC is off by default (issue #1747)."""
    driver_dir = _make_driver_dir(GROUP_DRIVER)
    record_path = str(tmp_path / "record.json")

    def context(mode: str) -> dict:
        return {"HERD_mode": mode, "HERD_record": record_path}

    yield driver_dir, context, record_path
    _cleanup(record_path)


def _spy_on_group_kills(monkeypatch) -> list[tuple[int, int, bool]]:
    """Record every os.killpg call as (group id, signal, child reaped yet), then
    pass it on. 'Reaped' is read for the process whose pid is the group id."""
    real_killpg = os.killpg
    calls: list[tuple[int, int, bool]] = []

    def spy(pgid, sig):
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            reaped = False
        except ChildProcessError:
            reaped = True
        calls.append((pgid, sig, reaped))
        real_killpg(pgid, sig)

    monkeypatch.setattr(driver_sandbox.os, "killpg", spy)
    return calls


_ENDINGS = {
    # mode: (timeout, the result's expected (success, error, output))
    "return": (20, (True, None, {"ok": True})),
    "hold_pipes": (20, (True, None, {"ok": True})),
    "raise": (20, (False, "driver raised RuntimeError", None)),
    "die": (20, (False, "driver killed by signal 9 (likely a resource limit)", None)),
    "hang": (5, (False, "Execution timed out after 5s", None)),
}


@pytest.mark.parametrize(
    "mode",
    list(_ENDINGS),
    ids=[
        "exit-0",
        "exit-0-helper-holds-the-pipes",
        "exit-1-driver-raised",
        "killed-by-a-signal",
        "timeout-driver-ignores-sigterm",
    ],
)
def test_no_process_the_run_started_outlives_it(group_run, monkeypatch, mode):
    """For each way the child can end, the grandchild it started is gone (killed
    and reaped) once the call returns, the child is reaped, and every group kill
    went to the child's own group, as SIGKILL, before the child was reaped (the
    order that rules out a reused id). The result is the one an honest run of the
    same ending gets: a helper holding the pipes no longer turns a successful
    call into a timeout, and the driver's text never reaches `error`."""
    driver_dir, context, record_path = group_run
    timeout, (success, error, output) = _ENDINGS[mode]
    kills = _spy_on_group_kills(monkeypatch)

    result = execute_driver_method(driver_dir, "run", context(mode), timeout=timeout)

    record = _wait_for_record(record_path)
    assert (result["success"], result["error"], result["output"]) == (success, error, output)
    assert _wait_until_gone(record["grandchild"], record["grandchild_start"]) == "gone"
    _assert_child_reaped(record["child"])
    assert kills, "no group kill was sent"
    assert all(call == (record["child"], signal.SIGKILL, False) for call in kills), kills
    # The exit watcher was joined before the call returned.
    watchers = [t for t in threading.enumerate() if t.name == driver_sandbox._WATCHER_THREAD_NAME]
    assert watchers == []


@pytest.mark.timeout(30)
def test_the_child_is_killed_even_if_the_group_kill_does_nothing(group_run, monkeypatch):
    """Belt and braces: at the timeout the child itself is sent SIGKILL besides
    its group, so a group kill that did nothing (here stubbed out) cannot leave
    the call waiting on a child that ignores SIGTERM. Without that kill the call
    would end only when the driver's 120 second sleep does; the duration bound
    (far below the sleep, far above the 3 second timeout) and the 30 second
    marker make that fail fast. The grandchild survives the stub; the fixture
    kills it."""
    driver_dir, context, record_path = group_run
    monkeypatch.setattr(driver_sandbox, "_kill_group", lambda pgid: None)
    result = execute_driver_method(driver_dir, "run", context("hang"), timeout=3)
    assert result["error"] == "Execution timed out after 3s"
    assert result["duration_ms"] < 30_000
    record = _wait_for_record(record_path)
    _assert_child_reaped(record["child"])


def test_child_leads_its_own_session_and_group(group_run):
    """The child is a session leader: its group and session ids are its pid, not
    this process's group, so a kill of its group can never reach the service."""
    driver_dir, context, record_path = group_run
    result = execute_driver_method(driver_dir, "run", context("return"), timeout=20)
    assert result["success"] is True, result
    record = _wait_for_record(record_path)
    assert record["pgid"] == record["sid"] == record["child"]
    assert record["pgid"] != os.getpgrp()


class _Interrupted(BaseException):
    """Raised in the parent between the spawn and the reap, standing in for a
    KeyboardInterrupt or any error the parent hits while it waits."""


@pytest.mark.parametrize("mode", ["return", "hang"], ids=["child-exited", "child-running"])
def test_an_exception_in_the_parent_after_the_spawn_still_kills_the_group(
    group_run, monkeypatch, mode
):
    """An exception raised in the parent while it waits on the child (here from
    `_collect`, once the grandchild exists) propagates, and on its way out the
    group is killed and the child reaped, whether the child had exited already
    or was still running."""
    driver_dir, context, record_path = group_run

    def interrupted_collect(proc, exit_r, pgid, deadline):
        _wait_for_record(record_path)
        raise _Interrupted

    monkeypatch.setattr(driver_sandbox, "_collect", interrupted_collect)
    with pytest.raises(_Interrupted):
        execute_driver_method(driver_dir, "run", context(mode), timeout=60)

    record = _wait_for_record(record_path)
    assert _wait_until_gone(record["grandchild"], record["grandchild_start"]) == "gone"
    _assert_child_reaped(record["child"])


def test_the_exit_watcher_is_joined_before_the_call_returns(monkeypatch):
    """The exit watcher is joined before the child is reaped, so it can never
    wait on a pid that a later process reuses. The watcher is held back for half
    a second (the injected fault that opens the window) and the parent raises
    before it sees the exit; the call must still not return while it runs.

    The hold is a fixed sleep, not a gate, by necessity: with the join, the call
    returns only after the watcher ends, so whatever releases the watcher must
    fire inside the call, before the join; without the join, that same release
    would let the watcher end before the check below, and the test could not
    tell the two apart. A gate released by the test after the call returns would
    deadlock the correct code. The sleep only widens the window; no assertion
    reads a clock."""
    real_watch = driver_sandbox._watch_exit

    def late_watch(handoff, exit_w):
        time.sleep(0.5)
        real_watch(handoff, exit_w)

    def interrupted_collect(proc, exit_r, pgid, deadline):
        raise _Interrupted

    monkeypatch.setattr(driver_sandbox, "_watch_exit", late_watch)
    monkeypatch.setattr(driver_sandbox, "_collect", interrupted_collect)
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    with pytest.raises(_Interrupted):
        execute_driver_method(driver_dir, "login", {}, timeout=20)
    watchers = [t for t in threading.enumerate() if t.name == driver_sandbox._WATCHER_THREAD_NAME]
    assert watchers == []


async def test_a_cancelled_caller_does_not_leave_the_group_running(group_run):
    """Callers run the sandbox on a worker thread. Cancelling the awaiting task
    does not stop that thread: the call runs on to its timeout, which kills the
    group and reaps the child, as without the cancellation."""
    driver_dir, context, record_path = group_run
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as pool:
        call = loop.run_in_executor(
            pool,
            functools.partial(execute_driver_method, driver_dir, "run", context("hang"), timeout=3),
        )
        await asyncio.to_thread(_wait_for_record, record_path)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        # Leaving the block waits for the worker thread, so the call has ended.
    record = _wait_for_record(record_path)
    assert _wait_until_gone(record["grandchild"], record["grandchild_start"]) == "gone"
    _assert_child_reaped(record["child"])


def test_limit_a_grandchild_in_a_session_of_its_own_survives(group_run):
    """The documented limit, recorded as a fact: a process that leaves the
    child's group (here a new session, as a self-daemonizing helper makes) is
    not killed by the group kill. It holds neither pipe, so the call itself ends
    normally. The fixture kills it."""
    driver_dir, context, record_path = group_run
    result = execute_driver_method(driver_dir, "run", context("escape"), timeout=20)
    assert result["success"] is True, result
    record = _wait_for_record(record_path)
    _assert_child_reaped(record["child"])
    assert _proc_state(record["grandchild"], record["grandchild_start"]) == "alive"


HONEST_DRIVER = """
import sys

class Driver:
    def __init__(self, context):
        pass

    def login(self):
        sys.stderr.buffer.write(_STDERR_BYTES)
        sys.stderr.buffer.flush()
        return {"success": True, "text": "x\\r\\ny"}
"""

# What the honest driver writes to stderr: both newline forms `text=True`
# translates, and a non-ASCII letter in UTF-8 (u with diaeresis).
_HONEST_STDERR = b"a\r\nb\rc Z\xc3\xbcrich\n"
HONEST_DRIVER = HONEST_DRIVER.replace("_STDERR_BYTES", repr(_HONEST_STDERR))


def _reference_run(stream: str, data: bytes) -> subprocess.CompletedProcess:
    """What `subprocess.run(text=True)`, the sandbox's old spawn, makes of a child
    that writes `data` to `stream`, decoded in this process's locale."""
    script = f"import sys; sys.{stream}.buffer.write({data!r})"
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)


def test_an_honest_driver_gets_the_same_result_as_before():
    """An honest driver's result has the shape subprocess.run(text=True) gave it:
    stdout parsed as JSON, stderr decoded in the locale's encoding with universal
    newlines (CRLF and CR become LF), non-ASCII text intact, no error, an empty
    transcript. The expected stderr is also what subprocess.run(text=True) makes
    of the same bytes here, so the comparison is with the old spawn, not with a
    hand-written decoding (a UTF-8 locale is assumed, as on this host and CI)."""
    expected_stderr = "a\nb\nc Z" + chr(0xFC) + "rich\n"
    assert _reference_run("stderr", _HONEST_STDERR).stderr == expected_stderr
    driver_dir = _make_driver_dir(HONEST_DRIVER)
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    duration = result.pop("duration_ms")
    assert isinstance(duration, int) and duration >= 0
    assert result == {
        "success": True,
        "output": {"success": True, "text": "x\r\ny"},
        "error": None,
        "stderr": expected_stderr,
        "transcript": [],
    }


INVALID_TEXT_DRIVER = (
    FIND_ANSWER_FD
    + """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        os.write(_find_answer_fd(), b"\\xff\\n")
        os._exit(0)
"""
)


def test_output_that_is_not_valid_text_raises_as_subprocess_run_did():
    """An answer channel whose bytes are not valid in the locale's encoding makes
    `execute_driver_method` raise UnicodeDecodeError, the error
    subprocess.run(text=True) raised for the same byte: stdout is decoded
    strictly. Only something other than the runner can put such a byte there
    (the runner's JSON is ASCII); this driver writes it to the channel itself.
    The error names the place, the reason, and how many bytes there were, and holds
    none of them (CFG-SBX-13); on the run path
    `run_driver_action` records it as `execution failed: UnicodeDecodeError`
    (`_fail_run_unexpected`)."""
    with pytest.raises(UnicodeDecodeError) as reference:
        _reference_run("stdout", b"\xff\n")
    driver_dir = _make_driver_dir(INVALID_TEXT_DRIVER)
    with pytest.raises(UnicodeDecodeError) as raised:
        execute_driver_method(driver_dir, "login", {}, timeout=20)
    ours, theirs = raised.value, reference.value
    assert ours.encoding == theirs.encoding
    assert ours.reason.startswith(f"{theirs.reason} (") and ours.reason.endswith(" bytes in all)")
    assert ours.end - ours.start == theirs.end - theirs.start == 1
    assert (ours.object, ours.__context__, ours.__cause__) == (b"", None, None)


INVALID_STRAY_BYTES_DRIVER = """
import os, subprocess, sys

class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        sys.stdout.buffer.write(b"out \\xff\\n")
        sys.stdout.buffer.flush()
        os.write(2, b"err \\xfe\\n")
        subprocess.run(
            [sys.executable, "-c", "import os; os.write(1, b'helper \\\\xfd\\\\n')"],
            check=True,
        )
        return {"success": False, "reachable": False}
"""


def test_stray_bytes_that_are_not_valid_text_never_fail_the_call():
    """Bytes that are not valid text on stderr (written there, or to stdout, by
    the driver or a process it starts) are replaced with U+FFFD in the `stderr`
    key; the call still answers the method's return value (issue #1701)."""
    driver_dir = _make_driver_dir(INVALID_STRAY_BYTES_DRIVER)
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    assert result["success"] is True
    assert result["output"] == {"success": False, "reachable": False}
    assert result["stderr"] == "out \ufffd\nerr \ufffd\nhelper \ufffd\n"


def test_child_spawn_starts_a_new_session_without_preexec_fn(monkeypatch):
    """The child is started by Popen with start_new_session (the session is made
    in the child before exec, so before any kill) and no preexec_fn, which is not
    safe in the threads the sandbox runs on (#307). What Popen itself receives is
    also the command of CFG-SBX-1 and the environment of CFG-SBX-3, exactly: the
    tests that stub `_run_child` see only what reaches that function, so a spawn
    that widened the environment there (`{**os.environ, **env}`) passed them."""
    real_popen = driver_sandbox.subprocess.Popen
    seen = []

    def spy(cmd, *args, **kwargs):
        seen.append((list(cmd), kwargs))
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox.subprocess, "Popen", spy)
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    assert result["success"] is True, result
    assert len(seen) == 1
    cmd, kwargs = seen[0]
    assert cmd[:6] == ["python", "-I", "-B", driver_sandbox._RUNNER_PATH, driver_dir, "login"]
    assert len(cmd) == 7  # plus the context file; no kwargs file
    assert os.path.basename(cmd[6]).startswith("herd_ctx_")
    assert set(kwargs["env"]) == {"PATH", "HERD_TRANSCRIPT_PATH", "HERD_SANDBOX_RLIMITS"}
    assert kwargs["start_new_session"] is True
    assert kwargs.get("preexec_fn") is None


def test_the_deadline_is_the_timeout_from_the_spawn(monkeypatch):
    """The read gives up `timeout` seconds after the spawn: the deadline handed
    to `_collect` is within a second of now plus the timeout, and never past it.
    No duration is measured, so the bound holds on any host speed."""
    real_collect = driver_sandbox._collect
    seen = []

    def spy(proc, exit_r, pgid, deadline):
        seen.append(deadline - time.monotonic())
        return real_collect(proc, exit_r, pgid, deadline)

    monkeypatch.setattr(driver_sandbox, "_collect", spy)
    driver_dir = _make_driver_dir(VALID_L1_DRIVER)
    result = execute_driver_method(driver_dir, "login", {}, timeout=20)
    assert result["success"] is True, result
    assert len(seen) == 1
    assert 19 < seen[0] <= 20


def _open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_no_descriptor_or_thread_is_left_after_any_ending(monkeypatch, tmp_path):
    """Every ending (exit 0, exit 0 with a helper holding the pipes, a raised
    driver exception, death by a signal, the timeout, and an exception in the
    parent) closes every descriptor the call opened (both output pipes and both
    ends of the exit pipe) and leaves no thread behind. One round of every ending
    warms up whatever opens a descriptor once; two more rounds must leave the
    counts where they were."""
    driver_dir = _make_driver_dir(GROUP_DRIVER)
    records: list[str] = []
    endings = [("return", 20), ("hold_pipes", 20), ("raise", 20), ("die", 20), ("hang", 1)]

    def interrupted_collect(proc, exit_r, pgid, deadline):
        raise _Interrupted

    def one_round(tag: str) -> None:
        for mode, timeout in endings:
            record = str(tmp_path / f"{tag}-{mode}.json")
            records.append(record)
            context = {"HERD_mode": mode, "HERD_record": record}
            execute_driver_method(driver_dir, "run", context, timeout=timeout)
        record = str(tmp_path / f"{tag}-interrupted.json")
        records.append(record)
        with monkeypatch.context() as patch:
            patch.setattr(driver_sandbox, "_collect", interrupted_collect)
            with pytest.raises(_Interrupted):
                execute_driver_method(
                    driver_dir, "run", {"HERD_mode": "return", "HERD_record": record}, timeout=20
                )

    try:
        one_round("warm-up")
        descriptors, threads = _open_descriptors(), threading.active_count()
        one_round("first")
        one_round("second")
        assert (_open_descriptors(), threading.active_count()) == (descriptors, threads)
    finally:
        for record in records:
            _cleanup(record)


def test_kill_group_refuses_this_process_group_and_ids_below_two(monkeypatch):
    """`_kill_group` never signals the service's own group, 0 (which means the
    caller's group), 1, or a negative id; any other id gets SIGKILL."""
    calls = []
    monkeypatch.setattr(driver_sandbox.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
    for refused in (os.getpgrp(), 0, 1, -1):
        driver_sandbox._kill_group(refused)
    assert calls == []
    other = os.getpgrp() + 1
    driver_sandbox._kill_group(other)
    assert calls == [(other, signal.SIGKILL)]


def _sh_child(script: str, *, timeout: float, text: bool = False):
    return driver_sandbox._run_child(
        ["sh", "-c", script], env={"PATH": os.environ["PATH"]}, timeout=timeout, text=text
    )


def _sh_with_helper(out, then: str) -> str:
    """An sh script that starts a background `sleep` (in sh's process group, its
    stdout the child's), first records sh's and the sleep's pid and start time
    to `out`, so a test that fails at any point can still kill both, then runs
    `then`."""
    record = (
        'echo $$ $(cut -d" " -f22 /proc/$$/stat) $! $(cut -d" " -f22 /proc/$!/stat)'
        f" > {out}.tmp && mv {out}.tmp {out}"
    )
    return f"sleep 120 & {record}; {then}"


def _sh_record(out) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """((sh pid, start), (helper pid, start)) from the record, or None."""
    if not out.exists():
        return None
    sh_pid, sh_start, helper_pid, helper_start = (int(v) for v in out.read_text().split())
    return (sh_pid, sh_start), (helper_pid, helper_start)


def _kill_sh_leftovers(out) -> None:
    """Kill the recorded sh and its helper if either is still alive, and reap
    the sh if it is still this process's child."""
    record = _sh_record(out)
    if record is None:
        return
    for pid, start in record:
        if _proc_state(pid, start) == "alive":
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(record[0][0], 0)
    _wait_until_gone(*record[1])


def test_run_child_bytes_mode_returns_when_a_helper_holds_the_pipes(tmp_path):
    """`_run_child` as the pip install uses it (bytes): a child that exits 0 with
    a background helper still holding stdout returns at once with its output,
    and the helper is killed with the group."""
    out = tmp_path / "record"
    try:
        result = _sh_child(_sh_with_helper(out, "echo done"), timeout=20)
        assert result.returncode == 0
        assert (result.stdout, result.stderr) == (b"done\n", b"")
        _sh, helper = _sh_record(out)
        assert _wait_until_gone(*helper) == "gone"
    finally:
        _kill_sh_leftovers(out)


def test_run_child_timeout_kills_the_group_and_raises(tmp_path):
    """At the timeout `_run_child` kills the group, reaps the child, and raises
    subprocess.TimeoutExpired, as subprocess.run did, for the pip install too."""
    out = tmp_path / "record"
    try:
        with pytest.raises(driver_sandbox.subprocess.TimeoutExpired) as raised:
            _sh_child(_sh_with_helper(out, "wait"), timeout=2)
        assert raised.value.timeout == 2
        (sh_pid, _sh_start), helper = _sh_record(out)
        assert _wait_until_gone(*helper) == "gone"
        _assert_child_reaped(sh_pid)
    finally:
        _kill_sh_leftovers(out)
