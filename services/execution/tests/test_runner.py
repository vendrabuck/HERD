"""Tests for _runner.py: standalone subprocess entry point for driver execution."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests._stray_output_cases import RUNNER_CASES, driver_source

RUNNER_PATH = str(Path(__file__).resolve().parent.parent / "app" / "services" / "_runner.py")

# Every test here makes its temporary files in a root of its own, which must hold no
# leftovers when it ends (conftest.py).
pytestmark = pytest.mark.usefixtures("private_temp_root")


def _make_driver_dir(driver_code: str) -> tempfile.TemporaryDirectory:
    """Create a temp dir with a driver.py file."""
    tmpdir = tempfile.TemporaryDirectory()
    driver_py = Path(tmpdir.name) / "driver.py"
    driver_py.write_text(driver_code)
    return tmpdir


BASIC_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self):
        return {"success": True, "message": "logged in"}
    def logout(self):
        return {"success": True}
    def status(self):
        return {"reachable": True}
    def connect_ports(self, port_a, port_b):
        return {"connected": [port_a, port_b]}
    def disconnect_ports(self, port_a, port_b):
        return {"disconnected": [port_a, port_b]}
"""

FAILING_DRIVER = """
class Driver:
    def __init__(self, context):
        raise ValueError("Init failed")
"""


@pytest.fixture(autouse=True)
def _restore_sys_path():
    """main() puts the driver directory on sys.path (issue #1180); the
    in-process tests below must not leave a temporary directory there."""
    saved = list(sys.path)
    yield
    sys.path[:] = saved


def _run_runner(args: list[str], timeout: int = 10) -> subprocess.CompletedProcess:
    # Started the way the sandbox starts it (driver_sandbox.execute_driver_method):
    # isolated mode, no bytecode written.
    return subprocess.run(
        [sys.executable, "-I", "-B", RUNNER_PATH, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_runner_insufficient_args():
    result = _run_runner([])
    assert result.returncode == 1
    assert "Usage" in result.stderr


def test_runner_login_action():
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx = {"device_id": "test-123", "ip": "10.0.0.1"}
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps(ctx))
        result = _run_runner([tmpdir.name, "login", str(ctx_file)])
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["success"] is True
    assert output["message"] == "logged in"


def test_runner_status_action():
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({"device_id": "d1"}))
        result = _run_runner([tmpdir.name, "status", str(ctx_file)])
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["reachable"] is True


def test_runner_connect_ports_with_args():
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        kwargs_file = Path(tmpdir.name) / "kwargs.json"
        kwargs_file.write_text(json.dumps({"port_a": "1/0/1", "port_b": "1/0/2"}))
        result = _run_runner([tmpdir.name, "connect_ports", str(ctx_file), str(kwargs_file)])
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["connected"] == ["1/0/1", "1/0/2"]


def test_runner_disconnect_ports_with_args():
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        kwargs_file = Path(tmpdir.name) / "kwargs.json"
        kwargs_file.write_text(json.dumps({"port_a": "a", "port_b": "b"}))
        result = _run_runner([tmpdir.name, "disconnect_ports", str(ctx_file), str(kwargs_file)])
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["disconnected"] == ["a", "b"]


def test_runner_l2_add_to_vlan_subprocess():
    l2_driver = """
class Driver:
    def __init__(self, context):
        self.context = context
    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        return {"port": port, "vlan_id": vlan_id, "tag": tag}
"""
    tmpdir = _make_driver_dir(l2_driver)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        kwargs_file = Path(tmpdir.name) / "kwargs.json"
        kwargs_file.write_text(json.dumps({"port": "eth6", "vlan_id": 200, "tag": "tagged"}))
        result = _run_runner([tmpdir.name, "add_to_vlan", str(ctx_file), str(kwargs_file)])
    assert result.returncode == 0
    output = json.loads(result.stdout)
    assert output["port"] == "eth6"
    assert output["vlan_id"] == 200


def test_runner_invalid_driver_path():
    with tempfile.NamedTemporaryFile(suffix=".json", mode="w") as ctx_file:
        ctx_file.write("{}")
        ctx_file.flush()
        result = _run_runner(["/nonexistent/path", "login", ctx_file.name])
    assert result.returncode == 1


def test_runner_invalid_context_file():
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        result = _run_runner([tmpdir.name, "login", "/nonexistent/context.json"])
    assert result.returncode == 1


