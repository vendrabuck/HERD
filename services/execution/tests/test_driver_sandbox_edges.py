"""Edge-branch coverage for driver_sandbox.py.

Covers the resource-limit policy (parent-side pair building from settings, the
child-side apply with its 0-means-unlimited skip and setrlimit failure swallow,
and the env var that carries the policy to the child), the pip-install exception
branch, an exit 0 whose answer is empty or not JSON (a failed run since issue
#1701), and _read_transcript (missing
file, malformed line skip, OSError on read).
"""

import json
import logging
import os
import tempfile

import pytest
from app.services import _rlimits, driver_sandbox
from app.services.driver_sandbox import (
    _RLIMITS_ENV_KEY,
    _read_transcript,
    _rlimit_pairs,
    execute_driver_method,
)


def _make_driver_dir(driver_code: str) -> str:
    tmpdir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(tmpdir, "driver.py"), "w") as f:
        f.write(driver_code)
    return tmpdir


VALID_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context
    def login(self):
        return {"success": True}
"""


# --- rlimit policy: parent pair-building, child apply, env transport ---


def test_rlimit_pairs_reads_settings_live(monkeypatch):
    """_rlimit_pairs maps each RLIMIT_* name to its live setting value."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_as_bytes", 111)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_cpu_seconds", 222)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nofile", 333)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 444)
    assert _rlimit_pairs() == [
        ("RLIMIT_AS", 111),
        ("RLIMIT_CPU", 222),
        ("RLIMIT_NOFILE", 333),
        ("RLIMIT_NPROC", 444),
    ]


def test_apply_rlimits_applies_each_positive_limit(monkeypatch):
    """apply_rlimits calls setrlimit for each positive pair, resolving the name,
    and skips a 0 (unlimited) pair."""
    if not _rlimits.rlimits_supported():
        pytest.skip("non-POSIX platform")

    import resource

    calls = []

    def _fake_setrlimit(res, limits):
        calls.append((res, limits))

    monkeypatch.setattr(resource, "setrlimit", _fake_setrlimit)
    _rlimits.apply_rlimits([("RLIMIT_CPU", 5), ("RLIMIT_AS", 0), ("RLIMIT_NOFILE", 128)])
    # The 0 pair is skipped; the two positive limits are applied as soft==hard.
    assert calls == [
        (resource.RLIMIT_CPU, (5, 5)),
        (resource.RLIMIT_NOFILE, (128, 128)),
    ]


def test_apply_rlimits_skips_unknown_limit_name(monkeypatch):
    """An unrecognized RLIMIT name is skipped, not fatal."""
    if not _rlimits.rlimits_supported():
        pytest.skip("non-POSIX platform")

    import resource

    calls = []
    monkeypatch.setattr(resource, "setrlimit", lambda res, limits: calls.append(res))
    _rlimits.apply_rlimits([("RLIMIT_NOT_A_REAL_LIMIT", 5)])
    assert calls == []


def test_apply_rlimits_swallows_setrlimit_error(monkeypatch):
    """A setrlimit ValueError/OSError is swallowed, not raised (preexec parity)."""
    if not _rlimits.rlimits_supported():
        pytest.skip("non-POSIX platform")

    import resource

    def _boom(res, limits):
        raise OSError("cannot raise limit")

    monkeypatch.setattr(resource, "setrlimit", _boom)
    # Must not raise despite setrlimit failing for every limit.
    _rlimits.apply_rlimits([("RLIMIT_CPU", 5)])


