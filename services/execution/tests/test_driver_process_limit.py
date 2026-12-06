"""A driver refused a thread or a process by a limit (issue #1747, CFG-SBX-4 and CFG-SBX-10).

RLIMIT_NPROC is counted by the kernel per user id across the whole host, so the
shipped 1024 failed every driver that started a thread or a process whenever other
load on the host held that many tasks for the same uid. It is now off by default, and
the execution container's cgroup process limit (`EXECUTION_PIDS_LIMIT`) is the bound
on a runaway driver. A driver call that raises because a limit refused it a thread or
a process records the fixed `LIMIT_REFUSED_ERROR` in place of its class name.

What is pinned here:

- the runner's judgement (`_runner._limit_refusal_candidate`, `_thread_start_refused`,
  `_refused_by_a_limit`, `_failure_answer`): the kinds of exception a limit raises,
  read by class and errno through the chain, confirmed by a thread probe;
- the parent's reading of a marked failure answer (`execute_driver_method`);
- real children through the real sandbox: a driver that starts threads and
  processes succeeds under the shipped settings, whatever the host's count; with
  RLIMIT_NPROC set to 1 (below any count, so the refusal does not depend on the
  host) every way of starting one is recorded with the fixed text, also through a
  chained raise, and what is not recognized;
- the stored run: the fixed text and no driver text in any row.

The cgroup limit itself cannot run here (it needs a container); the stack test is
`tests/integration/test_driver_process_limit.py`. A user with root's capabilities is
not held to RLIMIT_NPROC, so the tests that need a refusal skip for root.
"""

import errno
import json
import logging
import os
import sys
import tempfile
import uuid
from unittest.mock import AsyncMock

import pytest
from app.database import Base
from app.services import _runner, driver_sandbox
from app.services import execution_service as ex_service
from app.services.driver_sandbox import (
    FAILURE_ANSWER_MARKER,
    LIMIT_REFUSED_ERROR,
    UNRECORDED_CLASS_NAME_ERROR,
    execute_driver_method,
)
from app.services.execution_service import run_driver_action
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import assert_text_stored_nowhere

pytestmark = pytest.mark.timeout(120)

_POSIX_FORK = hasattr(os, "fork") and sys.platform != "win32"
_needs_a_refusal = pytest.mark.skipif(
    not _POSIX_FORK or os.geteuid() == 0,
    reason="needs POSIX rlimits and a user that RLIMIT_NPROC holds (not root)",
)

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def run_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _make_driver_dir(driver_code: str) -> str:
    tmpdir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(tmpdir, "driver.py"), "w") as f:
        f.write(driver_code)
    return tmpdir


def _driver(body: str) -> str:
    """A driver whose `status` runs `body` (indented by 8) after the shared imports."""
    indented = "\n".join(" " * 8 + line for line in body.strip().splitlines())
    return f"""
import errno, os, subprocess, sys, threading


class DeviceError(Exception):
    pass


class Driver:
    def __init__(self, context):
        self.context = context

    def status(self):
{indented}
"""


# The three ways a driver starts what a process limit counts, each as the driver
# would write it.
STARTS = {
    "thread": "t = threading.Thread(target=lambda: None)\nt.start()\nt.join()",
    "subprocess": "subprocess.run([sys.executable, '-c', 'pass'], check=True)",
    "fork": "pid = os.fork()\nif pid == 0:\n    os._exit(0)\nos.waitpid(pid, 0)",
}

# The exception each start raises when the limit refuses it.
REFUSED_CLASS = {
    "thread": "RuntimeError",
    "subprocess": "BlockingIOError",
    "fork": "BlockingIOError",
}


# --- the runner: which exceptions are candidates -------------------------------------