def test_runner_driver_init_exception():
    tmpdir = _make_driver_dir(FAILING_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        result = _run_runner([tmpdir.name, "login", str(ctx_file)])
    assert result.returncode == 1
    assert "Init failed" in result.stdout


# --- _put_package_on_path (issue #1180) ---


def test_put_package_on_path_inserts_package_right_after_the_runner_dir(monkeypatch):
    """The package directory goes directly after the runner directory, ahead of
    the standard library, and no _deps entry is added when there is none."""
    from app.services import _runner

    with tempfile.TemporaryDirectory() as driver_dir:
        monkeypatch.setattr(sys, "path", [_runner._RUNNER_DIR, "/stdlib", "/site"])
        _runner._put_package_on_path(driver_dir)
        assert sys.path == [_runner._RUNNER_DIR, driver_dir, "/stdlib", "/site"]


def test_put_package_on_path_adds_deps_after_the_package(monkeypatch):
    """With a _deps directory, it follows the package directory, the order
    PYTHONPATH="<driver>:<driver>/_deps" used to give."""
    from app.services import _runner

    with tempfile.TemporaryDirectory() as driver_dir:
        deps_dir = str(Path(driver_dir) / "_deps")
        Path(deps_dir).mkdir()
        monkeypatch.setattr(sys, "path", ["/first", _runner._RUNNER_DIR, "/stdlib"])
        _runner._put_package_on_path(driver_dir)
        assert sys.path == ["/first", _runner._RUNNER_DIR, driver_dir, deps_dir, "/stdlib"]


# --- In-process tests for coverage of _runner.main() ---


def test_runner_main_insufficient_args():
    """main() exits with code 1 when fewer than 4 args are provided."""
    from app.services._runner import main

    with (
        tempfile.TemporaryDirectory() as tmpdir,
        pytest.raises(SystemExit) as exc_info,
    ):
        sys.argv = ["_runner.py", tmpdir]
        main()
    assert exc_info.value.code == 1


def _run_main(argv: list[str]):
    """Call main() in process with argv and return its answer, the value the
    child would write to the answer channel. Nothing is claimed or redirected:
    main() itself writes nothing to stdout (issue #1701)."""
    from app.services._runner import main

    old_argv = sys.argv
    sys.argv = argv
    try:
        return main()
    finally:
        sys.argv = old_argv


def test_runner_main_login(capsys):
    """main() loads the driver, calls login, and returns its answer without
    writing anything to stdout itself."""
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({"device_id": "d1"}))
        answer = _run_main(["_runner.py", tmpdir.name, "login", str(ctx_file)])
    assert answer == {"success": True, "message": "logged in"}
    assert capsys.readouterr().out == ""


def test_runner_main_connect_ports():
    """main() passes method_kwargs to connect_ports."""
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        kwargs_file = Path(tmpdir.name) / "kwargs.json"
        kwargs_file.write_text(json.dumps({"port_a": "0/1/1", "port_b": "0/1/2"}))
        answer = _run_main(
            ["_runner.py", tmpdir.name, "connect_ports", str(ctx_file), str(kwargs_file)]
        )
    assert answer == {"connected": ["0/1/1", "0/1/2"]}


def test_runner_main_status_no_ports():
    """main() calls status without port args."""
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        answer = _run_main(["_runner.py", tmpdir.name, "status", str(ctx_file)])
    assert answer == {"reachable": True}


def test_runner_main_l2_add_to_vlan():
    """main() passes L2 method_kwargs to add_to_vlan."""
    l2_driver = """
class Driver:
    def __init__(self, context):
        self.context = context
    def add_to_vlan(self, port, vlan_id, tag="tagged"):
        return {"port": port, "vlan_id": vlan_id, "tag": tag}
"""
    tmpdir = _make_driver_dir(l2_driver)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        kwargs_file = Path(tmpdir.name) / "kwargs.json"
        kwargs_file.write_text(json.dumps({"port": "eth1", "vlan_id": 100, "tag": "tagged"}))
        answer = _run_main(
            ["_runner.py", tmpdir.name, "add_to_vlan", str(ctx_file), str(kwargs_file)]
        )
    assert answer == {"port": "eth1", "vlan_id": 100, "tag": "tagged"}


# --- __config_schema__ sentinel (_runner.py 58-65) ---


