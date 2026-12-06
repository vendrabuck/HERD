"""Postgres-live proof that driver-produced text never fails a run or leaves it RUNNING
(issue #1764, CFG-EXEC-12 and CFG-EXEC-15).

The unit suite (`tests/test_driver_text_nul.py`) runs on SQLite, which stores a NUL
character like any other. Here `POST /execute` runs on PostgreSQL, with the real
sandbox and a real driver child that builds its own text:

- a NUL bound into `execution_command_log.command` is refused by PostgreSQL with
  SQLSTATE 22021, the refusal the replacement stands in front of;
- a dry run whose driver builds a NUL into its transcript ends SUCCESS with
  `driver_sandbox.NUL_MARKER` stored in each row, and a status call whose driver
  returns an error holding a NUL ends FAILED with the marker in `execution_runs.error`;
- a transcript row PostgreSQL refuses for another reason (a duration past `integer`)
  is taken back by `insert_command_log`'s savepoint alone: the run ends SUCCESS with
  the driver's output and no transcript row, never RUNNING.

Used ledger (docs/specs/TESTING.md): each test seeds a FOREIGN run with two transcript
rows under another random device, snapshots every `execution_runs` and
`execution_command_log` row it does not own before and after, asserts nothing changed,
and deletes its own and its seeded rows in a finally. Inventory, the template read,
the driver load, the published schema, and the driver metadata are stubs.

Env contract identical to the other execution live-pg suites:
    HERD_TEST_PG_DSN        SQLAlchemy asyncpg DSN of the database to use. Unset or
                            empty, the suite is skipped and connects to nothing; a
                            named database that does not answer skips it too.
    HERD_TEST_PG_REQUIRED   "1" (or any value not in ("", "0")) turns either skip
                            into an error at setup (herd_common.pg_live_suite).
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from app.database import get_db
from app.main import app
from app.models.execution_command import ExecutionCommand
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token, get_current_user_payload
from app.services import execution_service as ex_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema; the
# live database keeps them under "execution".
EXECUTION_SCHEMA = "execution"
ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
# Past PostgreSQL's `integer`, which `execution_command_log.duration_ms` is.
PAST_INTEGER = 2**31

DRIVER_BUILT_TEXT = f"""
from driver_transcript import record_command


class Driver:
    def __init__(self, context):
        self.dry_run = bool(context.get("dry_run", False))

    def configure(self, **kwargs):
        for line in kwargs.get("commands", []):
            record_command(line + chr(0) + "!", response="would apply" + chr(0),
                           exit_status="simulated")
        return {{"success": True, "simulated": self.dry_run}}

    def status(self):
        record_command("show" + chr(0), response=chr(0))
        return {{"success": False, "error": "device said" + chr(0) + "no"}}

    def backup(self):
        record_command("show running", response="ok", duration_ms={PAST_INTEGER})
        return {{"data": "ok"}}