def test_execute_passes_rlimit_policy_to_child_env(monkeypatch):
    """execute_driver_method hands the child the exact _rlimit_pairs policy via
    the env var, and a context key cannot clobber it."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_as_bytes", 777)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_cpu_seconds", 0)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nofile", 0)
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 0)

    driver_dir = _make_driver_dir(VALID_DRIVER)
    seen = {}

    class _Done:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = ""

    def _capture_run(cmd, *a, **kw):
        seen["env"] = kw["env"]
        # That the spawn itself passes no preexec_fn (thread-unsafe under
        # to_thread) is pinned at the Popen call, by
        # test_driver_sandbox.py::test_child_spawn_starts_a_new_session_without_preexec_fn.
        return _Done()

    monkeypatch.setattr(driver_sandbox, "_run_child", _capture_run)
    # A context key that uppercases onto the rlimits env key must not win.
    result = execute_driver_method(
        driver_dir, "login", {"HERD_sandbox_rlimits": "attacker"}, timeout=10
    )
    assert result["success"] is True
    assert seen["env"][_RLIMITS_ENV_KEY] == json.dumps(
        [["RLIMIT_AS", 777], ["RLIMIT_CPU", 0], ["RLIMIT_NOFILE", 0], ["RLIMIT_NPROC", 0]]
    )


# --- pip-install exception branch (lines 216-217) ---


def test_pip_install_exception_swallowed(monkeypatch):
    """If the pip install subprocess raises, it is logged and the driver still runs."""
    monkeypatch.setattr(driver_sandbox.settings, "allow_driver_pip_install", True)
    driver_dir = _make_driver_dir(VALID_DRIVER)
    with open(os.path.join(driver_dir, "requirements.txt"), "w") as f:
        f.write("# empty\n")

    real_run = driver_sandbox._run_child
    raised = []

    def fake_run(cmd, *args, **kwargs):
        if cmd[:6] == ["python", "-I", "-B", "-m", "pip", "install"]:
            raised.append(cmd)
            raise RuntimeError("pip exploded")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox, "_run_child", fake_run)
    result = execute_driver_method(driver_dir, "login", {"HERD_device_id": "x"}, timeout=15)
    # The install was attempted (and raised), and the failure did not abort
    # the driver run.
    assert len(raised) == 1
    assert result["success"] is True


# --- an exit 0 without one JSON document is a failed run (issue #1701) ---


def _exit_zero(stdout: str, stderr: str):
    class _Done:
        returncode = 0

    _Done.stdout = stdout
    _Done.stderr = stderr
    return _Done()


def test_exit_zero_with_an_answer_that_is_not_json_is_a_failed_run(monkeypatch, caplog):
    """A returncode-0 child whose stdout is not one JSON document is a failed run
    with the fixed ANSWER_UNPARSABLE_ERROR and no output; one log line names the
    class of the failure and the answer's length, and the child's stderr rides on
    the `stderr` key. Before issue #1701 this was a success whose
    output was {"raw_output": <stdout>}."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    done = _exit_zero("this is not json from 10.9.9.9", "a warning\n")
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: done)
    with caplog.at_level(logging.ERROR, logger="app.services.driver_sandbox"):
        result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    result.pop("duration_ms")
    assert result == {
        "success": False,
        "output": None,
        "error": "driver process exited 0 with an answer that is not JSON",
        "stderr": "a warning\n",
        "transcript": [],
    }
    messages = [r.getMessage() for r in caplog.records if r.name == "app.services.driver_sandbox"]
    assert messages == [
        "Driver child exited 0 with an answer that is not JSON (JSONDecodeError, 30 characters), "
        "from login"
    ]