def _chained(outer: BaseException, *, cause=None, context=None) -> BaseException:
    outer.__cause__ = cause
    outer.__context__ = context
    return outer


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (RuntimeError("can't start new thread"), True),
        (RuntimeError("any text at all"), True),
        (BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"), True),
        (OSError(errno.EAGAIN, "Resource temporarily unavailable"), True),
        (BlockingIOError(errno.EINPROGRESS, "Operation now in progress"), False),
        (OSError(errno.ENOMEM, "Cannot allocate memory"), False),
        (OSError("no errno"), False),
        (RecursionError("a RuntimeError subclass"), False),
        (NotImplementedError("a RuntimeError subclass"), False),
        (ValueError("can't start new thread"), False),
        (KeyboardInterrupt(), False),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else str(v),
)
def test_a_candidate_is_told_by_class_and_errno_never_by_the_message(exc, expected):
    """Exactly RuntimeError (a thread start that failed carries no errno) and any
    OSError whose errno is EAGAIN (a fork or spawn that failed) are candidates; a
    subclass of RuntimeError, another errno, and a message that reads like a
    refusal on another class are not."""
    assert _runner._limit_refusal_candidate(exc) is expected


@pytest.mark.parametrize("link", ["cause", "context"])
def test_a_candidate_is_found_through_the_chain(link):
    """A driver that wraps the refusal (`raise X from e`, or a raise while handling
    it) still names it: the chain is read through __cause__ and __context__."""
    refusal = RuntimeError("can't start new thread")
    wrapped = _chained(ValueError("session failed"), **{link: refusal})
    assert _runner._limit_refusal_candidate(_chained(KeyError("outer"), context=wrapped))


def test_a_chain_that_loops_ends_and_one_past_the_bound_is_not_read():
    """A chain that refers back to itself ends; a candidate past _CHAIN_READ_MAX
    exceptions is not read."""
    first = ValueError("a")
    second = _chained(ValueError("b"), context=first)
    _chained(first, context=second)
    assert _runner._limit_refusal_candidate(first) is False

    head = RuntimeError("deep")
    for _ in range(_runner._CHAIN_READ_MAX):
        head = _chained(ValueError("wrap"), cause=head)
    assert _runner._limit_refusal_candidate(head) is False
    head = RuntimeError("just inside")
    for _ in range(_runner._CHAIN_READ_MAX - 1):
        head = _chained(ValueError("wrap"), cause=head)
    assert _runner._limit_refusal_candidate(head) is True


# --- the runner: the probe ----------------------------------------------------------


def test_the_probe_answers_false_when_a_thread_starts():
    assert _runner._thread_start_refused() is False


def test_the_probe_answers_true_only_when_the_start_raises_runtime_error(monkeypatch):
    def refuse(function, args):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(_runner, "_start_probe_thread", refuse)
    assert _runner._thread_start_refused() is True

    def fail_otherwise(function, args):
        raise MemoryError

    monkeypatch.setattr(_runner, "_start_probe_thread", fail_otherwise)
    assert _runner._thread_start_refused() is False


def test_the_probe_runs_only_for_a_candidate(monkeypatch):
    """A raise that is not a candidate never starts the probe, and a candidate is a
    refusal only when the probe confirms it."""
    probes = []

    def probe():
        probes.append(1)
        return True

    monkeypatch.setattr(_runner, "_thread_start_refused", probe)
    assert _runner._refused_by_a_limit(ValueError("x")) is False
    assert probes == []
    assert _runner._refused_by_a_limit(RuntimeError("x")) is True
    assert probes == [1]
    monkeypatch.setattr(_runner, "_thread_start_refused", lambda: False)
    assert _runner._refused_by_a_limit(RuntimeError("x")) is False


