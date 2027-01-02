"""The driver answer channel through the readers of a driver's answer (issue #1701).

A driver that writes to stdout used to lose its answer: the run stored
`{"raw_output": ...}` as a success and every reader missed `success`, `reachable`,
`instance_ref`, and `has_schema`. Each test here runs real driver children through the
real sandbox (no `_run_child` stub) for every case of the stray-output table
(`tests/_stray_output_cases.py`) and checks the reader's verdict on the driver's own
answer: the run-level rule (`driver_result_failed`, through `run_driver_action`), the
health poll (`fire_poll`), the recipe rules (`recipe_reported_success`,
`created_instance_ref`, `recipe_session_succeeded`), and the config-schema extraction.
Only the driver load, the driver metadata read, and the inventory fetches are
replaced. The last tests pin what is stored for an exit 0 without one JSON document.
"""

import json
import logging
import os
import tempfile
import textwrap
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.database import Base
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import ExecutionRun
from app.services import driver_sandbox, health_scheduler
from app.services import execution_service as ex_service
from app.services.driver_loader import extract_config_schema_json
from app.services.driver_sandbox import execute_driver_method, extract_config_schema
from app.services.execution_service import run_driver_action
from app.services.health_scheduler import fire_poll
from app.services.recipe_result import (
    created_instance_ref,
    recipe_reported_success,
    recipe_session_succeeded,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import assert_text_stored_nowhere
from tests._stray_output_cases import FIND_ANSWER_FD, STRAY_CASES, driver_source

# Real children; a defect that leaves a call waiting fails within this bound. Every
# test makes its temporary files in a root of its own, which must hold no leftovers
# when it ends (conftest.py).
pytestmark = [pytest.mark.timeout(120), pytest.mark.usefixtures("private_temp_root")]

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

REFUSED = {"success": False, "error": "device refused"}
UNREACHABLE = {"reachable": False, "error": "no route to device"}
CREATED = {"success": True, "instance_ref": "inst-42"}
SCHEMA = {"type": "object", "properties": {"commands": {"type": "array"}}}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    health_scheduler._template_cache.clear()
    yield
    health_scheduler._template_cache.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _make_driver_dir(driver_code: str) -> str:
    tmpdir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(tmpdir, "driver.py"), "w") as f:
        f.write(driver_code)
    return tmpdir


def _device() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "template_id": str(uuid.uuid4()),
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "abc",
        "driver_filename": "d.zip",
        "connection_type": "Management",
        "field_data": {},
        "name": "printing-device",
    }


def _use_driver(monkeypatch, driver_dir: str) -> None:
    """The real run path with the package already on disk: only the load and the
    metadata read are replaced; the sandbox runs for real."""
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=driver_dir))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))


async def _run(monkeypatch, driver_code: str, action: str) -> ExecutionRun:
    _use_driver(monkeypatch, _make_driver_dir(driver_code))
    async with TestSessionLocal() as db:
        return await run_driver_action(
            db, _device(), {"sections": []}, action, uuid.uuid4(), initiator="user"
        )


# --- the run-level rule (driver_result_failed, through run_driver_action) ---


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
async def test_a_printing_driver_that_answers_failure_runs_failed(monkeypatch, case):
    """A driver that writes stray output and returns {"success": false} gives a
    FAILED run with the driver's own error and its answer as the stored output."""
    run = await _run(monkeypatch, driver_source(case, {"login": REFUSED}), "login")
    assert (run.status, run.error) == ("FAILED", "device refused")
    assert json.loads(run.output) == REFUSED
    assert case.marker not in run.output


# What a driver leaves behind when its method ends, which interpreter shutdown let
# decide the child's ending before the runner ended every call the same way
# (_runner._entry, issue #1701).
_LEFT_BEHIND = {
    # Aborted at shutdown on the stream lock it holds (signal 6).
    "daemon_thread_printing": (
        "threading.Thread(\n"
        "    target=lambda: [print('STRAY-daemon') for _ in iter(int, 1)], daemon=True\n"
        ").start()\n"
        "time.sleep(0.05)"
    ),
    # Joined at shutdown until the sandbox timeout.
    "non_daemon_thread_sleeping": "threading.Thread(target=time.sleep, args=(600,)).start()",
}