def test_the_line_of_an_answer_not_read_names_the_call_the_class_and_the_length(
    monkeypatch, caplog
):
    """The ids are the ones the context's builder wrote: a field's value under the key of
    one is not taken for it."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    done = _exit_zero("x" * 999 + "yz", "")
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: done)
    context = driver_sandbox.DriverContext(
        {"HERD_device_id": "device-1", "HERD_request_id": "a-field", "HERD_reservation_id": None},
        written=("HERD_device_id", "HERD_reservation_id"),
    )
    with caplog.at_level(logging.ERROR, logger="app.services.driver_sandbox"):
        result = execute_driver_method(driver_dir, "login", context, timeout=10)
    assert result["error"] == driver_sandbox.ANSWER_UNPARSABLE_ERROR
    assert result["stderr"] is None
    (record,) = [r for r in caplog.records if r.name == "app.services.driver_sandbox"]
    assert "(JSONDecodeError, 1001 characters)" in record.getMessage()
    assert (record.action, record.error_class) == ("driver_answer_not_read", "JSONDecodeError")
    assert (record.driver_action, record.device_id) == ("login", "device-1")
    assert not hasattr(record, "request_id") and not hasattr(record, "reservation_id")


@pytest.mark.parametrize(
    "stdout", ["", "  \n\n", " \t\r\n"], ids=["empty", "blank_lines", "json_whitespace_only"]
)
def test_exit_zero_with_no_answer_is_a_failed_run(monkeypatch, caplog, stdout):
    """A returncode-0 child with nothing but JSON whitespace on stdout is a failed
    run with the fixed ANSWER_MISSING_ERROR and no output; nothing is logged
    here, and the child's stderr rides on the `stderr` key."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    done = _exit_zero(stdout, "Traceback-free exit\n")
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: done)
    with caplog.at_level(logging.DEBUG, logger="app.services.driver_sandbox"):
        result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    result.pop("duration_ms")
    assert result == {
        "success": False,
        "output": None,
        "error": "driver process exited 0 without an answer",
        "stderr": "Traceback-free exit\n",
        "transcript": [],
    }
    assert [r for r in caplog.records if r.name == "app.services.driver_sandbox"] == []


@pytest.mark.parametrize(
    "stdout, output",
    [
        ('{"success": false}\n', {"success": False}),
        ('"a string"\n', "a string"),
        ("null\n", None),
        ("[1, 2]\n", [1, 2]),
    ],
    ids=["object", "string", "null", "list"],
)
def test_exit_zero_with_one_json_document_of_any_type_is_its_answer(monkeypatch, stdout, output):
    """Any one JSON document is the answer, whatever its type; judging its shape
    is the readers' business (`driver_result_failed` and the rest)."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _exit_zero(stdout, ""))
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is True
    assert result["error"] is None
    assert result["output"] == output


# Every whitespace character Python's `str.strip()` removes that JSON does not allow
# around a value (RFC 8259 allows only space, tab, line feed, and carriage return).
_OTHER_WHITESPACE = [
    chr(c) for c in range(0x110000) if chr(c).isspace() and chr(c) not in " \t\n\r"
]


@pytest.mark.parametrize("char", _OTHER_WHITESPACE, ids=lambda c: f"U+{ord(c):04X}")
def test_exit_zero_with_only_other_whitespace_is_an_answer_that_is_not_json(monkeypatch, char):
    """Only JSON whitespace counts as no answer: a stdout of any other whitespace
    character is not one JSON document, the fixed ANSWER_UNPARSABLE_ERROR."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _exit_zero(char, ""))
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert (result["success"], result["output"], result["error"]) == (
        False,
        None,
        driver_sandbox.ANSWER_UNPARSABLE_ERROR,
    )


# --- stderr no longer conflated with error on a clean exit (issue #394) ---


def test_success_with_stderr_carries_it_separately_and_leaves_error_none(monkeypatch):
    """A returncode-0 child with non-empty stderr (e.g. a netmiko deprecation
    warning) must not populate 'error': the text goes on the new 'stderr' key
    and 'error' stays None, so a SUCCESS run never carries a non-null error."""
    driver_dir = _make_driver_dir(VALID_DRIVER)

    class _Done:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = "DeprecationWarning: something benign\n"

    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _Done())
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is True
    assert result["error"] is None
    assert result["stderr"] == "DeprecationWarning: something benign\n"


def test_success_with_empty_stderr_leaves_both_error_and_stderr_none(monkeypatch):
    """A clean returncode-0 exit with no stderr output at all: 'error' and the
    new 'stderr' key are both None."""
    driver_dir = _make_driver_dir(VALID_DRIVER)

    class _Done:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = ""

    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _Done())
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is True
    assert result["error"] is None
    assert result["stderr"] is None