def test_runner_config_schema_returns_published_schema():
    """The __config_schema__ sentinel reads the classmethod on the Driver class
    (never instantiating it) and returns has_schema True with the schema."""
    driver = """
class Driver:
    def __init__(self, context):
        raise RuntimeError("config_schema must not instantiate the driver")

    @classmethod
    def config_schema(cls):
        return {"type": "object", "properties": {"commands": {"type": "array"}}}
"""
    tmpdir = _make_driver_dir(driver)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        result = _run_main(["_runner.py", tmpdir.name, "__config_schema__", str(ctx_file)])
    assert result["has_schema"] is True
    assert result["schema"]["properties"]["commands"]["type"] == "array"


def test_runner_config_schema_absent_returns_no_schema():
    """A driver without a config_schema classmethod yields has_schema False and a
    null schema, and the driver is still never instantiated."""
    tmpdir = _make_driver_dir(BASIC_DRIVER)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text(json.dumps({}))
        result = _run_main(["_runner.py", tmpdir.name, "__config_schema__", str(ctx_file)])
    assert result["has_schema"] is False
    assert result["schema"] is None


# --- the answer channel and the failure answer, in a real child (issue #1701) ---

# A rich answer, so "equal" means equal: nested, falsy values, every JSON type.
ANSWER = {
    "success": False,
    "reachable": False,
    "error": "device refused",
    "instance_ref": "inst-1",
    "items": [1, "two", None, 3.5, {"nested": True}],
}


def _run_driver(driver_code: str, action: str, timeout: int = 60):
    """Run `action` of `driver_code` through the runner in a real child."""
    tmpdir = _make_driver_dir(driver_code)
    with tmpdir:
        ctx_file = Path(tmpdir.name) / "context.json"
        ctx_file.write_text("{}")
        return _run_runner([tmpdir.name, action, str(ctx_file)], timeout=timeout)


def _failure_answer(result: subprocess.CompletedProcess):
    """What the parent reads from a child that raised: the status is 1 and the
    whole of stdout, the answer channel, is the runner's failure answer."""
    from app.services.driver_sandbox import _parse_driver_exception

    assert result.returncode == 1, result.stderr[-2000:]
    return _parse_driver_exception(result.stdout)


def test_runner_main_guard_prints_error_and_exits_one():
    """Run as the sandbox runs it, a driver that raises makes the child exit 1
    with its failure answer on stdout, the answer channel: the marker, one JSON
    object {exception_class, message}, and a newline; and nothing of the
    runner's own on stderr."""
    result = _run_driver(FAILING_DRIVER, "login")
    assert result.returncode == 1
    assert result.stdout == (
        "#driver-raised "
        + json.dumps({"exception_class": "ValueError", "message": "Init failed"})
        + "\n"
    )
    assert result.stderr == ""


def test_the_runner_and_the_parent_hold_the_same_failure_answer_marker():
    """The marker is written by the runner and matched by the parent; the two
    copies are one text, and no JSON text can start with it."""
    from app.services import _runner, driver_sandbox

    assert _runner.FAILURE_ANSWER_MARKER == driver_sandbox.FAILURE_ANSWER_MARKER
    assert _runner.FAILURE_ANSWER_MARKER == "#driver-raised "


