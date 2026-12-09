"""Postgres-live proof that a driver-produced value never fails a run or leaves it
RUNNING, and that a value that still cannot be stored costs only itself (issues #1764
and #1804, CFG-EXEC-12 and CFG-EXEC-15).

The unit suites (`tests/test_driver_text_nul.py`, `tests/test_driver_values_storable.py`)
run on SQLite, which stores a NUL character and an integer past PostgreSQL's `integer`.
Here each column's real verdict is shown on PostgreSQL:

- every sink column (`tests/_driver_values.py`: a run's `error`, each wiring
  row's `last_error`, a dynamic instance's `error` and `instance_ref`, each transcript
  column) refuses the raw value of each class the conversion exists for (a NUL with
  SQLSTATE 22021, a lone surrogate, an object, a list, a number in a text column, text
  or a number past the range in an `integer` column, text past a `varchar` width with
  22001) and takes what `driver_sandbox.storable_driver_value` makes of every class,
  a NUL or a surrogate at a `varchar` width included, which fits only when it is
  escaped before the cut;
- through `POST /execute` with the real sandbox and a driver child that builds its own
  text: a dry run whose transcript holds a NUL ends SUCCESS with
  `driver_sandbox.NUL_MARKER` in each row; a driver error holding a NUL, a lone
  surrogate, an object, or a list ends FAILED with that error as text in
  `execution_runs.error`; a transcript of every value class (an object response, a
  lone surrogate, a float duration, a duration past `integer`, a byte that is not
  UTF-8) keeps every row; and a row PostgreSQL refuses anyway (a trigger stands in)
  is the only row lost, the run still ending SUCCESS;
- a run whose `input_params` the real `json` column stores 2000 levels deep, as a run
  stored before its arguments were masked can be, is answered by `GET /runs/{run_id}`
  and `GET /runs` without the keys that nest past the bound, `input_params_withheld`
  true and one warning per answer, beside a shallow run answered as stored, never a
  500, and neither stored value changes (CFG-RUN-9, issue #1861).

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
import logging
import os
import tempfile
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from app.database import get_db
from app.main import app
from app.models.dynamic_instance import DynamicInstance
from app.models.execution_command import ExecutionCommand
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import _require_internal_token, get_current_user_payload
from app.services import execution_service as ex_service
from app.services.driver_sandbox import storable_driver_value
from app.services.recipe_result import created_instance_ref
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Integer, delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_values import IDS, SINKS, VALUE_CLASSES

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
# The transcript command the test trigger refuses (one row the database refuses).
REFUSED_COMMAND = f"refuse-{uuid.uuid4().hex}"

DRIVER_BUILT_TEXT = f"""
import os

from driver_transcript import record_command

ERRORS = {{
    "error:dict": {{"code": 7, "detail": "port down" + chr(0)}},
    "error:list": ["a", chr(0xD800)],
    "error:surrogate": "device said " + chr(0xD800),
}}


class Driver:
    def __init__(self, context):
        self.dry_run = bool(context.get("dry_run", False))

    def configure(self, **kwargs):
        commands = kwargs.get("commands", [])
        if commands and commands[0] in ERRORS:
            record_command(commands[0], response="answer " + chr(0xDC80))
            return {{"success": False, "error": ERRORS[commands[0]]}}
        for line in commands:
            record_command(line + chr(0) + "!", response="would apply" + chr(0),
                           exit_status="simulated")
        if commands and commands[0] == REFUSED_COMMAND:
            record_command("show after")
        return {{"success": True, "simulated": self.dry_run}}

    def status(self):
        record_command("show" + chr(0), response=chr(0))
        return {{"success": False, "error": "device said" + chr(0) + "no"}}

    def backup(self):
        record_command("show running", response="ok", duration_ms={PAST_INTEGER})
        record_command("show object", response={{"lines": ["a", chr(0xD800)]}}, duration_ms=1.4)
        record_command("show number", response=7, duration_ms="12")
        with open(os.environ["HERD_TRANSCRIPT_PATH"], "ab") as f:
            f.write(b'{{"command": "raw \\xff byte", "exit_status": "' + b"s" * 40 + b'"}}\\n')
        record_command("show version", response="v1", duration_ms=5)
        return {{"data": "ok"}}


REFUSED_COMMAND = "{REFUSED_COMMAND}"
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
                    initiator="user",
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


