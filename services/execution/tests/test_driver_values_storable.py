"""Every driver-produced value bound for a database column is made storable by one
helper, whatever its type, and a value that still cannot be stored costs only itself
(issue #1804, CFG-EXEC-12, CFG-EXEC-15, DYN-RESULT-2).

`tests/_driver_values.py` holds the sink table (found by grep of the execution
service's `app/`) and the value classes; each test here enumerates them. SQLite (this
file) refuses an object or a lone surrogate the way asyncpg does but stores an integer
past PostgreSQL's `integer`; `test_driver_text_nul_live_pg.py` shows each column's real
verdict on PostgreSQL.
"""

import json
import logging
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
from app.services.driver_sandbox import (
    INTEGER_COLUMN_MAX,
    INTEGER_COLUMN_MIN,
    _read_transcript,
    driver_value_text,
    sendable_driver_value,
    storable_driver_value,
)
from app.services.execution_service import driver_result_failed, insert_command_log
from app.services.recipe_result import created_instance_ref
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, Integer, String, event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_values import IDS, NOT_SINKS, SINKS, VALUE_CLASSES, text_at_width

ADMIN_PAYLOAD = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
DEVICE_ID = str(uuid.uuid4())
DRIVER_ID = str(uuid.uuid4())

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def _width(column) -> int | None:
    return column.type.length if isinstance(column.type, String) else None


def _is_storable(column, value) -> bool:
    """What every database column of the sink's type takes: None, or an int in the
    `integer` range, or text that is UTF-8, holds no NUL, and fits the width."""
    if value is None:
        return True
    if type(column.type) is Integer:
        return type(value) is int and INTEGER_COLUMN_MIN <= value <= INTEGER_COLUMN_MAX
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    width = _width(column)
    return width is None or len(value) <= width


@pytest.mark.parametrize("column", SINKS, ids=lambda c: f"{c.class_.__tablename__}.{c.key}")
@pytest.mark.parametrize(("case", "value", "as_text", "as_integer"), VALUE_CLASSES, ids=IDS)
def test_every_sink_gets_a_storable_value_of_every_class(column, case, value, as_text, as_integer):
    stored = storable_driver_value(value, column)
    assert _is_storable(column, stored), (case, stored)
    if type(column.type) is Integer:
        assert stored == as_integer
    else:
        assert stored == text_at_width(case, as_text, _width(column))


def _column_name(column) -> str:
    return f"{column.table.name}.{column.name}"


def test_the_sinks_are_every_text_and_integer_column_a_driver_value_reaches():
    """Every text or integer column of the execution service's models is a sink or is
    in `NOT_SINKS` with a reason, never both, so a new column fails here until it is
    placed; and each sink's type is one the helper converts."""
    columns = {
        _column_name(column): column
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, (String, Integer))
    }
    sinks = {_column_name(column) for column in SINKS}
    problems = [
        f"{name}: add it to SINKS or to NOT_SINKS with its reason"
        for name in sorted(columns.keys() - sinks - NOT_SINKS.keys())
    ]
    problems += [f"{name}: both a sink and exempt" for name in sorted(sinks & NOT_SINKS.keys())]
    problems += [
        f"{name}: not a text or integer column of the models"
        for name in sorted((sinks | NOT_SINKS.keys()) - columns.keys())
    ]
    problems += [f"{name}: no reason" for name, reason in NOT_SINKS.items() if not reason.strip()]
    assert problems == []
    for column in SINKS:
        assert type(column.type) is Integer or isinstance(column.type, String), column
    with pytest.raises(TypeError, match="no driver value conversion for a DateTime column"):
        storable_driver_value("x", ExecutionRun.started_at)
    assert isinstance(ExecutionRun.started_at.type, DateTime)


@pytest.mark.parametrize(("case", "value", "as_text", "as_integer"), VALUE_CLASSES, ids=IDS)
def test_the_error_a_driver_returned_is_storable_text_of_every_class(
    case, value, as_text, as_integer
):
    """The run's `error` and a wiring row's `last_error` both take this text. A missing
    or falsy error is the fixed text."""
    result = {"success": True, "output": {"success": False, "error": value}, "duration_ms": 1}
    failed, error = driver_result_failed(result)
    assert failed is True
    expected = as_text if value else "driver reported failure"
    assert error == expected
    assert _is_storable(ExecutionRun.error, error)