def test_unstructured_failure_never_stores_raw_stderr_as_error(monkeypatch):
    """A non-zero, non-signal returncode with NO failure answer on stdout (a
    driver that called sys.exit, or a child that died before the runner
    answered): 'error' is a pinned string and the raw output rides on 'stderr' for the caller to
    log. Before issue #840's follow-up this test pinned the opposite, 'error'
    sourced straight from stderr, which is the leak."""
    driver_dir = _make_driver_dir(VALID_DRIVER)

    class _Failed:
        returncode = 1
        stdout = ""
        stderr = "could not connect to 10.9.9.9:22 as admin"

    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _Failed())
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is False
    assert result["error"] == "driver process exited with status 1"
    assert "10.9.9.9" not in result["error"]
    assert result["stderr"] == "could not connect to 10.9.9.9:22 as admin"
    assert "exception_class" not in result


_MARKER = "#driver-raised "

_NETMIKO_FAILURE = _MARKER + json.dumps(
    {
        "exception_class": "NetmikoTimeoutException",
        "message": "TCP connection to device failed: 10.9.9.9:22 user admin",
    }
)

_RAISED_NETMIKO = {
    "success": False,
    "output": None,
    "error": "driver raised NetmikoTimeoutException",
    "exception_class": "NetmikoTimeoutException",
    "exception_message": "TCP connection to device failed: 10.9.9.9:22 user admin",
}

# What a network driver that cannot reach its device leaves on stderr: a warning and
# library log records, and a reader thread's or helper's text that can come after
# anything the runner writes.
_NOISY_STDERR = (
    "DeprecationWarning: something benign\n"
    "paramiko.transport: Error reading SSH protocol banner\n"
    "paramiko.transport: Socket exception: Connection reset by peer\n"
)


def _child(returncode: int, stdout: str, stderr: str):
    class _Ended:
        pass

    _Ended.returncode, _Ended.stdout, _Ended.stderr = returncode, stdout, stderr
    return _Ended()


def _recorded_by_the_sandbox(monkeypatch, returncode: int, stdout: str, stderr: str) -> dict:
    monkeypatch.setattr(
        driver_sandbox, "_run_child", lambda *a, **kw: _child(returncode, stdout, stderr)
    )
    result = execute_driver_method(_make_driver_dir(VALID_DRIVER), "login", {}, timeout=10)
    result.pop("duration_ms")
    assert result.pop("transcript") == []
    return result


@pytest.mark.parametrize(
    "stderr",
    ["", _NOISY_STDERR, _NOISY_STDERR + _NETMIKO_FAILURE.replace("Netmiko", "Spoofed") + "\n"],
    ids=["quiet", "noisy", "noise_ending_in_another_failure_answer"],
)
def test_a_raise_is_read_from_the_failure_answer_whatever_stderr_holds(monkeypatch, stderr):
    """The realistic failure: a network driver cannot reach its device and raises.
    The class name comes from the runner's failure answer on stdout, and the
    message rides along for the log only, whatever stderr holds, text a helper
    wrote last and a failure answer included: stderr is never parsed."""
    result = _recorded_by_the_sandbox(monkeypatch, 1, _NETMIKO_FAILURE + "\n", stderr)
    assert result == _RAISED_NETMIKO


_A_RETURNED_VALUE = {"success": True, "detail": "ok"}
_RETURNED_FAILURE_SHAPE = {"exception_class": "ValueError", "message": "returned, not raised"}
_RETURNED_WITH_THE_MARKER_KEY = {_MARKER: {"exception_class": "ValueError", "message": "m"}}
_RETURNED_MARKER_TEXT = _MARKER + json.dumps({"exception_class": "ValueError", "message": "m"})

