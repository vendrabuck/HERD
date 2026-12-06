"""Driver-produced text never fails a run or leaves it RUNNING (issue #1764, CFG-EXEC-12
and CFG-EXEC-15).

A driver writes what it likes into its transcript (a command it builds, a device's own
answer) and into the error it returns. PostgreSQL refuses a NUL character in a text
value (SQLSTATE 22021), so each NUL in that text is replaced by
`driver_sandbox.NUL_MARKER` (`storable_driver_text`) before a column stores it: in
`_read_transcript` for transcript rows, and in `driver_result_failed` for the error a
run row and a wiring row store. A transcript row the database refuses anyway (here a
response that is not text) is flushed in a savepoint (`insert_command_log`), so the
run's own outcome is still recorded.

These tests run the real sandbox and a real driver through `POST /execute` on SQLite,
which stores a NUL, so they pin the replacement and the savepoint, not the database's
refusal; `test_driver_text_nul_live_pg.py` shows the refusal on PostgreSQL.
"""

import json
import os
import tempfile
import uuid
from unittest.mock import AsyncMock

import pytest
from app.database import Base, get_db
from app.main import app
from app.models.execution_command import ExecutionCommand
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token, get_current_user_payload
from app.services import execution_service as ex_service
from app.services.driver_sandbox import NUL_MARKER, _read_transcript, storable_driver_text
from app.services.execution_service import driver_result_failed
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
DEVICE_ID = str(uuid.uuid4())
TEMPLATE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def admin_client():
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


# The marker is the six characters of a NUL's JSON escape.
def test_the_marker_is_the_json_escape_of_a_nul():
    assert NUL_MARKER == "\\u0000"
    assert len(NUL_MARKER) == 6
    assert json.dumps("\x00") == f'"{NUL_MARKER}"'


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("\x00", "\\u0000"),
        ("a\x00b", "a\\u0000b"),
        ("\x00\x00", "\\u0000\\u0000"),
        ("tab\there\nline", "tab\there\nline"),
        ("", ""),
    ],
)
def test_driver_text_has_each_nul_replaced_and_nothing_else(text, stored):
    assert storable_driver_text(text) == stored


@pytest.mark.parametrize("value", [None, 0, 5, True, {"k": "\x00"}, ["\x00"]])
def test_a_value_that_is_not_text_is_left_as_it_is(value):
    assert storable_driver_text(value) == value


def test_a_transcript_row_is_read_with_each_nul_replaced(tmp_path):
    path = tmp_path / "tx.jsonl"
    rows = [
        {
            "command": "hostname a\x00b",
            "response": "ok\x00",
            "duration_ms": 3,
            "exit_status": "o\x00k",
        },
        {"command": "show", "response": None, "duration_ms": None, "exit_status": "ok"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert _read_transcript(str(path)) == [
        {
            "command": "hostname a\\u0000b",
            "response": "ok\\u0000",
            "duration_ms": 3,
            "exit_status": "o\\u0000k",
        },
        rows[1],
    ]


@pytest.mark.parametrize(
    ("output", "error"),
    [
        ({"success": False, "error": "device said\x00no"}, "device said\\u0000no"),
        ({"success": False, "error": "plain"}, "plain"),
        ({"success": False, "error": ""}, "driver reported failure"),
        ({"success": False}, "driver reported failure"),
    ],
)
def test_the_error_a_driver_returned_comes_back_with_each_nul_replaced(output, error):
    result = {"success": True, "output": output, "error": None, "duration_ms": 1}
    assert driver_result_failed(result) == (True, error)


# Through POST /execute with the real sandbox ------------------------------------------

# Builds a NUL into its own transcript and error: no request text holds one.
DRIVER_BUILT_NUL = """
from driver_transcript import record_command


class Driver:
    def __init__(self, context):
        self.dry_run = bool(context.get("dry_run", False))

    def configure(self, **kwargs):
        for line in kwargs.get("commands", []):
            record_command(
                line + chr(0) + "!",
                response="would apply" + chr(0),
                exit_status="simulated" if self.dry_run else "ok",
            )
        return {"success": True, "simulated": self.dry_run}

    def status(self):
        record_command("show" + chr(0), response=chr(0))
        return {"success": False, "error": "device said" + chr(0) + "no"}

    def backup(self):
        record_command("show running", response={"not": "text"})
        record_command("show version", response="v1")
        return {"data": "ok"}
"""

COMMANDS_SCHEMA = {
    "type": "object",
    "properties": {
        "commands": {"type": "array", "items": {"type": "string", "maxLength": 64}},
    },
    "additionalProperties": False,
}


def _driver_dir() -> str:
    path = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(path, "driver.py"), "w") as f:
        f.write(DRIVER_BUILT_NUL)
    return path


@pytest.fixture
def real_sandbox(monkeypatch):
    """Everything around the sandbox is a stub; the sandbox, the driver child, the
    transcript, and the database writes are real."""
    device = {
        "id": DEVICE_ID,
        "name": "edge-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": TEMPLATE_ID,
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        ex_router, "fetch_template", AsyncMock(return_value={"id": TEMPLATE_ID, "sections": []})
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=_driver_dir()))
    monkeypatch.setattr(
        ex_service, "get_driver_config_schema", AsyncMock(return_value=COMMANDS_SCHEMA)
    )
    monkeypatch.setattr(
        ex_service, "get_driver_metadata", AsyncMock(return_value={"supports_dry_run": True})
    )