@pytest.mark.parametrize("value", [None, "", 0, False, [], {}])
def test_a_falsy_driver_error_is_the_fixed_text(value):
    result = {"success": True, "output": {"success": False, "error": value}, "duration_ms": 1}
    assert driver_result_failed(result) == (True, "driver reported failure")


@pytest.mark.parametrize(
    ("ref", "accepted"),
    [
        ("vm-101", True),
        ("x" * 255, True),
        ("x" * 256, False),
        ("vm\x00101", False),
        ("vm-\ud800", False),
        ("caf" + chr(0xE9), True),
        ("   ", False),
        ("", False),
        (101, False),
        ({"id": 1}, False),
        (None, False),
    ],
    ids=[
        "plain",
        "at-width",
        "past-width",
        "nul",
        "lone-surrogate",
        "non-ascii",
        "blank",
        "empty",
        "int",
        "dict",
        "none",
    ],
)
def test_an_instance_ref_is_accepted_only_as_its_column_stores_it(ref, accepted):
    """A ref is an identity: one the column cannot store unchanged is no ref (a failed
    create), never a cut or escaped one (DYN-RESULT-2)."""
    result = {"success": True, "output": {"success": True, "instance_ref": ref}}
    assert created_instance_ref(result) == (ref if accepted else None)


def test_a_sendable_value_keeps_its_structure_at_any_depth():
    """`sendable_driver_value` escapes every string and key and keeps the rest, and it
    is iterative: a value nested far deeper than the recursion limit is walked whole
    (CFG-VAL-9)."""
    depth = 100_000
    value: object = {"k\x00": ["a\ud800", 7, None, 1.5, True]}
    for _ in range(depth):
        value = [{"n": value}]
    sent = sendable_driver_value(value)
    for _ in range(depth):
        assert isinstance(sent, list) and len(sent) == 1
        sent = sent[0]["n"]
    assert sent == {"k\\u0000": ["a\\ud800", 7, None, 1.5, True]}
    assert driver_value_text({"k": "\x00"}) == '{"k": "\\u0000"}'


# The transcript: read as parsed, every value made storable, a refused row costs itself --


def test_a_transcript_file_that_is_not_utf8_or_not_json_costs_only_its_own_lines(tmp_path, caplog):
    """A byte that is not UTF-8 is read as a surrogate (then escaped when stored); a line
    that is not one JSON document (bad JSON, an integer past the digit limit, nesting
    past the recursion limit) is skipped with its line number and the error's class,
    never its text. Before issue #1804 the first raised out of the sandbox and failed
    the run."""
    path = tmp_path / "tx.jsonl"
    deep = "[" * 100_000 + "]" * 100_000
    path.write_bytes(
        b'{"command": "show", "response": "ok"}\n'
        b'{"command": "bad \xff byte"}\n'
        b"not json secret-ish\n" + ("[" + "9" * 5000 + "]\n").encode() + deep.encode() + b"\n"
        b'{"command": "last"}\n'
    )
    rows = _read_transcript(str(path))
    assert rows == [
        {"command": "show", "response": "ok"},
        {"command": "bad \udcff byte"},
        {"command": "last"},
    ]
    assert storable_driver_value(rows[1]["command"], ExecutionCommand.command) == (
        "bad \\udcff byte"
    )
    skipped = [r.getMessage() for r in caplog.records if "transcript line" in r.getMessage()]
    assert skipped == [
        "Skipping transcript line 3 that is not JSON (JSONDecodeError)",
        "Skipping transcript line 4 that is not JSON (ValueError)",
        "Skipping transcript line 5 that is not JSON (RecursionError)",
    ]
    assert "secret-ish" not in caplog.text


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _run_row() -> uuid.UUID:
    async with TestSessionLocal() as session:
        run = ExecutionRun(
            device_id=uuid.UUID(DEVICE_ID),
            driver_id=uuid.UUID(DRIVER_ID),
            driver_sha256="sha",
            action="backup",
            status="RUNNING",
            user_id=uuid.uuid4(),
            input_params={},
            initiator="user",
        )
        session.add(run)
        await session.commit()
        return run.id


async def _stored_commands(run_id: uuid.UUID) -> list[tuple]:
    async with TestSessionLocal() as session:
        rows = (
            await session.execute(
                select(ExecutionCommand)
                .where(ExecutionCommand.run_id == run_id)
                .order_by(ExecutionCommand.seq)
            )
        ).scalars()
        return [(r.seq, r.command, r.response, r.duration_ms, r.exit_status) for r in rows]