@pytest.mark.parametrize("case", RUNNER_CASES, ids=lambda c: c.name)
def test_stray_output_never_reaches_the_answer(case):
    """Whatever the driver, a library, a thread, or a process it starts writes,
    stdout holds exactly the encoded answer and nothing else, and the stray
    text is on stderr exactly when the case keeps it (`StrayCase.kept`)."""
    result = _run_driver(driver_source(case, {"login": ANSWER}), "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout == json.dumps(ANSWER) + "\n"
    assert json.loads(result.stdout) == ANSWER
    assert case.marker not in result.stdout
    assert (case.marker in result.stderr) is case.kept


@pytest.mark.parametrize("case", RUNNER_CASES, ids=lambda c: c.name)
def test_stray_output_then_a_raise_still_answers_the_class_name(case):
    """A driver that writes stray text and then raises: the child exits 1 and
    stdout holds exactly the runner's failure answer, whatever the driver, a
    library, a thread, or a process it starts wrote, because none of them can
    reach the answer channel. Text still in a Python stream's buffer is flushed
    to stderr, so the log keeps it; the text a case keeps is the same as when
    its method returns."""
    result = _run_driver(driver_source(case, {}, raises=("login",)), "login")
    assert _failure_answer(result) == ("ValueError", "raised after stray output")
    assert case.marker not in result.stdout
    assert (case.marker in result.stderr) is case.kept


ATEXIT_PRINTING_DRIVER = """
import atexit
atexit.register(lambda: print("STRAY-atexit"))

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"ok": True}
    def logout(self):
        raise ValueError("raised after registering a handler")
"""


def test_an_exit_callback_runs_once_when_the_method_raises():
    """On a raise the exit callbacks run too, once: their text is on stderr and
    the failure answer is untouched."""
    result = _run_driver(ATEXIT_PRINTING_DRIVER, "logout")
    assert _failure_answer(result) == ("ValueError", "raised after registering a handler")
    assert result.stderr == "STRAY-atexit\n"


def test_an_exit_callback_runs_once_when_the_method_returns():
    """On the success path the exit callbacks run too, once: their text is on
    stderr and the answer is untouched."""
    result = _run_driver(ATEXIT_PRINTING_DRIVER, "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout == '{"ok": true}\n'
    assert result.stderr == "STRAY-atexit\n"


def test_an_exit_callback_cannot_lose_the_answer():
    """The answer is written, whole, before the exit callbacks run: a callback
    that closes every descriptor above stderr (the answer descriptor among them)
    cannot take it away."""
    driver = """
import atexit, os
atexit.register(lambda: os.closerange(3, 65536))

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"ok": True}
"""
    result = _run_driver(driver, "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout == '{"ok": true}\n'


class _Escapes(BaseException):
    """Raised by a stand-in step; a `BaseException`, so no `except Exception`
    catches it."""


def test_wind_down_runs_its_steps_in_order_whatever_each_raises(monkeypatch):
    """`_wind_down` runs the exit callbacks, then one garbage collection, then
    flushes the streams. Should anything escape the callbacks or the collection
    (a `BaseException` included), it is suppressed and the next step still runs,
    so the runner goes on to its failure answer and its exit. Every step is a
    stand-in: the test process's own exit hooks and garbage are left alone."""
    import gc

    from app.services import _runner

    steps = []

    class _Recorder:
        def write(self, text):
            return len(text)

        def flush(self):
            steps.append("flush")

    def _step(name):
        def _run():
            steps.append(name)
            raise _Escapes

        return _run

    monkeypatch.setattr(_runner, "_run_exit_callbacks", _step("exit callbacks"))
    monkeypatch.setattr(gc, "collect", _step("collection"))
    monkeypatch.setattr(sys, "stdout", _Recorder())
    _runner._wind_down()
    assert steps == ["exit callbacks", "collection", "flush"]


def test_run_exit_callbacks_runs_the_threading_hooks_newest_first_then_the_atexit_handlers(
    monkeypatch,
):
    """The threading exit hooks run newest first, as `threading._shutdown` runs
    them, and all of them before the `atexit` handlers; a hook that raises (a
    `BaseException` included) is skipped and the rest still run, and whatever
    escapes the `atexit` runner is suppressed. Both lists are stand-ins, so the
    test process's own executors and exit handlers are left alone."""
    from app.services import _runner

    ran = []

    def _hook(name, raises=False):
        def _run():
            ran.append(name)
            if raises:
                raise _Escapes

        return _run

    def _atexit_handlers():
        ran.append("atexit handlers")
        raise _Escapes

    monkeypatch.setattr(
        _runner,
        "_threading_exit_hooks",
        [_hook("first registered"), _hook("second registered", raises=True), _hook("newest")],
    )
    monkeypatch.setattr(_runner, "_run_atexit_callbacks", _atexit_handlers)
    _runner._run_exit_callbacks()
    assert ran == ["newest", "second registered", "first registered", "atexit handlers"]


def test_the_runner_binds_the_two_lists_of_exit_callbacks_interpreter_shutdown_runs():
    """The names the runner binds at import are the standard library's own
    objects, not copies, so a hook or handler registered after the runner loaded
    (by the driver) is in them."""
    import atexit
    import threading

    from app.services import _runner

    assert _runner._threading_exit_hooks is threading._threading_atexits
    assert _runner._run_atexit_callbacks is atexit._run_exitfuncs


# Text an exit callback and a finalizer write without a newline: line-buffered
# stderr holds it until a flush, so only a flush after both steps puts it out.
_UNTERMINATED_TEXT_DRIVER = """
import atexit, sys

atexit.register(lambda: sys.stderr.write("STRAY-callback"))

class _Session:
    def __del__(self):
        sys.stderr.write("STRAY-finalizer")

_SESSION = _Session()

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"ok": True}
    def logout(self):
        raise ValueError("raised with text left unterminated")
"""


def test_text_the_wind_down_leaves_without_a_newline_still_arrives_when_the_method_returns():
    """The streams are flushed after the exit callbacks and the collection, so
    text either one writes without a newline is on stderr, callback first."""
    result = _run_driver(_UNTERMINATED_TEXT_DRIVER, "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout == '{"ok": true}\n'
    assert result.stderr == "STRAY-callbackSTRAY-finalizer"


def test_text_the_wind_down_leaves_without_a_newline_still_arrives_when_the_method_raises():
    """On a raise the same text is on stderr, callback first, and the failure
    answer is on stdout."""
    result = _run_driver(_UNTERMINATED_TEXT_DRIVER, "logout")
    assert _failure_answer(result) == ("ValueError", "raised with text left unterminated")
    assert result.stderr == "STRAY-callbackSTRAY-finalizer"


# The ways a driver can close or break the Python streams the runner flushes on
# its way out (issue #1701). A stream that is closed, or whose flush raises, is
# skipped: the runner still answers, or still writes the failure answer.
_BROKEN_STREAMS = {
    "closed_sys_stdout": "sys.stdout.close()",
    "closed_sys_stderr": "sys.stderr.close()",
    "sys_stdout_flush_raises": "sys.stdout = _FlushRaises()",
}

_BROKEN_STREAM_DRIVER = """
import sys

class _FlushRaises:
    def write(self, text):
        return len(text)
    def flush(self):
        raise OSError("flush refused")

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        print("STRAY-before-the-break")
        BREAK
        return {"ok": True, "items": [1, None]}
    def logout(self):
        print("STRAY-before-the-break")
        BREAK
        raise ValueError("raised with a broken stream")
"""


@pytest.mark.parametrize("breaks", list(_BROKEN_STREAMS.values()), ids=list(_BROKEN_STREAMS))
def test_a_broken_stream_never_costs_the_answer(breaks):
    """A method that closes or breaks a stream and returns: the answer arrives
    whole and the child exits 0."""
    result = _run_driver(_BROKEN_STREAM_DRIVER.replace("BREAK", breaks), "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout) == {"ok": True, "items": [1, None]}


@pytest.mark.parametrize("breaks", list(_BROKEN_STREAMS.values()), ids=list(_BROKEN_STREAMS))
def test_a_broken_stream_never_costs_the_failure_answer(breaks):
    """A method that closes or breaks a stream and raises: the parent still reads
    the class name from the runner's failure answer."""
    result = _run_driver(_BROKEN_STREAM_DRIVER.replace("BREAK", breaks), "logout")
    assert _failure_answer(result) == ("ValueError", "raised with a broken stream")


def test_a_driver_that_rebinds_sys_stderr_cannot_divert_the_failure_answer():
    """The failure answer is written to the answer descriptor itself, not
    through whatever object `sys.stderr` or `sys.stdout` names when the driver
    raises."""
    driver = """
import io, sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        sys.stderr = io.StringIO()
        raise ValueError("raised with stderr rebound")
"""
    result = _run_driver(driver, "login")
    assert _failure_answer(result) == ("ValueError", "raised with stderr rebound")


@pytest.mark.parametrize("raised", ["RuntimeError", "KeyboardInterrupt"])
def test_an_exception_whose_text_raises_is_reported_with_an_empty_message(raised):
    """str() of the exception raising, a `BaseException` included, must not cost
    the failure answer."""
    driver = f"""
class Unprintable(Exception):
    def __str__(self):
        raise {raised}("no text")

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        raise Unprintable()
"""
    result = _run_driver(driver, "login")
    assert _failure_answer(result) == ("Unprintable", "")


def test_a_message_utf8_cannot_encode_still_leaves_the_failure_answer():
    """A message holding a lone surrogate, which UTF-8 cannot encode, is escaped
    in the failure answer's JSON, so the class name and the message still
    arrive whole."""
    driver = """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        raise ValueError("half a pair: \\ud800 end")
"""
    result = _run_driver(driver, "login")
    assert _failure_answer(result) == ("ValueError", "half a pair: \ud800 end")


def test_the_failure_answer_names_a_nested_exception_class_by_its_own_name():
    """The class is reported by its `__name__`, not its qualified name, so a
    class defined inside another reads as itself."""
    driver = """
class Session:
    class LoginRefused(Exception):
        pass

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        raise Session.LoginRefused("refused")
"""
    result = _run_driver(driver, "login")
    assert _failure_answer(result) == ("LoginRefused", "refused")


def test_an_answer_json_cannot_encode_is_a_failure_and_never_half_an_answer():
    """A return value json.dumps rejects (a circular reference) is reported as
    the runner's failure answer, and stdout holds nothing else: no part of the
    value is written."""
    driver = """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        loop = {}
        loop["self"] = loop
        return loop
"""
    result = _run_driver(driver, "login")
    assert _failure_answer(result) == ("ValueError", "Circular reference detected")


def test_stray_stdout_and_stderr_text_keep_the_order_written():
    """sys.stdout is the sys.stderr object in the child, so text written through
    either reaches stderr in the order the driver wrote it."""
    driver = """
import sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        print("first")
        sys.stderr.write("second\\n")
        print("third", end="")
        sys.stderr.write("|fourth\\n")
        return {"ok": True}
"""
    result = _run_driver(driver, "login")
    assert result.returncode == 0
    assert result.stdout == '{"ok": true}\n'
    assert result.stderr == "first\nsecond\nthird|fourth\n"


def test_the_answer_descriptor_is_held_once_and_never_inherited():
    """Inside the driver, descriptor 1 is the stderr pipe, the real stdout is held
    on exactly one other descriptor, that descriptor is not inheritable, and a
    program the driver starts with close_fds=False (which passes on every
    inheritable descriptor) does not receive it."""
    driver = r"""
import os, stat, subprocess, sys

PROBE = '''
import os, stat, sys
ino = int(sys.argv[1])
found = []
for fd in range(3, 1024):
    try:
        st = os.fstat(fd)
    except OSError:
        continue
    if stat.S_ISFIFO(st.st_mode) and st.st_ino == ino:
        found.append(fd)
print(len(found))
'''

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        err = os.fstat(2)
        others = []
        for fd in range(3, 1024):
            try:
                st = os.fstat(fd)
            except OSError:
                continue
            if stat.S_ISFIFO(st.st_mode) and st.st_ino != err.st_ino:
                others.append((fd, st.st_ino))
        (answer_fd, answer_ino), = others
        probe = subprocess.run(
            [sys.executable, "-I", "-c", PROBE, str(answer_ino)],
            close_fds=False,
            capture_output=True,
            text=True,
            check=True,
        )
        return {
            "fd_1_is_stderr": os.fstat(1).st_ino == err.st_ino,
            "answer_fd_inheritable": os.get_inheritable(answer_fd),
            "copies_in_child_program": int(probe.stdout),
        }
"""
    result = _run_driver(driver, "login")
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout) == {
        "fd_1_is_stderr": True,
        "answer_fd_inheritable": False,
        "copies_in_child_program": 0,
    }


def test_a_driver_that_prints_at_import_still_publishes_its_config_schema():
    """The __config_schema__ answer travels on the same channel: printing at
    import does not touch it."""
    schema = {"type": "object", "properties": {"commands": {"type": "array"}}}
    case = next(c for c in RUNNER_CASES if c.name == "print_at_import")
    result = _run_driver(driver_source(case, {}, config_schema=schema), "__config_schema__")
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout) == {"has_schema": True, "schema": schema}
    assert case.marker in result.stderr


def test_write_answer_writes_every_byte_in_order_when_writes_are_short(monkeypatch):
    """`os.write` may write fewer bytes than asked. With every write to the answer
    descriptor cut to a few bytes, `_write_answer` still delivers every byte in
    order, and closes the descriptor afterwards, which ends the reader's read."""
    import os
    import threading

    from app.services import _runner

    answer = {"blob": "".join(chr(0x41 + i % 26) for i in range(100_000)), "n": [1, None]}
    data = _runner._encode_answer(answer)
    read_fd, write_fd = os.pipe()
    real_write = os.write
    calls = []

    def _short_write(fd, view):
        if fd != write_fd:
            return real_write(fd, view)
        calls.append(len(view))
        return real_write(fd, view[:7])

    chunks: list[bytes] = []

    def _drain():
        while chunk := os.read(read_fd, 65536):
            chunks.append(chunk)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(_runner.os, "write", _short_write)
            _runner._write_answer(write_fd, data)
    finally:
        try:
            os.fstat(write_fd)
        except OSError:
            left_open = False
        else:
            left_open = True
            os.close(write_fd)  # lets the reader end, so a failure does not hang
        reader.join(timeout=30)
        os.close(read_fd)
    assert not left_open, "the answer descriptor was closed"
    assert not reader.is_alive()
    assert len(calls) == -(-len(data) // 7)
    assert b"".join(chunks) == data
    assert json.loads(b"".join(chunks)) == answer