def _leaving_driver(left_behind: str, answer: dict) -> str:
    body = textwrap.indent(f"{left_behind}\nreturn {answer!r}", " " * 8)
    return f"""
import threading, time

class Driver:
    def __init__(self, context):
        pass
    def login(self):
{body}
"""


@pytest.mark.parametrize("left_behind", list(_LEFT_BEHIND.values()), ids=list(_LEFT_BEHIND))
@pytest.mark.parametrize(
    "answer, recorded",
    [
        (REFUSED, ("FAILED", "device refused")),
        ({"success": True, "detail": "ok"}, ("SUCCESS", None)),
    ],
    ids=["answers_failure", "answers_success"],
)
async def test_a_thread_the_driver_leaves_never_decides_the_runs_status(
    monkeypatch, left_behind, answer, recorded
):
    """A thread the driver leaves running when its method returns does not decide
    the run: the run is judged by the driver's own answer (`driver_result_failed`),
    never failed by a signal or a timeout, and its output is that answer."""
    run = await _run(monkeypatch, _leaving_driver(left_behind, answer), "login")
    assert (run.status, run.error) == recorded
    assert json.loads(run.output) == answer


async def test_limit_an_exit_callback_that_ends_the_process_decides_the_runs_status(
    monkeypatch,
):
    """The stated limit (CFG-SBX-6): an exit callback is driver code, and one that
    ends the process with status 3 after the method answered success still
    fails the run as an unstructured exit, with no output stored."""
    driver = """
import atexit, os
atexit.register(lambda: os._exit(3))

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        return {"success": True}
"""
    run = await _run(monkeypatch, driver, "login")
    assert (run.status, run.error, run.output) == (
        "FAILED",
        "driver process exited with status 3",
        None,
    )