async def test_insert_command_log_stores_a_row_of_every_value_class():
    run_id = await _run_row()
    rows = [
        {"command": f"cmd {case}", "response": value, "duration_ms": value, "exit_status": value}
        for case, value, _text, _integer in VALUE_CLASSES
    ]
    async with TestSessionLocal() as session:
        assert await insert_command_log(session, run_id, rows) == len(rows)
    stored = await _stored_commands(run_id)
    assert stored == [
        (
            seq,
            f"cmd {case}",
            as_text,
            as_integer,
            text_at_width(case, as_text, 20) if value else "ok",
        )
        for seq, (case, value, as_text, as_integer) in enumerate(VALUE_CLASSES, start=1)
    ]


async def test_a_row_with_no_command_or_that_is_not_an_object_is_skipped(caplog):
    run_id = await _run_row()
    rows = [["a", "list"], "text", {"response": "the answer"}, {"command": ""}, {"command": "ok"}]
    async with TestSessionLocal() as session:
        assert await insert_command_log(session, run_id, rows) == 1
    assert await _stored_commands(run_id) == [(1, "ok", None, None, "ok")]
    skipped = [
        r for r in caplog.records if r.getMessage() == "Skipping command-log row with no command"
    ]
    assert [r.row_type for r in skipped] == ["list", "str", "dict", "dict"]
    assert "the answer" not in caplog.text


_REFUSE_TRIGGER = """
CREATE TRIGGER refuse_marked_command BEFORE INSERT ON execution_command_log
WHEN NEW.command LIKE '%refuse me%'
BEGIN SELECT RAISE(ABORT, 'refused by the test trigger'); END
"""


async def test_a_row_the_database_refuses_costs_only_itself(caplog):
    """A trigger refuses one row, as a database refuses a value its column cannot take:
    the batch savepoint is rolled back, every other row is stored in a savepoint of its
    own, the refused row's seq is left as a gap, and the session still commits. An
    INFO line says the batch is retried row by row, and the warning names counts and
    the error's class, never a value."""
    caplog.set_level(logging.INFO, logger="app.services.execution_service")
    run_id = await _run_row()
    async with engine.begin() as conn:
        await conn.execute(text(_REFUSE_TRIGGER))
    rows = [
        {"command": "show one"},
        {"command": "refuse me", "response": "the secret-ish answer"},
        {"command": "show three", "duration_ms": 3},
    ]
    async with TestSessionLocal() as session:
        assert await insert_command_log(session, run_id, rows) == 2
        run = await session.get(ExecutionRun, run_id)
        run.status = "SUCCESS"
        await session.commit()
    assert await _stored_commands(run_id) == [
        (1, "show one", None, None, "ok"),
        (3, "show three", None, 3, "ok"),
    ]
    async with TestSessionLocal() as session:
        assert (await session.get(ExecutionRun, run_id)).status == "SUCCESS"
    [record] = [
        r
        for r in caplog.records
        if r.getMessage() == "Command-log rows the database refused were not stored"
    ]
    assert (record.row_count, record.refused_count) == (3, 1)
    assert record.error_classes == ["IntegrityError"]
    [retried] = [r for r in caplog.records if r.getMessage() == _RETRIED]
    assert (retried.levelname, retried.row_count, retried.error_class) == (
        "INFO",
        3,
        "IntegrityError",
    )
    assert "secret-ish" not in caplog.text
    assert "refuse me" not in caplog.text


_RETRIED = "Command-log batch the database refused is retried row by row"


class _BatchRefused(Exception):
    """What the database answers for the batch flush in the test below."""


async def test_a_refused_batch_whose_rows_all_store_logs_the_retry_and_no_refusal(caplog):
    """The batch flush is refused (a flush listener raises once, as a database can
    refuse a batch for a reason no single row carries) and every row then stores on
    its own: the retry is the INFO line alone, and no refusal is logged, since no row
    was refused."""
    caplog.set_level(logging.INFO, logger="app.services.execution_service")
    run_id = await _run_row()
    rows = [{"command": "show one"}, {"command": "show two", "response": "the answer"}]
    flushes = 0

    def _refuse_the_first_flush(session, flush_context, instances):
        nonlocal flushes
        flushes += 1
        if flushes == 1:
            raise _BatchRefused

    async with TestSessionLocal() as session:
        event.listen(session.sync_session, "before_flush", _refuse_the_first_flush)
        assert await insert_command_log(session, run_id, rows) == 2
    assert flushes == 3
    assert await _stored_commands(run_id) == [
        (1, "show one", None, None, "ok"),
        (2, "show two", "the answer", None, "ok"),
    ]
    [retried] = [r for r in caplog.records if r.getMessage() == _RETRIED]
    assert (retried.levelname, retried.row_count, retried.error_class) == (
        "INFO",
        2,
        "_BatchRefused",
    )
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "the answer" not in caplog.text