async def _commands(run_id: str) -> list[tuple[str, str | None, str]]:
    async with TestSessionLocal() as session:
        rows = (
            await session.execute(
                select(ExecutionCommand)
                .where(ExecutionCommand.run_id == uuid.UUID(run_id))
                .order_by(ExecutionCommand.seq)
            )
        ).scalars()
        return [(row.command, row.response, row.exit_status) for row in rows]


async def _stored_run(run_id: str) -> ExecutionRun:
    async with TestSessionLocal() as session:
        return await session.get(ExecutionRun, uuid.UUID(run_id))


async def test_a_dry_run_whose_driver_builds_a_nul_ends_success_with_the_marker_stored(
    admin_client, real_sandbox
):
    resp = await admin_client.post(
        "/execute",
        json={
            "device_id": DEVICE_ID,
            "user_id": ADMIN_PAYLOAD["sub"],
            "action": "configure",
            "method_kwargs": {"commands": ["hostname edge-1", "interface eth1"]},
            "dry_run": True,
        },
    )
    assert resp.status_code == 201, resp.text
    run_id = resp.json()["id"]
    assert resp.json()["status"] == "SUCCESS"
    assert (await _stored_run(run_id)).status == "SUCCESS"
    assert await _commands(run_id) == [
        ("hostname edge-1\\u0000!", "would apply\\u0000", "simulated"),
        ("interface eth1\\u0000!", "would apply\\u0000", "simulated"),
    ]
    listed = await admin_client.get(f"/runs/{run_id}/commands")
    assert [row["command"] for row in listed.json()] == [
        "hostname edge-1\\u0000!",
        "interface eth1\\u0000!",
    ]


async def test_a_failure_whose_driver_error_holds_a_nul_ends_failed_with_the_marker(
    admin_client, real_sandbox
):
    resp = await admin_client.post(
        "/execute",
        json={"device_id": DEVICE_ID, "user_id": ADMIN_PAYLOAD["sub"], "action": "status"},
    )
    assert resp.status_code == 201, resp.text
    run = await _stored_run(resp.json()["id"])
    assert (run.status, run.error) == ("FAILED", "device said\\u0000no")
    assert resp.json()["error"] == "device said\\u0000no"
    assert await _commands(resp.json()["id"]) == [("show\\u0000", "\\u0000", "ok")]


async def test_a_transcript_the_database_refuses_leaves_the_run_its_own_outcome(
    admin_client, real_sandbox, caplog
):
    """A response that is not text is refused by the database driver at the flush
    (SQLite cannot bind a dict; PostgreSQL's driver refuses it too). The savepoint
    takes the transcript back alone: the run still ends SUCCESS with the driver's
    output, and the warning names the error's class only."""
    resp = await admin_client.post(
        "/execute",
        json={"device_id": DEVICE_ID, "user_id": ADMIN_PAYLOAD["sub"], "action": "backup"},
    )
    assert resp.status_code == 201, resp.text
    run = await _stored_run(resp.json()["id"])
    assert run.status == "SUCCESS"
    assert json.loads(run.output) == {"data": "ok"}
    assert run.completed_at is not None
    assert await _commands(resp.json()["id"]) == []
    [record] = [r for r in caplog.records if r.getMessage() == "Failed to persist command-log rows"]
    assert record.run_id == resp.json()["id"]
    assert record.row_count == 2
    assert record.error_class == "ProgrammingError"
    assert not hasattr(record, "error")