# What the answer channel can hold. The returned values are as the runner encodes
# them: one JSON document and a newline.
_ANSWERS = {
    "returned_value": json.dumps(_A_RETURNED_VALUE) + "\n",
    "failure_answer": _NETMIKO_FAILURE + "\n",
    "returned_dict_shaped_like_a_failure": json.dumps(_RETURNED_FAILURE_SHAPE) + "\n",
    "returned_dict_holding_the_marker_key": json.dumps(_RETURNED_WITH_THE_MARKER_KEY) + "\n",
    "returned_string_starting_with_the_marker": json.dumps(_RETURNED_MARKER_TEXT) + "\n",
    "empty": "",
    "not_json": "plain text\n",
    "returned_value_then_other_bytes": json.dumps(_A_RETURNED_VALUE) + "\ntrailing",
    "failure_answer_then_other_bytes": _NETMIKO_FAILURE + "\ntrailing",
    "other_text_then_failure_answer": "noise\n" + _NETMIKO_FAILURE + "\n",
    "failure_answer_in_json_whitespace": " \t\r\n" + _NETMIKO_FAILURE + "\r\n\t ",
    "form_feed_then_failure_answer": "\f" + _NETMIKO_FAILURE + "\n",
    "failure_answer_then_form_feed": _NETMIKO_FAILURE + "\n\f",
}

_STDERR = "a warning\n"


def _succeeded(output) -> dict:
    return {"success": True, "output": output, "error": None, "stderr": _STDERR}


def _failed_exit_zero(error: str) -> dict:
    return {"success": False, "output": None, "error": error, "stderr": _STDERR}


def _killed_by(signal_number: int) -> dict:
    return {
        "success": False,
        "output": None,
        "error": f"driver killed by signal {signal_number} (likely a resource limit)",
    }


def _unstructured(status: int) -> dict:
    return {
        "success": False,
        "output": None,
        "error": f"driver process exited with status {status}",
        "stderr": _STDERR,
    }


# What the sandbox records for each answer, by exit status. Status 0: a failure
# answer, JSON whitespace around it allowed, is the raise it reports, never a
# success; any other whole JSON document is the returned value, whatever it holds.
# Status 1: only a failure answer is a raise. Status 2 and 3: every answer is an
# unstructured exit. Status -9, a child ended by signal 9: every answer is the
# signal.
_RAISES = {"failure_answer": _RAISED_NETMIKO, "failure_answer_in_json_whitespace": _RAISED_NETMIKO}

_RECORDED = {
    0: {
        "returned_value": _succeeded(_A_RETURNED_VALUE),
        "failure_answer": _RAISED_NETMIKO,
        "returned_dict_shaped_like_a_failure": _succeeded(_RETURNED_FAILURE_SHAPE),
        "returned_dict_holding_the_marker_key": _succeeded(_RETURNED_WITH_THE_MARKER_KEY),
        "returned_string_starting_with_the_marker": _succeeded(_RETURNED_MARKER_TEXT),
        "empty": _failed_exit_zero(driver_sandbox.ANSWER_MISSING_ERROR),
        "not_json": _failed_exit_zero(driver_sandbox.ANSWER_UNPARSABLE_ERROR),
        "returned_value_then_other_bytes": _failed_exit_zero(
            driver_sandbox.ANSWER_UNPARSABLE_ERROR
        ),
        "failure_answer_then_other_bytes": _failed_exit_zero(
            driver_sandbox.ANSWER_UNPARSABLE_ERROR
        ),
        "other_text_then_failure_answer": _failed_exit_zero(driver_sandbox.ANSWER_UNPARSABLE_ERROR),
        "failure_answer_in_json_whitespace": _RAISED_NETMIKO,
        "form_feed_then_failure_answer": _failed_exit_zero(driver_sandbox.ANSWER_UNPARSABLE_ERROR),
        "failure_answer_then_form_feed": _failed_exit_zero(driver_sandbox.ANSWER_UNPARSABLE_ERROR),
    },
    1: {answer: _unstructured(1) for answer in _ANSWERS} | _RAISES,
    2: {answer: _unstructured(2) for answer in _ANSWERS},
    3: {answer: _unstructured(3) for answer in _ANSWERS},
    -9: {answer: _killed_by(9) for answer in _ANSWERS},
}


