"""Tests for execution API endpoints with mocked driver execution."""

import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import ExecutionRun
from app.models.outbox import OutboxEvent
from app.routers.executions import _require_internal_token, get_current_user_payload, require_admin
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests._driver_audit import (
    RAISED_MARKER,
    RUN_RAISED_ERROR,
    SandboxRecorder,
    assert_text_stored_nowhere,
)
from tests._status_unreachable_cases import DRIVER_CASES, UNREACHABLE_DRIVER_CASES

ADMIN_ID = str(uuid.uuid4())
USER_ID = str(uuid.uuid4())
DEVICE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())

ADMIN_PAYLOAD = {"sub": ADMIN_ID, "username": "admin", "role": "admin"}

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

MOCK_DEVICE = {
    "id": DEVICE_ID,
    "name": "L1-Switch-01",
    "template_id": TEMPLATE_ID,
    "driver_id": DRIVER_ID,
    "driver_sha256": "abc123",
    "driver_filename": "driver.zip",
    "connection_type": "Layer 1 Switch",
    "field_data": {"ip_address": "10.0.1.50", "password": "secret"},
}

MOCK_TEMPLATE = {
    "id": TEMPLATE_ID,
    "name": "Test Template",
    "sections": [
        {
            "name": "Credentials",
            "fields": [
                {"key": "ip_address", "type": "string"},
                {"key": "password", "type": "password"},
            ],
        }
    ],
}

MOCK_SUCCESS_RESULT = {
    "success": True,
    "output": {"result": True},
    "error": None,
    "duration_ms": 100,
}

MOCK_FAILURE_RESULT = {
    "success": False,
    "output": None,
    "error": "Connection refused",
    "duration_ms": 50,
}

MOCK_TIMEOUT_RESULT = {
    "success": False,
    "output": None,
    "error": "Execution timed out after 30s",
    "duration_ms": 30000,
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


def _override_admin():
    return ADMIN_PAYLOAD


def _override_internal_token():
    return None


def _mock_fetch_device(device_data):
    async def _fetch(device_id):
        return device_data

    return _fetch


def _mock_fetch_template(template_data):
    async def _fetch(template_id):
        return template_data

    return _fetch


@pytest.fixture
async def admin_client():
    app.dependency_overrides[get_current_user_payload] = _override_admin
    app.dependency_overrides[require_admin] = _override_admin
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def internal_client():
    app.dependency_overrides[_require_internal_token] = _override_internal_token
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# --- POST /execute: successful execution ---


@pytest.mark.asyncio
async def test_execute_success(admin_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "status",
                "user_id": USER_ID,
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "SUCCESS"
    assert data["action"] == "status"
    assert data["device_id"] == DEVICE_ID
    assert data["driver_sha256"] == "abc123"
    assert data["duration_ms"] == 100
    # Password should be redacted in input_params
    assert data["input_params"]["HERD_password"] == "***REDACTED***"
    assert data["input_params"]["HERD_ip_address"] == "10.0.1.50"


@pytest.mark.asyncio
async def test_execute_with_ports(admin_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "connect_ports",
                "user_id": USER_ID,
                "port_a": "1/1/1",
                "port_b": "1/1/2",
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["port_a"] == "1/1/1"
    assert data["port_b"] == "1/1/2"
    assert data["action"] == "connect_ports"


# --- POST /execute: failure cases ---


@pytest.mark.asyncio
async def test_execute_driver_load_failure(admin_client):
    resp = await _execute_with_load_failure(admin_client, ValueError("Missing driver.py"))
    assert resp.status_code == 201  # run record created, status=FAILED
    data = resp.json()
    assert data["status"] == "FAILED"
    # A load-failure error is a fixed, HERD-authored string carrying only a
    # class name (issue #840, extended to driver-load failures): never the
    # raw exception text, which drove the API response before this fix.
    assert data["error"] == "driver load failed: ValueError"
    assert "Missing driver.py" not in data["error"]


@pytest.mark.asyncio
async def test_execute_driver_load_failure_never_returns_foreign_text(admin_client):
    """A load failure whose cause carries a distinctive foreign string (a
    wrapped storage/library exception, per issue #840/#887) must never surface
    it on the API response; only the class name of the underlying cause may
    appear, and the row-stored sentinel proof lives in
    test_driver_load_sanitize_run.py.
    """
    sentinel = "http://secret-internal-host/leak"
    inner = RuntimeError(f"boom at {sentinel}")
    exc = ValueError("Driver validation failed")
    exc.__cause__ = inner

    resp = await _execute_with_load_failure(admin_client, exc)
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "FAILED"
    assert data["error"] == "driver load failed: RuntimeError"
    body_text = resp.text
    assert sentinel not in body_text
    assert "Driver validation failed" not in body_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route, raising",
    [("/execute", "login"), ("/device-check", "login"), ("/device-check", "status")],
    ids=["execute", "device_check_login", "device_check_status"],
)
async def test_a_raised_sandbox_call_is_answered_by_class_name_only(
    admin_client, internal_client, route, raising
):
    """A manual run and a device check whose sandbox call raises answer the run's
    error as `execution failed: SandboxCallRaised` (CFG-RUNSTATE-5), and the exception's
    message is in neither that answer, the run list, nor any row."""
    recorder = SandboxRecorder(raises=(raising,))
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch("app.services.execution_service.execute_driver_method", side_effect=recorder),
    ):
        body = {"device_id": DEVICE_ID, "user_id": USER_ID}
        if route == "/execute":
            body["action"] = "login"
            resp = await admin_client.post(route, json=body)
        else:
            resp = await internal_client.post(route, json=body)
    assert resp.status_code == (201 if route == "/execute" else 200), resp.text
    assert recorder.of(raising), "the raising call was made"
    assert (resp.json()["status"], resp.json()["error"]) == ("FAILED", RUN_RAISED_ERROR)
    listed = await admin_client.get("/runs")
    assert listed.status_code == 200
    raised_runs = [r for r in listed.json()["items"] if r["action"] == raising]
    assert [(r["status"], r["error"]) for r in raised_runs] == [("FAILED", RUN_RAISED_ERROR)]
    assert RAISED_MARKER not in resp.text + listed.text
    await assert_text_stored_nowhere(TestSessionLocal)


async def _execute_with_load_failure(admin_client, load_driver_exc: Exception):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            side_effect=load_driver_exc,
        ),
    ):
        return await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )


@pytest.mark.asyncio
async def test_execute_driver_failure(admin_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_FAILURE_RESULT,
        ),
    ):
        resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "FAILED"
    assert "Connection refused" in data["error"]


@pytest.mark.asyncio
async def test_execute_timeout(admin_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_TIMEOUT_RESULT,
        ),
    ):
        resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "status",
                "user_id": USER_ID,
            },
        )
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "TIMEOUT"
    assert "timed out" in data["error"]


# --- POST /device-check ---


@pytest.mark.asyncio
async def test_device_check_success(internal_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        resp = await internal_client.post(
            "/device-check",
            json={
                "device_id": DEVICE_ID,
                "user_id": USER_ID,
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["device_id"] == DEVICE_ID
    assert data["status"] == "SUCCESS"


@pytest.mark.asyncio
async def test_device_check_login_failure(internal_client):
    """If login fails, device check returns FAILED without running status."""
    call_count = 0

    def mock_execute(**kwargs):
        nonlocal call_count
        call_count += 1
        action = kwargs.get("action", "")
        if action == "login":
            return MOCK_FAILURE_RESULT
        return MOCK_SUCCESS_RESULT

    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            side_effect=lambda **kwargs: mock_execute(**kwargs),
        ),
    ):
        resp = await internal_client.post(
            "/device-check",
            json={
                "device_id": DEVICE_ID,
                "user_id": USER_ID,
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "FAILED"
    assert data["error"] is not None


# --- a driver that writes to stdout, through the API with a real sandbox (issue #1701) ---

# Writes to stdout every common way (at import, in the method, through descriptor 1,
# from a child process) and to stderr, then answers. Only the device and template
# fetches and the driver load are replaced; the sandbox runs this package for real.
PRINTING_DRIVER = """
import os, subprocess, sys

print("STRAY-import")

class Driver:
    def __init__(self, context):
        print("STRAY-init")

    def _chatter(self):
        print("STRAY-method")
        os.write(1, b"STRAY-fd-1\\n")
        subprocess.run([sys.executable, "-c", "print('STRAY-child')"], check=True)
        sys.stderr.write("STRAY-stderr\\n")

    def login(self):
        self._chatter()
        return LOGIN_ANSWER

    def status(self):
        self._chatter()
        return {"reachable": True, "version": "9.1", "ports": ["eth1", "eth2"]}

    def logout(self):
        self._chatter()
        return {"success": True}
"""


def _printing_driver_dir(login_answer: dict) -> str:
    driver_dir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(driver_dir, "driver.py"), "w") as f:
        f.write(PRINTING_DRIVER.replace("LOGIN_ANSWER", repr(login_answer)))
    return driver_dir


def _real_sandbox_patches(driver_dir: str):
    return (
        patch("app.routers.executions.fetch_device", side_effect=_mock_fetch_device(MOCK_DEVICE)),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value=driver_dir,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("private_temp_root")
async def test_execute_a_printing_driver_that_answers_failure_is_failed(admin_client):
    """POST /execute, action login: the driver writes to stdout and returns
    {"success": false}; the run answers FAILED with the driver's own error and
    its answer as the output, and no stray text is in the answer."""
    answer = {"success": False, "error": "device refused"}
    device_patch, template_patch, load_patch = _real_sandbox_patches(_printing_driver_dir(answer))
    with device_patch, template_patch, load_patch:
        resp = await admin_client.post(
            "/execute",
            json={"device_id": DEVICE_ID, "action": "login", "user_id": USER_ID},
        )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert (data["status"], data["error"]) == ("FAILED", "device refused")
    assert json.loads(data["output"]) == answer
    assert "STRAY" not in resp.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("private_temp_root")
async def test_device_check_returns_the_real_answer_of_a_printing_status(internal_client):
    """POST /device-check: login, status, and logout all write to stdout; the
    check answers SUCCESS with the status method's own return value."""
    driver_dir = _printing_driver_dir({"success": True})
    device_patch, template_patch, load_patch = _real_sandbox_patches(driver_dir)
    with device_patch, template_patch, load_patch:
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert (data["status"], data["error"]) == ("SUCCESS", None)
    assert json.loads(data["output"]) == {
        "reachable": True,
        "version": "9.1",
        "ports": ["eth1", "eth2"],
    }
    assert "STRAY" not in resp.text


# --- A `status` answer that says the device is unreachable (issue #1702) ---
#
# One predicate (`status_output_says_unreachable`) decides whether a `status`
# answer reports the device unreachable. The device check reports a DEVICE
# verdict, so it applies it: FAILED with the fixed error, the run row left
# SUCCESS. `POST /execute` and a retry report the RUN, so they do not: the run
# records what the driver call did (CFG-RUNSTATE-4). These tests stub only the
# sandbox seam, so the real run_driver_action decides and stores each run.

SESSION_ANSWER = {"success": True, "output": {"ok": True}, "error": None, "duration_ms": 1}


def _status_answer(output) -> dict:
    return {"success": True, "output": output, "error": None, "duration_ms": 7}


def _answers_by_action(answers: dict, called: list[str]):
    """execute_driver_method stub: each action answers from `answers`, login
    and logout default to a clean session answer; records the actions run. An
    exception instance as the answer is raised, the way a sandbox call raises
    inside this process (an OSError from the spawn, for example)."""

    def _run(**kwargs):
        called.append(kwargs["action"])
        answer = answers.get(kwargs["action"], SESSION_ANSWER)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return _run


@contextmanager
def _sandbox_answering(answers: dict, called: list[str]):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            side_effect=_answers_by_action(answers, called),
        ),
    ):
        yield


async def _runs_by_action() -> dict[str, ExecutionRun]:
    async with TestSessionLocal() as db:
        runs = (await db.execute(select(ExecutionRun))).scalars().all()
    by_action = {run.action: run for run in runs}
    assert len(by_action) == len(runs), "one run per action"
    return by_action


@pytest.mark.asyncio
@pytest.mark.parametrize("case", DRIVER_CASES, ids=lambda c: c.id)
async def test_device_check_verdict_follows_the_shared_predicate(internal_client, case):
    """OPS-HEALTH-9: every driver-producible row of the predicate's table.

    An unreachable answer is `FAILED` with `device reported unreachable`; any
    other answer is the run's own `SUCCESS` with no error. `run_id` and
    `output` are the status run's either way, and the run row stays `SUCCESS`
    with the stored output.
    """
    called: list[str] = []
    with _sandbox_answering({"status": _status_answer(case.answer)}, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200
    assert called == ["login", "status", "logout"]
    runs = await _runs_by_action()
    assert set(runs) == {"login", "status", "logout"}
    status_run = runs["status"]
    assert resp.json() == {
        "run_id": str(status_run.id),
        "device_id": DEVICE_ID,
        "status": "FAILED" if case.unreachable else "SUCCESS",
        "output": case.stored,
        "error": "device reported unreachable" if case.unreachable else None,
    }
    assert status_run.status == "SUCCESS"
    assert status_run.error is None
    assert status_run.output == case.stored
    assert all(run.status == "SUCCESS" for run in runs.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_result", "stored", "expected_status", "expected_error"),
    [
        # The driver's own result fails the run (CFG-RUNSTATE-4): its stored
        # output also says unreachable, at either place, but the run's status
        # and error win.
        (
            _status_answer({"success": False, "reachable": False}),
            '{"success": false, "reachable": false}',
            "FAILED",
            "driver reported failure",
        ),
        (
            _status_answer({"success": False, "output": {"reachable": False}}),
            '{"success": false, "output": {"reachable": false}}',
            "FAILED",
            "driver reported failure",
        ),
        # The sandbox timed out: TIMEOUT with the sandbox's error.
        (
            {
                "success": False,
                "output": None,
                "error": "Execution timed out after 30s",
                "duration_ms": 30000,
            },
            None,
            "TIMEOUT",
            "Execution timed out after 30s",
        ),
    ],
    ids=["driver-result-failed-top", "driver-result-failed-nested", "timeout"],
)
async def test_device_check_status_run_that_failed_keeps_its_own_verdict(
    internal_client, status_result, stored, expected_status, expected_error
):
    """The predicate is read only on a status run that ended `SUCCESS`.

    A `{"success": false}` answer whose stored output also says unreachable is
    the run's `FAILED` and its `driver reported failure`, not the fixed
    unreachable text; a timeout is the run's `TIMEOUT` and the sandbox's error.
    """
    called: list[str] = []
    with _sandbox_answering({"status": status_result}, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200
    assert called == ["login", "status", "logout"]
    status_run = (await _runs_by_action())["status"]
    assert status_run.status == expected_status
    assert resp.json() == {
        "run_id": str(status_run.id),
        "device_id": DEVICE_ID,
        "status": expected_status,
        "output": stored,
        "error": expected_error,
    }


@pytest.mark.asyncio
async def test_device_check_reads_reachability_on_the_status_run_only(internal_client):
    """A `login` or `logout` answer that says unreachable is not a device verdict.

    Both are clean exits, so both runs are SUCCESS; the check judges the
    `status` answer alone, which says reachable.
    """
    unreachable = _status_answer({"reachable": False})
    called: list[str] = []
    answers = {
        "login": unreachable,
        "status": _status_answer({"reachable": True}),
        "logout": unreachable,
    }
    with _sandbox_answering(answers, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200
    runs = await _runs_by_action()
    assert resp.json() == {
        "run_id": str(runs["status"].id),
        "device_id": DEVICE_ID,
        "status": "SUCCESS",
        "output": '{"reachable": true}',
        "error": None,
    }
    assert runs["login"].status == "SUCCESS"
    assert runs["login"].output == '{"reachable": false}'
    assert runs["logout"].status == "SUCCESS"


@pytest.mark.asyncio
async def test_device_check_login_failure_short_circuits_before_status(internal_client):
    """OPS-HEALTH-8, exact: a failed login answers its own run and runs nothing else."""
    called: list[str] = []
    answers = {"login": _status_answer({"success": False, "reachable": False})}
    with _sandbox_answering(answers, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200
    assert called == ["login"]
    runs = await _runs_by_action()
    assert set(runs) == {"login"}
    assert resp.json() == {
        "run_id": str(runs["login"].id),
        "device_id": DEVICE_ID,
        "status": "FAILED",
        "output": None,
        "error": "driver reported failure",
    }


# Each status answer and the exact check answer it gets, whatever logout does.
_STATUS_ANSWERS_AND_VERDICTS = [
    pytest.param(
        _status_answer({"reachable": True}),
        ("SUCCESS", '{"reachable": true}', None),
        id="status-reachable",
    ),
    pytest.param(
        _status_answer({"reachable": False}),
        ("FAILED", '{"reachable": false}', "device reported unreachable"),
        id="status-unreachable",
    ),
    pytest.param(
        _status_answer({"success": False, "reachable": False}),
        ("FAILED", '{"success": false, "reachable": false}', "driver reported failure"),
        id="status-run-failed",
    ),
    pytest.param(
        RuntimeError("status call raised"),
        ("FAILED", None, "execution failed: RuntimeError"),
        id="status-run-raised",
    ),
]

# How logout ends, and the logout run row it leaves.
_LOGOUT_OUTCOMES = [
    pytest.param(SESSION_ANSWER, ("SUCCESS", None), id="logout-success"),
    pytest.param(
        _status_answer({"success": False}),
        ("FAILED", "driver reported failure"),
        id="logout-driver-result-failed",
    ),
    pytest.param(MOCK_FAILURE_RESULT, ("FAILED", "Connection refused"), id="logout-sandbox-failed"),
    pytest.param(
        MOCK_TIMEOUT_RESULT, ("TIMEOUT", "Execution timed out after 30s"), id="logout-timeout"
    ),
    pytest.param(
        RuntimeError("logout call raised"),
        ("FAILED", "execution failed: RuntimeError"),
        id="logout-raised-runtime-error",
    ),
    pytest.param(
        OSError("spawn failed"),
        ("FAILED", "execution failed: OSError"),
        id="logout-raised-os-error",
    ),
    pytest.param(
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ("FAILED", "execution failed: UnicodeDecodeError"),
        id="logout-raised-unicode-decode-error",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("logout_answer", "logout_row"), _LOGOUT_OUTCOMES)
@pytest.mark.parametrize(("status_answer", "verdict"), _STATUS_ANSWERS_AND_VERDICTS)
async def test_device_check_answer_does_not_depend_on_logout(
    internal_client, status_answer, verdict, logout_answer, logout_row
):
    """OPS-HEALTH-9: the logout run's outcome is not reported, whatever it is.

    A logout whose sandbox call raises inside this process is finished by
    `_fail_run_unexpected`, which rolls the session back; before #1702's fix
    round the check read the status run after that and answered 500. The
    answer here is the same for every logout outcome, and the logout run is
    still recorded as it ended.
    """
    called: list[str] = []
    answers = {"status": status_answer, "logout": logout_answer}
    with _sandbox_answering(answers, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200, resp.text
    assert called == ["login", "status", "logout"]
    runs = await _runs_by_action()
    expected_status, expected_output, expected_error = verdict
    assert resp.json() == {
        "run_id": str(runs["status"].id),
        "device_id": DEVICE_ID,
        "status": expected_status,
        "output": expected_output,
        "error": expected_error,
    }
    assert (runs["logout"].status, runs["logout"].error) == logout_row


@pytest.mark.asyncio
async def test_device_check_login_that_raises_short_circuits(internal_client):
    """OPS-HEALTH-8 when the login sandbox call raises inside this process.

    The login run is finished as `FAILED` with `execution failed: <ClassName>`,
    and the check answers that run without running `status` or `logout`.
    """
    called: list[str] = []
    with _sandbox_answering({"login": RuntimeError("login call raised")}, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200, resp.text
    assert called == ["login"]
    runs = await _runs_by_action()
    assert set(runs) == {"login"}
    assert resp.json() == {
        "run_id": str(runs["login"].id),
        "device_id": DEVICE_ID,
        "status": "FAILED",
        "output": None,
        "error": "execution failed: RuntimeError",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_output",
    [{"reachable": False}, {"reachable": True}],
    ids=["unreachable", "reachable"],
)
async def test_device_check_writes_no_health_row_and_stages_no_event(
    internal_client, status_output
):
    """OPS-HEALTH-10: the check writes no health row and stages no event.

    A FAILED verdict from the check is not a poll: the badge, the failure
    count, and the poll schedule are the poller's alone. Every column of the
    model is compared, `created_at` and `updated_at` included (seeded with
    explicit values), so even an UPDATE built through SQLAlchemy that rewrites
    a column to its own value is seen through `updated_at`'s `onupdate`. A raw
    SQL statement that changes no value leaves no trace in the row and is not
    seen; the rule pins writes, not statements.
    """
    device_uuid = uuid.UUID(DEVICE_ID)
    seeded_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=device_uuid,
                last_polled_at=seeded_at,
                last_status="HEALTHY",
                consecutive_failures=0,
                next_poll_at=seeded_at,
                created_at=seeded_at,
                updated_at=seeded_at,
            )
        )
        await db.commit()

    columns = [attr.key for attr in sa_inspect(DeviceHealthStatus).column_attrs]

    async def _health_rows() -> list[dict]:
        async with TestSessionLocal() as db:
            rows = (await db.execute(select(DeviceHealthStatus))).scalars().all()
            return [{key: getattr(r, key) for key in columns} for r in rows]

    before = await _health_rows()
    assert len(before) == 1
    assert {"created_at", "updated_at", "last_status", "next_poll_at"} <= set(before[0])
    assert before[0]["updated_at"].replace(tzinfo=timezone.utc) == seeded_at
    called: list[str] = []
    with _sandbox_answering({"status": _status_answer(status_output)}, called):
        resp = await internal_client.post(
            "/device-check", json={"device_id": DEVICE_ID, "user_id": USER_ID}
        )

    assert resp.status_code == 200
    assert called == ["login", "status", "logout"]
    assert await _health_rows() == before
    async with TestSessionLocal() as db:
        assert (await db.execute(select(OutboxEvent))).scalars().all() == []
    runs = await _runs_by_action()
    assert all(run.reservation_id is None for run in runs.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("case", UNREACHABLE_DRIVER_CASES, ids=lambda c: c.id)
async def test_manual_status_run_with_unreachable_answer_stays_success(admin_client, case):
    """CFG-RUNSTATE-4 under option (a) of #1702: `POST /execute` reports the run.

    The answer says the device is unreachable, but the driver call exited
    cleanly with no falsy `success`, so the run is `SUCCESS` with no error and
    the answer as its output. Only the device check and the poll read it.
    """
    called: list[str] = []
    with _sandbox_answering({"status": _status_answer(case.answer)}, called):
        resp = await admin_client.post(
            "/execute",
            json={"device_id": DEVICE_ID, "action": "status", "user_id": USER_ID},
        )

    assert resp.status_code == 201
    assert called == ["status"]
    data = resp.json()
    assert data["action"] == "status"
    assert data["status"] == "SUCCESS"
    assert data["error"] is None
    assert data["output"] == case.stored
    stored = (await _runs_by_action())["status"]
    assert (stored.status, stored.error, stored.output) == ("SUCCESS", None, case.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [c for c in UNREACHABLE_DRIVER_CASES if c.id in ("top-false", "nested-false")],
    ids=lambda c: c.id,
)
async def test_retry_of_status_run_with_unreachable_answer_stays_success(admin_client, case):
    """A retried `status` run reports the run too: SUCCESS, the answer as output.

    Only a FAILED or TIMEOUT run can be retried, so the original times out and
    the retry's driver answers unreachable.
    """
    timeout = {
        "success": False,
        "output": None,
        "error": "Execution timed out after 30s",
        "duration_ms": 30000,
    }
    called: list[str] = []
    with _sandbox_answering({"status": timeout}, called):
        original = await admin_client.post(
            "/execute",
            json={"device_id": DEVICE_ID, "action": "status", "user_id": USER_ID},
        )
    assert original.status_code == 201
    assert original.json()["status"] == "TIMEOUT"

    with _sandbox_answering({"status": _status_answer(case.answer)}, called):
        retry = await admin_client.post(f"/runs/{original.json()['id']}/retry")

    assert retry.status_code == 200
    assert called == ["status", "status"]
    data = retry.json()
    assert data["id"] != original.json()["id"]
    assert data["action"] == "status"
    assert data["status"] == "SUCCESS"
    assert data["error"] is None
    assert data["output"] == case.stored


@pytest.mark.asyncio
async def test_manual_non_status_action_with_unreachable_answer_stays_success(admin_client):
    """A `reachable` key on another action's answer is bare data to the run."""
    called: list[str] = []
    with _sandbox_answering({"login": _status_answer({"reachable": False})}, called):
        resp = await admin_client.post(
            "/execute",
            json={"device_id": DEVICE_ID, "action": "login", "user_id": USER_ID},
        )

    assert resp.status_code == 201
    data = resp.json()
    assert (data["action"], data["status"], data["error"], data["output"]) == (
        "login",
        "SUCCESS",
        None,
        '{"reachable": false}',
    )


# --- POST /runs/{id}/retry ---


@pytest.mark.asyncio
async def test_retry_failed_run(admin_client):
    """Create a failed run, then retry it successfully."""
    # First create a failed run
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_FAILURE_RESULT,
        ),
    ):
        create_resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )
    assert create_resp.status_code == 201
    failed_run = create_resp.json()
    assert failed_run["status"] == "FAILED"

    # Now retry it
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        retry_resp = await admin_client.post(f"/runs/{failed_run['id']}/retry")
    assert retry_resp.status_code == 200
    retry_data = retry_resp.json()
    assert retry_data["status"] == "SUCCESS"
    assert retry_data["id"] != failed_run["id"]  # new run


@pytest.mark.asyncio
async def test_retry_success_run_rejected(admin_client):
    """Cannot retry a successful run."""
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        create_resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "status",
                "user_id": USER_ID,
            },
        )
    assert create_resp.status_code == 201
    success_run = create_resp.json()
    assert success_run["status"] == "SUCCESS"

    resp = await admin_client.post(f"/runs/{success_run['id']}/retry")
    assert resp.status_code == 400
    assert "Only failed or timed-out" in resp.json()["detail"]


# --- GET /runs with data ---


@pytest.mark.asyncio
async def test_list_runs_with_data(admin_client):
    """Create runs and verify list returns them."""
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )
        await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "status",
                "user_id": USER_ID,
            },
        )

    resp = await admin_client.get("/runs")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert len(data["items"]) == 2