# Through POST /execute with the real sandbox and a driver child ----------------------

DRIVER = r"""
import os

from driver_transcript import record_command

ERRORS = {
    "dict": {"code": 7, "detail": "port down" + chr(0)},
    "list": ["a", chr(0xD800)],
    "surrogate": "device said " + chr(0xD800),
    "number": 7,
    "float": 1.5,
    "true": True,
}


class Driver:
    def __init__(self, context):
        self.dry_run = bool(context.get("dry_run", False))

    def configure(self, **kwargs):
        kind = kwargs.get("commands", [""])[0]
        record_command("configure " + kind, response=chr(0xDC80))
        return {"success": False, "error": ERRORS[kind]}

    def backup(self):
        record_command("show running", response={"lines": ["a", chr(0xD800)]}, duration_ms=1.4)
        record_command("show big", response=7, duration_ms=2**31)
        record_command("show text", response=True, duration_ms="12")
        with open(os.environ["HERD_TRANSCRIPT_PATH"], "ab") as f:
            f.write(b'{"command": "raw \xff byte", "exit_status": "' + b"s" * 40 + b'"}\n')
            f.write(b"[" * 100000 + b"]" * 100000 + b"\n")
        record_command("show version", response="v1", duration_ms=5)
        return {"data": "ok"}
"""

COMMANDS_SCHEMA = {
    "type": "object",
    "properties": {
        "commands": {"type": "array", "items": {"type": "string", "maxLength": 64}},
    },
    "additionalProperties": False,
}


@pytest.fixture
async def admin_client(monkeypatch):
    device = {
        "id": DEVICE_ID,
        "name": "edge-1",
        "driver_id": DRIVER_ID,
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(uuid.uuid4()),
    }
    driver_dir = tempfile.mkdtemp(prefix="herd_test_driver_")
    with open(os.path.join(driver_dir, "driver.py"), "w") as f:
        f.write(DRIVER)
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
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN_PAYLOAD
    app.dependency_overrides[_require_internal_token] = lambda: None
    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("dict", '{"code": 7, "detail": "port down\\u0000"}'),
        ("list", '["a", "\\ud800"]'),
        ("surrogate", "device said \\ud800"),
        ("number", "7"),
        ("float", "1.5"),
        ("true", "true"),
    ],
)
async def test_a_driver_error_of_any_class_fails_the_run_with_the_drivers_text(
    admin_client, kind, error
):
    """Before issue #1804 each of these reached `execution_runs.error` unconverted, the
    write failed, and the run ended `execution failed: <ClassName>`."""
    resp = await admin_client.post(
        "/execute",
        json={
            "device_id": DEVICE_ID,
            "user_id": ADMIN_PAYLOAD["sub"],
            "action": "configure",
            "method_kwargs": {"commands": [kind]},
            "dry_run": True,
        },
    )
    assert resp.status_code == 201, resp.text
    assert (resp.json()["status"], resp.json()["error"]) == ("FAILED", error)
    run_id = uuid.UUID(resp.json()["id"])
    async with TestSessionLocal() as session:
        run = await session.get(ExecutionRun, run_id)
    assert (run.status, run.error) == ("FAILED", error)
    assert await _stored_commands(run_id) == [(1, f"configure {kind}", "\\udc80", None, "ok")]


async def test_a_transcript_of_every_value_class_keeps_every_row_it_can(admin_client):
    resp = await admin_client.post(
        "/execute",
        json={"device_id": DEVICE_ID, "user_id": ADMIN_PAYLOAD["sub"], "action": "backup"},
    )
    assert resp.status_code == 201, resp.text
    run_id = uuid.UUID(resp.json()["id"])
    async with TestSessionLocal() as session:
        run = await session.get(ExecutionRun, run_id)
    assert run.status == "SUCCESS"
    assert json.loads(run.output) == {"data": "ok"}
    assert await _stored_commands(run_id) == [
        (1, "show running", '{"lines": ["a", "\\ud800"]}', 1, "ok"),
        (2, "show big", "7", None, "ok"),
        (3, "show text", "true", None, "ok"),
        (4, "raw \\udcff byte", None, None, "s" * 20),
        (5, "show version", "v1", 5, "ok"),
    ]