def test_the_failure_answer_is_marked_only_for_a_refusal():
    """The marked answer carries `"limit_refused": true` beside the class and the
    message; an unmarked one is the two-key document it always was."""

    def document(answer: bytes) -> dict:
        text = answer.decode()
        assert text.startswith(FAILURE_ANSWER_MARKER) and text.endswith("\n")
        return json.loads(text[len(FAILURE_ANSWER_MARKER) :])

    exc = RuntimeError("can't start new thread")
    assert document(_runner._failure_answer(exc, True)) == {
        "exception_class": "RuntimeError",
        "message": "can't start new thread",
        "limit_refused": True,
    }
    assert document(_runner._failure_answer(exc)) == {
        "exception_class": "RuntimeError",
        "message": "can't start new thread",
    }


# --- the parent: reading a marked failure answer ------------------------------------


class _Done:
    def __init__(self, stdout: str, returncode: int = 1):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _answering(monkeypatch, answer: dict, returncode: int = 1) -> dict:
    stdout = FAILURE_ANSWER_MARKER + json.dumps(answer) + "\n"
    monkeypatch.setattr(driver_sandbox, "_run_child", lambda *a, **kw: _Done(stdout, returncode))
    return execute_driver_method(_make_driver_dir("class Driver: pass\n"), "status", {}, timeout=5)


@pytest.mark.parametrize("returncode", [0, 1])
def test_a_marked_failure_answer_records_the_fixed_text(monkeypatch, returncode):
    """The run's error is LIMIT_REFUSED_ERROR; the class and the message still go to
    the caller, for the log only, as for any raise."""
    result = _answering(
        monkeypatch,
        {"exception_class": "RuntimeError", "message": "m", "limit_refused": True},
        returncode,
    )
    assert result["success"] is False
    assert result["error"] == LIMIT_REFUSED_ERROR
    assert (result["exception_class"], result["exception_message"]) == ("RuntimeError", "m")


@pytest.mark.parametrize("mark", [False, "true", 1, None, {}])
def test_only_a_true_mark_counts(monkeypatch, mark):
    result = _answering(
        monkeypatch, {"exception_class": "RuntimeError", "message": "m", "limit_refused": mark}
    )
    assert result["error"] == "driver raised RuntimeError"


def test_a_class_name_not_recorded_wins_over_the_mark(monkeypatch):
    result = _answering(
        monkeypatch, {"exception_class": "not a name", "message": "m", "limit_refused": True}
    )
    assert result["error"] == UNRECORDED_CLASS_NAME_ERROR
    assert "exception_class" not in result


def test_the_fixed_text_names_every_setting_that_sets_such_a_limit():
    """Each name in the text is a setting an operator can raise: the compose knob of
    the container's limit and the two driver rlimits that refuse a start."""
    from app.config import Settings

    for name in ("DRIVER_RLIMIT_NPROC", "DRIVER_RLIMIT_AS_BYTES"):
        assert name in LIMIT_REFUSED_ERROR
        assert name.lower() in Settings.model_fields
    assert "EXECUTION_PIDS_LIMIT" in LIMIT_REFUSED_ERROR


# --- real children through the real sandbox ------------------------------------------


@pytest.mark.skipif(not _POSIX_FORK, reason="needs POSIX processes")
def test_a_driver_that_starts_threads_and_processes_succeeds_under_the_shipped_settings():
    """Invariant 2 of issue #1747: with the shipped settings the runner sets no
    process limit, so a driver that starts threads and processes succeeds whatever
    the uid's count on the host."""
    body = "\n".join(STARTS.values()) + "\nreturn {'started': True}"
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["success"] is True, result
    assert result["output"] == {"started": True}