async def test_a_transcript_of_every_value_class_keeps_every_row_on_postgres(client, ledger):
    """Before issue #1804 the first row (a duration past `integer`) was refused, and the
    savepoint took the whole transcript back with it."""
    answer = await _execute(client, ledger, "backup")
    assert answer["status"] == "SUCCESS"
    run, _ = await _stored(ledger, answer["id"])
    assert run.status == "SUCCESS"
    assert json.loads(run.output) == {"data": "ok"}
    assert run.completed_at is not None
    assert await _stored_rows(ledger, answer["id"]) == [
        (1, "show running", "ok", None, "ok"),
        (2, "show object", '{"lines": ["a", "\\ud800"]}', 1, "ok"),
        (3, "show number", "7", None, "ok"),
        (4, "raw \\udcff byte", None, None, "s" * 20),
        (5, "show version", "v1", 5, "ok"),
    ]


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("error:dict", '{"code": 7, "detail": "port down\\u0000"}'),
        ("error:list", '["a", "\\ud800"]'),
        ("error:surrogate", "device said \\ud800"),
    ],
)
async def test_a_driver_error_of_any_class_is_stored_as_text_on_postgres(
    client, ledger, kind, error
):
    """Before issue #1804 each reached `execution_runs.error` unconverted and the run
    ended `execution failed: DBAPIError` in place of the driver's words."""
    answer = await _execute(
        client, ledger, "configure", method_kwargs={"commands": [kind]}, dry_run=True
    )
    assert (answer["status"], answer["error"]) == ("FAILED", error)
    run, _ = await _stored(ledger, answer["id"])
    assert (run.status, run.error) == ("FAILED", error)
    assert await _stored_rows(ledger, answer["id"]) == [(1, kind, "answer \\udc80", None, "ok")]


_TRIGGER_NAME = f"refuse_{REFUSED_COMMAND.replace('-', '_')}"


async def test_a_row_postgres_refuses_costs_only_itself(client, ledger):
    """A trigger refuses the rows that start with this test's own marker, as PostgreSQL
    refuses a value its column cannot take: the other row of the transcript is stored,
    the refused row's seq is a gap, and the run ends SUCCESS, never RUNNING. The
    trigger matches no other row and is dropped in a finally."""
    async with ledger.session_factory() as session:
        await session.execute(
            text(
                f"CREATE FUNCTION {_TRIGGER_NAME}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN IF NEW.command LIKE '{REFUSED_COMMAND}%' THEN "
                "RAISE EXCEPTION 'refused by the test trigger' USING ERRCODE = '22023'; "
                "END IF; RETURN NEW; END $$"
            )
        )
        await session.execute(
            text(
                f"CREATE TRIGGER {_TRIGGER_NAME} BEFORE INSERT ON execution_command_log "
                f"FOR EACH ROW EXECUTE FUNCTION {_TRIGGER_NAME}()"
            )
        )
        await session.commit()
    try:
        answer = await _execute(
            client,
            ledger,
            "configure",
            method_kwargs={"commands": [REFUSED_COMMAND]},
            dry_run=True,
        )
    finally:
        async with ledger.session_factory() as session:
            await session.execute(
                text(f"DROP TRIGGER IF EXISTS {_TRIGGER_NAME} ON execution_command_log")
            )
            await session.execute(text(f"DROP FUNCTION IF EXISTS {_TRIGGER_NAME}()"))
            await session.commit()
    assert answer["status"] == "SUCCESS"
    run, _ = await _stored(ledger, answer["id"])
    assert run.status == "SUCCESS"
    assert await _stored_rows(ledger, answer["id"]) == [(2, "show after", None, None, "ok")]


async def _stored_rows(ledger, run_id: str) -> list[tuple]:
    async with ledger.session_factory() as session:
        rows = (
            await session.execute(
                select(
                    ExecutionCommand.seq,
                    ExecutionCommand.command,
                    ExecutionCommand.response,
                    ExecutionCommand.duration_ms,
                    ExecutionCommand.exit_status,
                )
                .where(ExecutionCommand.run_id == uuid.UUID(run_id))
                .order_by(ExecutionCommand.seq)
            )
        ).all()
    return [tuple(row) for row in rows]


# Each sink column's verdict: the raw value of each class, and the converted one ----------

# The SQLSTATE PostgreSQL (or asyncpg, before the statement is sent) gives the raw value
# of each class, by the column's kind; None when the column takes it as it is.
_TEXT_VERDICTS = {
    "str": None,
    "str-empty": None,
    "str-nul": "22021",
    "str-lone-surrogate": "22000",
    "str-surrogate-halves": "22000",
    "str-non-ascii": None,
    "dict": "22000",
    "list": "22000",
    "int": "22000",
    "int-min": "22000",
    "int-max": "22000",
    "int-past-range": "22000",
    "int-below-range": "22000",
    "float": "22000",
    "float-past-range": "22000",
    "float-nan": "22000",
    "float-inf": "22000",
    "bool": "22000",
    "none": None,
    "text-past-width": None,
    "str-nul-at-20": "22021",
    "str-surrogate-at-20": "22000",
    "str-nul-at-255": "22021",
    "str-surrogate-at-255": "22000",
    "str-escape-fills-20": "22021",
    "str-escape-one-past-20": "22021",
    "str-escape-fills-255": "22021",
    "str-escape-one-past-255": "22021",
    "list-escape-at-20": "22000",
    "dict-non-ascii": "22000",
}
_INTEGER_VERDICTS = {
    case: "22000"
    for case in _TEXT_VERDICTS
    if case not in ("int", "int-min", "int-max", "float", "bool", "none")
} | {"int": None, "int-min": None, "int-max": None, "float": None, "bool": None, "none": None}