@pytest.mark.parametrize("answer", list(_ANSWERS))
@pytest.mark.parametrize("status", list(_RECORDED))
def test_what_each_exit_status_and_answer_records(monkeypatch, status, answer):
    """Every exit status the runner can end with, and a child ended by a signal,
    against every kind of answer the channel can hold: a raise is never
    recorded as a success, a returned value is never recorded as a raise, a
    signal is recorded as the signal whatever stdout holds, and nothing of a
    failure answer's message reaches `output` or `error`."""
    result = _recorded_by_the_sandbox(monkeypatch, status, _ANSWERS[answer], _STDERR)
    assert result == _RECORDED[status][answer]
    assert "10.9.9.9" not in json.dumps({k: result[k] for k in ("output", "error")})


@pytest.mark.parametrize(
    "stderr",
    [_NETMIKO_FAILURE + "\n", json.dumps(_RETURNED_FAILURE_SHAPE) + "\n"],
    ids=["failure_answer", "failure_shaped_json"],
)
def test_a_failure_answer_on_stderr_alone_is_an_unstructured_exit(monkeypatch, stderr):
    """A status 1 exit with nothing on stdout and stderr that is exactly a failure
    answer (as `sys.exit(<that text>)` leaves it) is an unstructured exit: stderr
    is never read for a raise, whole or by its last line."""
    result = _recorded_by_the_sandbox(monkeypatch, 1, "", stderr)
    assert result == {
        "success": False,
        "output": None,
        "error": "driver process exited with status 1",
        "stderr": stderr,
    }


def test_parser_reads_only_one_whole_failure_answer():
    from app.services.driver_sandbox import _parse_driver_exception

    document = json.dumps({"exception_class": "ValueError", "message": "bad"})
    answer = _MARKER + document
    assert _parse_driver_exception(answer) == ("ValueError", "bad")
    assert _parse_driver_exception(answer + "\n") == ("ValueError", "bad")
    assert _parse_driver_exception(" \n" + answer + "\n\t\n") == ("ValueError", "bad")
    assert _parse_driver_exception(" \t\r\n" + answer + "\r\n\t ") == ("ValueError", "bad")
    # The class name is returned as written; execute_driver_method decides whether
    # a run records it.
    odd = _MARKER + json.dumps({"exception_class": "Bad Name\n", "message": "m"})
    assert _parse_driver_exception(odd) == ("Bad Name\n", "m")
    # Anything but the marker and that one object is not the runner's failure answer.
    assert _parse_driver_exception(document) is None
    assert _parse_driver_exception(document + "\n") is None
    assert _parse_driver_exception("noise\n" + answer + "\n") is None
    assert _parse_driver_exception(answer + "\ntrailing noise") is None
    assert _parse_driver_exception(answer + "\n" + answer + "\n") is None
    assert _parse_driver_exception(_MARKER + json.dumps(["ValueError", "bad"])) is None
    assert _parse_driver_exception(_MARKER + json.dumps({"exception_class": "ValueError"})) is None
    assert (
        _parse_driver_exception(_MARKER + json.dumps({"exception_class": 1, "message": "m"}))
        is None
    )
    assert _parse_driver_exception(_MARKER.strip()) is None
    assert _parse_driver_exception("   \n") is None
    assert _parse_driver_exception("") is None
    assert _parse_driver_exception(None) is None


@pytest.mark.parametrize("char", _OTHER_WHITESPACE, ids=lambda c: f"U+{ord(c):04X}")
def test_parser_skips_only_json_whitespace_around_a_failure_answer(char):
    """Space, tab, carriage return, and newline around a failure answer are
    skipped; any other whitespace character before or after it means the stdout
    is not a failure answer."""
    from app.services.driver_sandbox import _parse_driver_exception

    answer = _MARKER + json.dumps({"exception_class": "ValueError", "message": "bad"})
    assert _parse_driver_exception(char + answer) is None
    assert _parse_driver_exception(answer + char) is None
    assert _parse_driver_exception(answer + "\n" + char) is None
    assert _parse_driver_exception(char + " \t\r\n" + answer + "\n") is None


# --- the recorded class name (CFG-SBX-7) ---