"""

COMMANDS_SCHEMA = {
    "type": "object",
    "properties": {
        "commands": {"type": "array", "items": {"type": "string", "maxLength": 64}},
    },
    "additionalProperties": False,
}


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        PG_DSN, connect_args={"server_settings": {"search_path": EXECUTION_SCHEMA}}
    )
    await assert_connected_schema(engine, EXECUTION_SCHEMA)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class _Ledger:
    """This test's device, a seeded foreign run, and the snapshot of every row the
    test does not own."""

    def __init__(self, session_factory):
        self.session_factory = session_factory
        self.device = str(uuid.uuid4())
        self.foreign_device = uuid.uuid4()
        self.foreign_run = uuid.uuid4()

    async def seed(self) -> None:
        async with self.session_factory() as session:
            session.add(
                ExecutionRun(
                    id=self.foreign_run,
                    device_id=self.foreign_device,
                    driver_id=uuid.uuid4(),
                    driver_sha256="sha",
                    action="status",
                    status="SUCCESS",
                    user_id=uuid.uuid4(),
                    input_params={},
                    output='{"reachable": true}',
                    completed_at=datetime.now(timezone.utc),
                )
            )
            await session.flush()
            session.add_all(
                [
                    ExecutionCommand(run_id=self.foreign_run, seq=1, command="show", response="ok"),
                    ExecutionCommand(
                        run_id=self.foreign_run, seq=2, command="show version", response="v1"
                    ),
                ]
            )
            await session.commit()

    async def foreign_rows(self) -> tuple[list, list]:
        own = uuid.UUID(self.device)
        async with self.session_factory() as session:
            runs = (
                await session.execute(
                    select(ExecutionRun.id, ExecutionRun.status, ExecutionRun.error)
                    .where(ExecutionRun.device_id != own)
                    .order_by(ExecutionRun.id)
                )
            ).all()
            own_runs = select(ExecutionRun.id).where(ExecutionRun.device_id == own)
            commands = (
                await session.execute(
                    select(
                        ExecutionCommand.id,
                        ExecutionCommand.run_id,
                        ExecutionCommand.command,
                        ExecutionCommand.response,
                    )
                    .where(ExecutionCommand.run_id.not_in(own_runs))
                    .order_by(ExecutionCommand.id)
                )
            ).all()
        return runs, commands

    async def cleanup(self) -> None:
        async with self.session_factory() as session:
            runs = [self.foreign_run]
            runs += (
                (
                    await session.execute(
                        select(ExecutionRun.id).where(
                            ExecutionRun.device_id == uuid.UUID(self.device)
                        )
                    )
                )
                .scalars()
                .all()
            )
            await session.execute(delete(ExecutionCommand).where(ExecutionCommand.run_id.in_(runs)))
            await session.execute(delete(ExecutionRun).where(ExecutionRun.id.in_(runs)))
            await session.commit()


@pytest.fixture
async def ledger(session_factory):
    ledger = _Ledger(session_factory)
    await ledger.seed()
    before = await ledger.foreign_rows()
    assert any(row.id == ledger.foreign_run for row in before[0])
    try:
        yield ledger
        assert await ledger.foreign_rows() == before
    finally:
        await ledger.cleanup()


@pytest.fixture
async def client(session_factory, ledger, monkeypatch):
    device = {
        "id": ledger.device,
        "name": "edge-live",
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    driver_dir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(driver_dir, "driver.py"), "w") as f:
        f.write(DRIVER_BUILT_TEXT)
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value={"sections": []}))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value=driver_dir))
    monkeypatch.setattr(
        ex_service, "get_driver_config_schema", AsyncMock(return_value=COMMANDS_SCHEMA)
    )
    monkeypatch.setattr(
        ex_service, "get_driver_metadata", AsyncMock(return_value={"supports_dry_run": True})
    )

    async def _get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


async def _execute(client, ledger, action: str, **extra) -> dict:
    resp = await client.post(
        "/execute",
        json={
            "device_id": ledger.device,
            "user_id": ADMIN_PAYLOAD["sub"],
            "action": action,
            **extra,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _stored(ledger, run_id: str) -> tuple[ExecutionRun, list[tuple]]:
    async with ledger.session_factory() as session:
        run = await session.get(ExecutionRun, uuid.UUID(run_id))
        commands = (
            await session.execute(
                select(
                    ExecutionCommand.command,
                    ExecutionCommand.response,
                    ExecutionCommand.duration_ms,
                )
                .where(ExecutionCommand.run_id == uuid.UUID(run_id))
                .order_by(ExecutionCommand.seq)
            )
        ).all()
    return run, [tuple(row) for row in commands]


async def test_postgres_refuses_a_nul_in_a_transcript_command(ledger):
    async with ledger.session_factory() as session:
        session.add(ExecutionCommand(run_id=ledger.foreign_run, seq=99, command="hostname a\x00b"))
        with pytest.raises(DBAPIError) as exc:
            await session.flush()
        await session.rollback()
    assert exc.value.orig.sqlstate == "22021"


async def test_a_dry_run_whose_driver_builds_a_nul_ends_success_with_the_marker_stored(
    client, ledger
):
    answer = await _execute(
        client,
        ledger,
        "configure",
        method_kwargs={"commands": ["hostname edge-1", "interface eth1"]},
        dry_run=True,
    )
    assert answer["status"] == "SUCCESS"
    run, commands = await _stored(ledger, answer["id"])
    assert run.status == "SUCCESS"
    assert commands == [
        ("hostname edge-1\\u0000!", "would apply\\u0000", None),
        ("interface eth1\\u0000!", "would apply\\u0000", None),
    ]


async def test_a_driver_error_holding_a_nul_is_stored_with_the_marker(client, ledger):
    answer = await _execute(client, ledger, "status")
    run, commands = await _stored(ledger, answer["id"])
    assert (run.status, run.error) == ("FAILED", "device said\\u0000no")
    assert answer["error"] == "device said\\u0000no"
    assert commands == [("show\\u0000", "\\u0000", None)]


async def test_a_transcript_row_postgres_refuses_leaves_the_run_success_not_running(client, ledger):
    answer = await _execute(client, ledger, "backup")
    assert answer["status"] == "SUCCESS"
    run, commands = await _stored(ledger, answer["id"])
    assert run.status == "SUCCESS"
    assert json.loads(run.output) == {"data": "ok"}
    assert run.completed_at is not None
    assert commands == []