def _raw_verdict(column, case: str) -> str | None:
    if type(column.type) is Integer:
        return _INTEGER_VERDICTS[case]
    if case == "text-past-width" and column.type.length is not None:
        return "22001"
    return _TEXT_VERDICTS[case]


async def _verdict(session_factory, column, value) -> str | None:
    """Bind `value` to `column` in an UPDATE that matches no row: the parameter is
    encoded and coerced to the column's type, a `varchar` width included, and nothing
    is written. The SQLSTATE of a refusal, or None."""
    table = column.class_.__tablename__
    async with session_factory() as session:
        try:
            await session.execute(
                text(f"UPDATE {table} SET {column.key} = :value WHERE false"), {"value": value}
            )
        except DBAPIError as exc:
            await session.rollback()
            return getattr(exc.orig, "sqlstate", None) or type(exc.orig).__name__
        await session.rollback()
    return None


@pytest.mark.parametrize("column", SINKS, ids=lambda c: f"{c.class_.__tablename__}.{c.key}")
@pytest.mark.parametrize(("case", "value"), [(c[0], c[1]) for c in VALUE_CLASSES], ids=IDS)
async def test_each_sink_refuses_the_raw_value_and_takes_the_converted_one(
    session_factory, ledger, column, case, value
):
    assert await _verdict(session_factory, column, value) == _raw_verdict(column, case)
    assert await _verdict(session_factory, column, storable_driver_value(value, column)) is None


async def test_a_256_character_instance_ref_is_refused_by_its_column_and_is_no_ref(
    session_factory, ledger
):
    """DYN-RESULT-2: the ref the issue named, at the column's real width."""
    column = DynamicInstance.instance_ref
    assert await _verdict(session_factory, column, "x" * 255) is None
    assert await _verdict(session_factory, column, "x" * 256) == "22001"
    result = {"success": True, "output": {"success": True, "instance_ref": "x" * 256}}
    assert created_instance_ref(result) is None


async def test_a_run_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one(
    client, ledger, caplog
):
    """CFG-RUN-9 on the real json column: both runs are this test's (its device), the
    deep one seeded in the database past the interpreter's recursion limit."""
    caplog.set_level(logging.INFO)
    marker = f"depth-{uuid.uuid4().hex}"
    deep: object = marker
    for level in range(1999, 0, -1):
        deep = {"k": deep} if level % 2 else [deep]
    stored = {"dry_run": False, "method_kwargs": deep}
    async with ledger.session_factory() as session:
        runs = [
            ExecutionRun(
                device_id=uuid.UUID(ledger.device),
                driver_id=uuid.uuid4(),
                driver_sha256="sha",
                action="configure",
                status="FAILED",
                user_id=uuid.uuid4(),
                input_params=params,
                initiator="user",
            )
            for params in (stored, {"dry_run": True})
        ]
        session.add_all(runs)
        await session.commit()
    deep_id, shallow_id = (str(run.id) for run in runs)

    detail = await client.get(f"/runs/{deep_id}")
    assert detail.status_code == 200, detail.text
    assert (detail.json()["input_params"], detail.json()["input_params_withheld"]) == (
        {"dry_run": False},
        True,
    )
    listed = await client.get("/runs", params={"device_id": ledger.device})
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 2
    answers = {
        item["id"]: (item["input_params"], item["input_params_withheld"])
        for item in listed.json()["items"]
    }
    assert answers == {deep_id: ({"dry_run": False}, True), shallow_id: ({"dry_run": True}, False)}
    assert marker not in detail.text + listed.text
    warnings = [
        (r.levelno, r.run_id)
        for r in caplog.records
        if getattr(r, "action", None) == "run_input_params_withheld"
    ]
    assert warnings == [(logging.WARNING, deep_id)] * 2
    for record in caplog.records:
        assert marker not in repr(vars(record))
    async with ledger.session_factory() as session:
        assert (await session.get(ExecutionRun, uuid.UUID(deep_id))).input_params == stored
