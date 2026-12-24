"""Postgres-live proof that no pooled connection is held while a driver runs, and that a
connection lost during the call changes nothing (issue #2386, CFG-EXEC-24, CFG-EXEC-25).

SQLite has no connection a server can end, and its test pool never runs out. Here the
driver call is held in its worker thread while the test looks at the service's sessions
from outside: none is in a transaction, each is ended by the server, and the run is still
stored with the driver's own answer. The space: every way a run is started (an on-demand
action, real and dry; a recipe step; a wiring action with its ledger row), what another
writer did to the run meanwhile, a pool that does not test a connection before it hands it
out, a connection that goes silent instead of closing, and a pool of one with more slow
calls than connections.

The suite commits in a scratch schema of its own (issue #2245), which its connections
also carry as their application name, so it sees and ends no session but its own.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from unittest.mock import AsyncMock

import pytest
from app.database import Base
from app.models.execution_run import ExecutionRun, RunInitiator
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.services import driver_sandbox, nats_consumer
from app.services import execution_service as ex_service
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._port_clearance import cleared

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

DEVICE_ID, DRIVER_ID, USER_ID, RES_ID = (uuid.uuid4() for _ in range(4))
OUTPUT = {"success": True, "answer": "the device's own"}


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class _HeldDriver:
    """In place of the driver's child process, on the real worker thread: says it was
    entered, then waits for the test."""

    transcript = ()

    def __init__(self):
        self.entered = threading.Semaphore(0)
        self.go_on = threading.Event()

    def __call__(self, *args, **kwargs):
        self.entered.release()
        if not self.go_on.wait(60):
            raise RuntimeError("the test never let the driver go on")
        answer = {"success": True, "output": OUTPUT, "duration_ms": 7}
        return answer | {"transcript": list(self.transcript)}

    async def running(self, calls: int = 1) -> None:
        for _ in range(calls):
            assert await asyncio.to_thread(self.entered.acquire, timeout=20)


@pytest.fixture
def driver(monkeypatch):
    held = _HeldDriver()
    monkeypatch.setattr(ex_service, "execute_driver_method", held)
    monkeypatch.setattr(driver_sandbox, "execute_driver_method", held)
    monkeypatch.setattr(driver_sandbox, "prepare_driver_dependencies", lambda path: "not needed")
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(
        ex_service.upstream,
        "fetch_protected_ports",
        AsyncMock(return_value={str(DEVICE_ID): frozenset()}),
    )
    yield held
    held.go_on.set()


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "driver_call") as name:
        yield name


@pytest.fixture
async def make_engine(schema):
    """Engines on the scratch schema, each with the pool the test asks for."""
    made = []

    async def make(name=schema, dsn=PG_DSN, **pool):
        engine = create_async_engine(
            dsn,
            connect_args={
                "server_settings": {
                    "search_path": schema,
                    "lock_timeout": "10s",
                    "application_name": name,
                }
            },
            **pool,
        )
        made.append(engine)
        await assert_connected_schema(engine, schema)
        return engine

    yield make
    for engine in made:
        await engine.dispose()


class _Service:
    """The service's sessions, and a session that looks at them from outside its pool."""

    def __init__(self, engine, watcher, schema):
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.outside = async_sessionmaker(watcher, expire_on_commit=False)
        self._sessions = f"FROM pg_stat_activity WHERE application_name = '{schema}'"

    async def lose_every_connection(self) -> None:
        """No session of the service is in a transaction; then the server ends them all."""
        async with self.outside() as s:
            states = (await s.execute(text(f"SELECT state {self._sessions}"))).scalars().all()
            assert states and set(states) == {"idle"}
            await s.execute(text(f"SELECT pg_terminate_backend(pid) {self._sessions}"))
            async with asyncio.timeout(10):
                while await s.scalar(text(f"SELECT count(*) {self._sessions}")):
                    await s.rollback()

    async def runs(self) -> list[ExecutionRun]:
        async with self.outside() as s:
            return list((await s.execute(select(ExecutionRun))).scalars())


@pytest.fixture
async def service(make_engine, schema, request):
    engine = await make_engine(pool_pre_ping=getattr(request, "param", True))
    return _Service(engine, await make_engine(f"{schema}_outside"), schema)


async def _on_demand(db, action, **kwargs):
    device = {"id": str(DEVICE_ID), "driver_id": str(DRIVER_ID), "connection_type": "Management"}
    return await ex_service.run_driver_action(
        db, device, {"sections": []}, action, USER_ID, initiator=RunInitiator.USER, **kwargs
    )


async def _recipe_step(db):
    return await nats_consumer._run_recipe_step(
        db, DEVICE_ID, DRIVER_ID, "sha", "status", USER_ID, {}, RES_ID, "/tmp/driver", {}, set()
    )


async def _connect(db):
    ports = ("1", "2")
    clearance = cleared("connect_ports", DEVICE_ID, *ports)
    await nats_consumer._apply_one_port_action(
        db,
        "connect_ports",
        "/tmp/driver",
        {},
        set(),
        DEVICE_ID,
        DRIVER_ID,
        "sha",
        RES_ID,
        *ports,
        None,
        clearance=clearance,
    )


STARTS = {
    "login": lambda db: _on_demand(db, "login"),
    "status": lambda db: _on_demand(db, "status"),
    "connect_ports": lambda db: _on_demand(db, "connect_ports", port_a="1", port_b="2"),
    "configure": lambda db: _on_demand(db, "configure", method_kwargs={}),
    "configure_dry_run": lambda db: _on_demand(db, "configure", method_kwargs={}, dry_run=True),
    "recipe_step": _recipe_step,
    "wiring_connect": _connect,
}