@pytest.mark.asyncio
async def test_list_runs_filter_by_status(admin_client):
    """Filter runs by status."""
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_FAILURE_RESULT,
        ),
    ):
        await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "login",
                "user_id": USER_ID,
            },
        )

    resp = await admin_client.get("/runs?status=SUCCESS")
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["status"] == "SUCCESS"


# --- GET /runs/{id} with data ---


@pytest.mark.asyncio
async def test_get_run_detail(admin_client):
    with (
        patch(
            "app.routers.executions.fetch_device",
            side_effect=_mock_fetch_device(MOCK_DEVICE),
        ),
        patch(
            "app.routers.executions.fetch_template",
            side_effect=_mock_fetch_template(MOCK_TEMPLATE),
        ),
        patch(
            "app.services.execution_service.load_driver",
            new_callable=AsyncMock,
            return_value="/tmp/driver",
        ),
        patch(
            "app.services.execution_service.execute_driver_method",
            return_value=MOCK_SUCCESS_RESULT,
        ),
    ):
        create_resp = await admin_client.post(
            "/execute",
            json={
                "device_id": DEVICE_ID,
                "action": "status",
                "user_id": USER_ID,
            },
        )
    run_id = create_resp.json()["id"]

    resp = await admin_client.get(f"/runs/{run_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == run_id
    assert data["action"] == "status"
    assert data["status"] == "SUCCESS"


# --- Internal token validation ---


@pytest.mark.asyncio
async def test_device_check_requires_internal_token():
    """Device check without internal token override should fail."""
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/device-check",
            json={
                "device_id": DEVICE_ID,
                "user_id": USER_ID,
            },
        )
    app.dependency_overrides.clear()
    assert resp.status_code == 403