def _driver_raising_a_class_named(name: str) -> str:
    """A driver whose method raises an exception class whose `__name__` is `name`
    (a metaclass property, so any text at all reaches the runner as written)."""
    return f"""
import json

_NAME = json.loads({json.dumps(name)!r})


class _Named(type):
    @property
    def __name__(cls):
        return _NAME


class _Raised(Exception, metaclass=_Named):
    pass


class Driver:
    def __init__(self, context):
        pass

    def login(self):
        raise _Raised("the message")
"""


_LONGEST = "E" * 128
_ONE_TOO_LONG = "E" * 129

# Each class name and whether a run records it: an ASCII Python identifier of at
# most 128 characters is recorded; anything else is not. Non-ASCII identifiers,
# which Python itself accepts, are not recorded either.
_CLASS_NAMES = [
    ("DeviceUnreachable", True, "normal"),
    ("_private_Error2", True, "underscores_and_digit"),
    (_LONGEST, True, "128_characters"),
    (_ONE_TOO_LONG, False, "129_characters"),
    ("Bad\nName", False, "newline"),
    ("Bad\x00Name", False, "nul"),
    ("Bad Name", False, "space"),
    ("<b>Bad</b>", False, "markup"),
    ("Bad\ud800Name", False, "lone_surrogate"),
    ("", False, "empty"),
    ("Erreur\u00e9", False, "non_ascii_identifier"),
    ("9Lives", False, "leading_digit"),
]


def _assert_name_absent(name: str, result: dict, records) -> None:
    """Nothing of `name` is in the result or in any captured log record."""
    if not name:
        return
    assert "exception_class" not in result
    assert "exception_message" not in result
    assert name not in json.dumps(result, ensure_ascii=False)
    for record in records:
        assert name not in record.getMessage()
        assert all(name not in str(value) for value in vars(record).values())


@pytest.mark.parametrize(
    "name, recorded", [(n, r) for n, r, _ in _CLASS_NAMES], ids=[i for _, _, i in _CLASS_NAMES]
)
def test_the_class_name_a_real_raise_records(caplog, name, recorded):
    """Through the real sandbox: the recorded error is `driver raised <name>` for
    an ASCII Python identifier of at most 128 characters, and the fixed
    UNRECORDED_CLASS_NAME_ERROR for any other name, still a failed run with no
    output; a name not recorded is in neither the result nor any log record."""
    assert driver_sandbox.is_recordable_class_name(name) is recorded
    driver_dir = _make_driver_dir(_driver_raising_a_class_named(name))
    with caplog.at_level(logging.DEBUG):
        result = execute_driver_method(driver_dir, "login", {}, timeout=30)
    result.pop("duration_ms")
    assert result.pop("transcript") == []
    if recorded:
        assert result == {
            "success": False,
            "output": None,
            "error": f"driver raised {name}",
            "exception_class": name,
            "exception_message": "the message",
        }
    else:
        assert result == {
            "success": False,
            "output": None,
            "error": "driver raised an exception whose class name is not recorded",
        }
        _assert_name_absent(name, result, caplog.records)


_NESTED_RAISE = """
class Outer:
    class DeviceRefused(Exception):
        pass


class Driver:
    def __init__(self, context):
        pass

    def login(self):
        raise Outer.DeviceRefused("the message")
"""


def test_a_nested_class_is_recorded_by_its_own_name():
    """A nested exception class is recorded by its own `__name__`, never its
    qualified name, which holds a dot and would not be recorded."""
    result = execute_driver_method(_make_driver_dir(_NESTED_RAISE), "login", {}, timeout=30)
    assert (result["success"], result["output"], result["error"]) == (
        False,
        None,
        "driver raised DeviceRefused",
    )
    assert result["exception_class"] == "DeviceRefused"