@pytest.mark.parametrize("service", [True, False], ids=["pre_ping", "no_pre_ping"], indirect=True)
@pytest.mark.parametrize("start", STARTS)
async def test_a_connection_lost_during_the_call_changes_nothing(service, driver, start):
    """Without the pool's own test a dead connection is handed out, and the first write of
    the result fails on it: the second is made on another one."""
    async with service.sf() as db:
        call = asyncio.create_task(STARTS[start](db))
        await driver.running()
        await service.lose_every_connection()
        driver.go_on.set()
        answer = await call
    [run] = await service.runs()
    assert (run.status, json.loads(run.output), run.error) == ("SUCCESS", OUTPUT, None)
    if isinstance(answer, ExecutionRun):
        assert (answer.id, answer.status, answer.output) == (run.id, run.status, run.output)
        assert (answer.created_at, answer.completed_at) == (run.created_at, run.completed_at)
    if start == "wiring_connect":
        async with service.outside() as s:
            [row] = (await s.execute(select(L1ConnectionAssignment))).scalars()
        assert (row.status, row.last_error) == ("ACTIVE", None)


class _Line:
    """A TCP line to the database. Once `cut_at` is set, the first connection that sends
    it hears nothing more, though the database hears it: a line that went silent."""

    cut_at: bytes | None = None

    async def carry(self, reader, writer):
        url = make_url(PG_DSN)
        from_db, to_db = await asyncio.open_connection(url.host, url.port or 5432)
        silent = False

        async def there():
            nonlocal silent
            while data := await reader.read(65536):
                if self.cut_at and self.cut_at in data:
                    silent, self.cut_at = True, None
                to_db.write(data)
            to_db.close()

        async def back():
            while data := await from_db.read(65536):
                if not silent:
                    writer.write(data)
            writer.close()

        await asyncio.gather(there(), back(), return_exceptions=True)


@pytest.fixture
async def line():
    line = _Line()
    server = await asyncio.start_server(line.carry, "127.0.0.1", 0)
    line.port = server.sockets[0].getsockname()[1]
    yield line
    server.close()


@pytest.mark.parametrize(
    "cut_at, transcript",
    [
        (b"BEGIN", []),
        (b"UPDATE", []),
        (b"COMMIT", []),
        (b"BEGIN", [{"command": "show version"}]),
        (b"INSERT", [{"command": "show version"}]),
    ],
    ids=["pool_test", "write", "commit", "pool_test_of_the_transcript", "transcript"],
)
async def test_a_write_after_the_call_that_hangs_costs_the_result_nothing(
    make_engine, schema, driver, monkeypatch, line, cut_at, transcript
):
    """Silent at the pool's own test, at the write, or at its commit, which then landed: the
    try is cut, its connection dropped, and the next one is made on another. The transcript
    is written first, and is cut the same way."""
    driver.transcript = transcript
    monkeypatch.setattr(ex_service, "RESULT_WRITE_TRY_SECONDS", 1)
    through = make_url(PG_DSN).set(host="127.0.0.1", port=line.port)
    engine = await make_engine(dsn=through, pool_pre_ping=True)
    service = _Service(engine, await make_engine(f"{schema}_outside"), schema)
    async with service.sf() as db:
        call = asyncio.create_task(_on_demand(db, "status"))
        await driver.running()
        line.cut_at = cut_at
        driver.go_on.set()
        answer = await call
    assert line.cut_at is None
    [run] = await service.runs()
    assert (run.status, json.loads(run.output)) == ("SUCCESS", OUTPUT)
    assert (answer.status, answer.output) == (run.status, run.output)


async def test_a_run_another_writer_finished_during_the_call_keeps_its_outcome(service, driver):
    async with service.sf() as db:
        call = asyncio.create_task(_on_demand(db, "status"))
        await driver.running()
        async with service.outside() as s:
            await s.execute(update(ExecutionRun).values(status="FAILED", error="theirs"))
            await s.commit()
        driver.go_on.set()
        answer = await call
    [run] = await service.runs()
    assert (run.status, run.error, run.output) == ("FAILED", "theirs", None)
    assert (answer.status, answer.error, answer.output) == ("FAILED", "theirs", None)


async def test_a_run_removed_during_the_call_is_answered_with_what_the_driver_did(service, driver):
    async with service.sf() as db:
        call = asyncio.create_task(_on_demand(db, "status"))
        await driver.running()
        async with service.outside() as s:
            await s.execute(delete(ExecutionRun))
            await s.commit()
        driver.go_on.set()
        answer = await call
    assert await service.runs() == []
    assert (answer.status, json.loads(answer.output)) == ("SUCCESS", OUTPUT)


async def test_more_slow_calls_than_connections_leave_the_pool_free(make_engine, schema, driver):
    """Five calls share one connection: each gives it back before its driver starts, and a
    list request made while all five are out gets it."""
    engine = await make_engine(pool_size=1, max_overflow=0, pool_timeout=10)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def one():
        async with sessions() as db:
            return (await _on_demand(db, "status")).status

    calls = [asyncio.create_task(one()) for _ in range(5)]
    await driver.running(5)
    async with sessions() as db:
        runs, total = await ex_service.list_execution_runs(db)
        assert (total, {run.status for run in runs}) == (5, {"RUNNING"})
    driver.go_on.set()
    assert await asyncio.gather(*calls) == ["SUCCESS"] * 5