@_needs_a_refusal
@pytest.mark.parametrize("start", sorted(STARTS))
def test_a_start_the_process_limit_refuses_records_the_fixed_text(monkeypatch, start):
    """With RLIMIT_NPROC set to 1, below any count, every way of starting a thread or
    a process is refused, and the run records the fixed text."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 1)
    body = STARTS[start] + "\nreturn {'started': True}"
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["success"] is False
    assert result["error"] == LIMIT_REFUSED_ERROR
    assert result["exception_class"] == REFUSED_CLASS[start]


@_needs_a_refusal
@pytest.mark.parametrize("how", ["from", "while_handling"])
def test_a_refusal_the_driver_wraps_still_records_the_fixed_text(monkeypatch, how):
    """A driver that turns the refusal into its own error, chained, is still read as
    the refusal; its own class is what goes to the log."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 1)
    tail = " from exc" if how == "from" else ""
    body = (
        "try:\n"
        "    threading.Thread(target=lambda: None).start()\n"
        "except RuntimeError as exc:\n"
        f"    raise DeviceError('session failed'){tail}\n"
    )
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["error"] == LIMIT_REFUSED_ERROR
    assert result["exception_class"] == "DeviceError"


@_needs_a_refusal
def test_another_raise_under_the_limit_keeps_its_class_name(monkeypatch):
    """A raise that is not of a refusal's kind is recorded by its class, limit or not."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 1)
    body = "raise ValueError('bad value')"
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["error"] == "driver raised ValueError"


@pytest.mark.skipif(not _POSIX_FORK, reason="needs POSIX processes")
@pytest.mark.parametrize(
    ("body", "name"),
    [
        ("raise RuntimeError('the driver gave up')", "RuntimeError"),
        ("raise BlockingIOError(errno.EAGAIN, 'would block')", "BlockingIOError"),
    ],
)
def test_a_raise_of_the_same_kind_with_room_to_start_is_not_a_refusal(body, name):
    """The probe decides: the same classes and errno raised for another reason, while
    a thread can still start, keep their class name."""
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["error"] == f"driver raised {name}"


@_needs_a_refusal
def test_limit_a_driver_that_swallows_the_refusal_is_recorded_by_its_own_answer(monkeypatch):
    """Not recognized: a driver that catches the refusal and returns states its own
    outcome, and nothing names the limit."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 1)
    body = (
        "try:\n"
        "    threading.Thread(target=lambda: None).start()\n"
        "except RuntimeError:\n"
        "    return {'success': False, 'error': 'no session'}\n"
        "return {'success': True}\n"
    )
    result = execute_driver_method(_make_driver_dir(_driver(body)), "status", {}, timeout=30)
    assert result["success"] is True
    assert result["output"] == {"success": False, "error": "no session"}


# --- the stored run --------------------------------------------------------------------

_TEXT_MARK = "MARK-1747-driver-text"


@_needs_a_refusal
async def test_the_run_stores_the_fixed_text_and_no_driver_text(monkeypatch, caplog, run_tables):
    """Through run_driver_action: the run is FAILED with the fixed text and no output,
    no row holds the driver's message, and the message goes to the one log line a
    raise always writes (CFG-SBX-7), never to a row."""
    monkeypatch.setattr(driver_sandbox.settings, "driver_rlimit_nproc", 1)
    body = (
        "try:\n"
        "    threading.Thread(target=lambda: None).start()\n"
        "except RuntimeError as exc:\n"
        f"    raise DeviceError('{_TEXT_MARK}') from exc\n"
    )
    driver_dir = _make_driver_dir(_driver(body))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=driver_dir))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    device = {
        "id": str(uuid.uuid4()),
        "template_id": str(uuid.uuid4()),
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "abc",
        "driver_filename": "d.zip",
        "connection_type": "Management",
        "field_data": {},
        "name": "limited-device",
    }

    with caplog.at_level(logging.ERROR, logger="app.services.execution_service"):
        async with TestSessionLocal() as db:
            run = await run_driver_action(db, device, {"sections": []}, "status", uuid.uuid4())

    assert (run.status, run.error, run.output) == ("FAILED", LIMIT_REFUSED_ERROR, None)
    await assert_text_stored_nowhere(TestSessionLocal, text=_TEXT_MARK)
    assert [r.getMessage() for r in caplog.records if _TEXT_MARK in r.getMessage()] == [
        f"Driver call raised DeviceError on run {run.id}: {_TEXT_MARK}"
    ]