# --- the health poll (fire_poll) ---


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
async def test_a_printing_status_that_answers_unreachable_degrades_the_device(monkeypatch, case):
    """A `status` that writes stray output and returns {"reachable": false} keeps
    a SUCCESS run whose output is the answer, and the poll marks the device
    DEGRADED with one consecutive failure."""
    device = _device()
    device_id = uuid.UUID(device["id"])
    driver = driver_source(
        case,
        {"login": {"success": True}, "status": UNREACHABLE, "logout": {"success": True}},
    )
    _use_driver(monkeypatch, _make_driver_dir(driver))
    monkeypatch.setattr(health_scheduler, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        health_scheduler, "fetch_template", AsyncMock(return_value={"sections": []})
    )
    async with TestSessionLocal() as db:
        db.add(DeviceHealthStatus(device_id=device_id, next_poll_at=datetime.now(timezone.utc)))
        await db.commit()

    await fire_poll(TestSessionLocal, device_id, 60)

    async with TestSessionLocal() as db:
        row = await db.get(DeviceHealthStatus, device_id)
        (status_run,) = (
            (
                await db.execute(
                    select(ExecutionRun).where(
                        ExecutionRun.device_id == device_id, ExecutionRun.action == "status"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert status_run.status == "SUCCESS"
    assert json.loads(status_run.output) == UNREACHABLE
    assert (row.last_status, row.consecutive_failures) == ("DEGRADED", 1)


# --- the recipe rules (recipe_result) ---


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
def test_a_printing_create_instance_is_judged_by_its_answer(case):
    """A create_instance that writes stray output and returns success with an
    instance_ref is a successful create with that ref; a login that writes
    stray output and returns {"success": false} is a failed session."""
    answers = {"create_instance": CREATED, "login": REFUSED}
    driver_dir = _make_driver_dir(driver_source(case, answers))
    created = execute_driver_method(driver_dir, "create_instance", {}, timeout=60)
    assert recipe_reported_success(created) is True
    assert created_instance_ref(created) == "inst-42"
    login = execute_driver_method(driver_dir, "login", {}, timeout=60)
    assert login["success"] is True
    assert recipe_session_succeeded(login) is False


# --- the config-schema extraction ---


@pytest.mark.parametrize("case", STRAY_CASES, ids=lambda c: c.name)
def test_a_printing_driver_still_publishes_its_config_schema(case):
    """A driver that writes stray output at import or inside config_schema()
    still publishes its schema, through the sandbox and through the load path."""
    driver_dir = _make_driver_dir(driver_source(case, {}, config_schema=SCHEMA))
    result = extract_config_schema(driver_dir)
    assert result["success"] is True, result
    assert result["output"] == {"has_schema": True, "schema": SCHEMA}
    assert extract_config_schema_json(Path(driver_dir), driver_id=uuid.uuid4()) == json.dumps(
        SCHEMA
    )


def test_a_config_schema_that_exits_before_answering_publishes_no_schema():
    """config_schema() that ends the child with exit 0 before the runner answers
    is a failed extraction with the fixed error, so the load path treats the
    driver as publishing no schema."""
    driver = """
import sys

class Driver:
    @classmethod
    def config_schema(cls):
        sys.exit(0)
"""
    driver_dir = _make_driver_dir(driver)
    result = extract_config_schema(driver_dir)
    assert (result["success"], result["output"]) == (False, None)
    assert result["error"] == "driver process exited 0 without an answer"
    assert extract_config_schema_json(Path(driver_dir), driver_id=uuid.uuid4()) is None


# --- what is stored for an exit 0 without one JSON document ---


async def test_an_exit_zero_without_an_answer_is_stored_failed_with_the_fixed_error(
    monkeypatch, caplog
):
    """A method that prints and then calls sys.exit(0): the run is FAILED with
    `driver process exited 0 without an answer` and no output; the service's log
    line for the run tells the printed text by its length, and no row holds it."""
    driver = """
import sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        print("STRAY-exit-early")
        sys.exit(0)
"""
    with caplog.at_level(logging.ERROR, logger="app.services.execution_service"):
        run = await _run(monkeypatch, driver, "login")
    assert (run.status, run.error, run.output) == (
        "FAILED",
        "driver process exited 0 without an answer",
        None,
    )
    assert [r.getMessage() for r in caplog.records] == [
        f"Driver process failed on run {run.id} (driver process exited 0 without an answer); "
        "it wrote 17 characters"
    ]
    await assert_text_stored_nowhere(TestSessionLocal, text="STRAY-exit-early")


async def test_an_answer_that_is_not_json_is_stored_failed_with_the_fixed_error(monkeypatch):
    """A driver that writes to the answer channel itself ahead of the runner's
    answer: the run is FAILED with `driver process exited 0 with an answer that
    is not JSON` and no output, and the text it wrote is in no row."""
    driver = (
        FIND_ANSWER_FD
        + """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.write(_find_answer_fd(), b"FOREIGN-not-json")
        return {"success": True}
"""
    )
    run = await _run(monkeypatch, driver, "login")
    assert (run.status, run.error, run.output) == (
        "FAILED",
        driver_sandbox.ANSWER_UNPARSABLE_ERROR,
        None,
    )
    assert run.error == "driver process exited 0 with an answer that is not JSON"
    await assert_text_stored_nowhere(TestSessionLocal, text="FOREIGN")


# --- the recorded class name, through the run path (CFG-SBX-7) ---

# Every refused name below holds this text, so a scan for it covers every form.
_NAME_MARK = "NAMEMARK"


def _raising_a_class_named(name: str) -> str:
    """A driver whose method raises an exception class whose `__name__` is `name`."""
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
        raise _Raised("message-MSGMARK")
"""


@pytest.mark.parametrize(
    "name",
    [
        _NAME_MARK + "E" * (129 - len(_NAME_MARK)),
        _NAME_MARK + " Space",
        _NAME_MARK + "\nLine",
        _NAME_MARK + "\x00Nul",
        "<b>" + _NAME_MARK + "</b>",
        _NAME_MARK + "é",
        _NAME_MARK + "\ud800",
    ],
    ids=["129_characters", "space", "newline", "nul", "markup", "non_ascii", "lone_surrogate"],
)
async def test_a_class_name_not_recorded_is_stored_and_logged_nowhere(monkeypatch, caplog, name):
    """A run whose driver raised a class the sandbox does not record is FAILED with
    the fixed error and no output, and nothing of the name is in any row or any
    log record."""
    with caplog.at_level(logging.DEBUG):
        run = await _run(monkeypatch, _raising_a_class_named(name), "login")
    assert (run.status, run.error, run.output) == (
        "FAILED",
        "driver raised an exception whose class name is not recorded",
        None,
    )
    await assert_text_stored_nowhere(TestSessionLocal, text=_NAME_MARK)
    for record in caplog.records:
        assert _NAME_MARK not in record.getMessage()
        assert all(_NAME_MARK not in str(value) for value in vars(record).values())


async def test_the_longest_class_name_recorded_is_stored_and_logged(monkeypatch, caplog):
    """The counterpart: a 128-character class name is the run's error and the
    service's one log line for the raise, so the scans above read real records."""
    name = _NAME_MARK + "E" * (128 - len(_NAME_MARK))
    with caplog.at_level(logging.ERROR, logger="app.services.execution_service"):
        run = await _run(monkeypatch, _raising_a_class_named(name), "login")
    assert (run.status, run.error, run.output) == ("FAILED", f"driver raised {name}", None)
    assert [r.getMessage() for r in caplog.records if _NAME_MARK in r.getMessage()] == [
        f"Driver call raised {name} on run {run.id}; its message has 15 characters"
    ]


# --- an answer this process cannot read (issue #1836 review) ---

# A driver that lifts its own digit limit returns an integer the parent's json.loads
# refuses with ValueError (past 4300 digits).
_BIG_INTEGER_DRIVER = """
import sys

class Driver:
    def __init__(self, context):
        pass
    def login(self):
        sys.set_int_max_str_digits(0)
        return {"success": True, "n": 10**5000}
"""

# A driver that writes, as its whole answer, an array nested past the parent's
# recursion limit and ends the process before the runner answers.
_DEEP_ANSWER_DRIVER = (
    FIND_ANSWER_FD
    + """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        os.write(_find_answer_fd(), b"[" * 200000 + b"]" * 200000)
        os._exit(0)
"""
)

# A driver that writes a whole failure answer holding an integer past the digit limit,
# then ends the process with status 1, as the runner does after a failure answer.
_BIG_INTEGER_FAILURE_ANSWER_DRIVER = (
    FIND_ANSWER_FD
    + """
class Driver:
    def __init__(self, context):
        pass
    def login(self):
        answer = (
            b'#driver-raised {"exception_class": "RuntimeError", "message": "m", "n": '
            + b"9" * 5000
            + b"}"
        )
        os.write(_find_answer_fd(), answer)
        os._exit(1)
"""
)


@pytest.mark.parametrize(
    "driver",
    [_BIG_INTEGER_DRIVER, _DEEP_ANSWER_DRIVER],
    ids=["integer-past-the-digit-limit", "nesting-past-the-recursion-limit"],
)
def test_an_answer_this_process_cannot_read_is_the_fixed_not_json_failure(driver):
    """The parent's json.loads raised ValueError (digit limit) or RecursionError, out of
    the sandbox: a 500 through the validation route. It is the fixed not-JSON failure."""
    result = execute_driver_method(_make_driver_dir(driver), "login", {})
    assert (result["success"], result["output"], result["error"]) == (
        False,
        None,
        driver_sandbox.ANSWER_UNPARSABLE_ERROR,
    )


def test_a_failure_answer_this_process_cannot_read_is_no_failure_answer():
    """The twin in `_parse_failure_answer`: the marker followed by JSON the parent cannot
    read is not a failure answer, so the exit status decides, as for any other text."""
    assert driver_sandbox.FAILURE_ANSWER_MARKER == "#driver-raised "
    result = execute_driver_method(
        _make_driver_dir(_BIG_INTEGER_FAILURE_ANSWER_DRIVER), "login", {}
    )
    assert (result["success"], result["output"], result["error"]) == (
        False,
        None,
        "driver process exited with status 1",
    )
    assert "exception_class" not in result


async def test_a_run_whose_answer_cannot_be_read_is_stored_failed_with_the_fixed_error(
    monkeypatch,
):
    """Through run_driver_action: before the fix the ValueError escaped the sandbox
    after the run was set RUNNING, and the run guard stored `execution failed:
    ValueError`. Now the run is FAILED with the fixed not-JSON error and no output."""
    run = await _run(monkeypatch, _BIG_INTEGER_DRIVER, "login")
    assert (run.status, run.error, run.output) == (
        "FAILED",
        driver_sandbox.ANSWER_UNPARSABLE_ERROR,
        None,
    )