@pytest.mark.parametrize("status", [0, 1])
@pytest.mark.parametrize(
    "name, recorded", [(n, r) for n, r, _ in _CLASS_NAMES], ids=[i for _, _, i in _CLASS_NAMES]
)
def test_the_class_name_a_failure_answer_records_at_either_status(
    monkeypatch, caplog, status, name, recorded
):
    """The same table through the answer channel's reader, at both statuses a
    failure answer is read at: a name not recorded is the fixed error at status 0
    as at status 1, never a success, and is in neither the result nor any log
    record."""
    stdout = _MARKER + json.dumps({"exception_class": name, "message": "the message"}) + "\n"
    with caplog.at_level(logging.DEBUG):
        result = _recorded_by_the_sandbox(monkeypatch, status, stdout, _STDERR)
    if recorded:
        assert result == {
            "success": False,
            "output": None,
            "error": f"driver raised {name}",
            "exception_class": name,
            "exception_message": "the message",
        }
    else:
        assert result == {
            "success": False,
            "output": None,
            "error": driver_sandbox.UNRECORDED_CLASS_NAME_ERROR,
        }
        _assert_name_absent(name, result, caplog.records)


# --- dry-run gate (lines 147-149, 157-158) ---


def test_dry_run_refused_without_support():
    from app.services.driver_sandbox import DryRunRefused

    driver_dir = _make_driver_dir(VALID_DRIVER)
    with pytest.raises(DryRunRefused):
        execute_driver_method(
            driver_dir,
            "login",
            {},
            dry_run=True,
            driver_metadata={"supports_dry_run": False},
            timeout=10,
        )


def test_dry_run_injects_context_flag(monkeypatch):
    """With supports_dry_run, dry_run=True injects context['dry_run']=True for the child."""
    driver_dir = _make_driver_dir(VALID_DRIVER)
    seen = {}

    class _Done:
        returncode = 0
        stdout = json.dumps({"ok": True})
        stderr = ""

    def _capture_run(cmd, *a, **kw):
        # cmd is [python, -I, -B, _runner.py, driver_path, action, context_file, ...].
        ctx_path = cmd[6]
        with open(ctx_path) as f:
            seen["ctx"] = json.load(f)
        return _Done()

    monkeypatch.setattr(driver_sandbox, "_run_child", _capture_run)
    result = execute_driver_method(
        driver_dir,
        "login",
        {"HERD_device_id": "x"},
        dry_run=True,
        driver_metadata={"supports_dry_run": True},
        timeout=10,
    )
    assert result["success"] is True
    assert seen["ctx"]["dry_run"] is True


# --- signal-kill error message (line 258) ---


def test_negative_returncode_reports_signal(monkeypatch):
    """A child killed by a signal (negative returncode) surfaces the signal number."""
    driver_dir = _make_driver_dir(VALID_DRIVER)

    class _Killed:
        returncode = -9  # SIGKILL, e.g. RLIMIT_AS exceeded
        stdout = ""
        stderr = ""

    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _Killed())
    result = execute_driver_method(driver_dir, "login", {}, timeout=10)
    assert result["success"] is False
    assert "signal 9" in result["error"]
    assert "resource limit" in result["error"]


# --- _read_transcript ---


def test_read_transcript_missing_path_returns_empty():
    assert _read_transcript(None) == []
    assert _read_transcript("/nonexistent/herd_tx_missing.jsonl") == []


def test_read_transcript_parses_and_skips_malformed():
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".jsonl", delete=False, prefix="herd_tx_"
    ) as f:
        f.write(json.dumps({"command": "a"}) + "\n")
        f.write("\n")  # blank line skipped
        f.write("{not valid json}\n")  # malformed line skipped
        f.write(json.dumps({"command": "b"}) + "\n")
        path = f.name
    try:
        rows = _read_transcript(path)
        assert [r["command"] for r in rows] == ["a", "b"]
    finally:
        os.unlink(path)


def test_read_transcript_oserror_returns_empty(monkeypatch):
    """If opening the transcript raises OSError, return [] (observational, never fatal)."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".jsonl", delete=False, prefix="herd_tx_"
    ) as f:
        path = f.name

    real_open = open

    def _boom(p, *a, **kw):
        if p == path:
            raise OSError("read error")
        return real_open(p, *a, **kw)

    monkeypatch.setattr("builtins.open", _boom)
    try:
        assert _read_transcript(path) == []
    finally:
        os.unlink(path)
