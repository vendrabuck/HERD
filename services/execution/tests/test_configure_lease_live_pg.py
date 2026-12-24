"""Postgres-live proof that a device is held for one configure at a time (issue #2296,
CFG-EXEC-22).

SQLite has one writer, so no two contenders meet there. Here each contender is a request
through the real `run_driver_action` on a connection of its own, as two execution replicas
are. The space: contenders for a free device, for one whose lease has expired, and for one
whose holder is still running; a second contender that waits on the first's uncommitted
row; and a release that must not free a lease another run took over.

The suite commits in a scratch schema of its own (issue #2245), which its connections
also carry as their application name, so it sees and ends no session but its own. Another
device's lease and run are there before each test and are asserted unchanged after.

Env contract identical to the other live suites (HERD_TEST_PG_DSN, HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from app.database import Base
from app.models.configure_lease import ConfigureLease
from app.models.execution_run import ExecutionRun, RunInitiator
from app.services import configure_lease
from app.services import execution_service as ex_service
from fastapi import HTTPException
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

CONTENDERS = 8


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


class _Lab:
    def __init__(self, engine, schema):
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.sessions = f"FROM pg_stat_activity WHERE application_name = '{schema}'"
        self.device_id, self.foreign_id = uuid.uuid4(), uuid.uuid4()
        self.driving = self.most_at_once = 0
        self.entered, self.go_on = asyncio.Event(), asyncio.Event()

    async def drive(self, call, *args, **kwargs):
        """In place of the worker thread: counts the driver calls that overlap. Any other
        work given to a thread, such as a judgment of the configuration, is done here."""
        if "driver_path" not in kwargs:
            return call(*args, **kwargs)
        self.driving += 1
        self.most_at_once = max(self.most_at_once, self.driving)
        self.entered.set()
        await self.go_on.wait()
        self.driving -= 1
        return {"success": True, "output": None, "duration_ms": 1}

    async def configure(self) -> str:
        """One request, on its own connection: the run's status, or the refusal's reason."""
        device = {
            "id": str(self.device_id),
            "driver_id": str(uuid.uuid4()),
            "connection_type": "Management",
        }
        async with self.sf() as db:
            try:
                run = await ex_service.run_driver_action(
                    db,
                    device,
                    {"sections": []},
                    "configure",
                    uuid.uuid4(),
                    method_kwargs={},
                    initiator=RunInitiator.USER,
                )
            except HTTPException as exc:
                return exc.detail["error"]
        return run.status

    async def lease(self, device_id, **values) -> None:
        async with self.sf() as s:
            s.add(ConfigureLease(device_id=device_id, holder=uuid.uuid4(), **values))
            await s.commit()

    async def rows(self, device_id) -> tuple[list, list]:
        async with self.sf() as s:
            leases = await s.execute(
                select(ConfigureLease).where(ConfigureLease.device_id == device_id)
            )
            runs = await s.execute(
                select(ExecutionRun.id).where(ExecutionRun.device_id == device_id)
            )
            return (
                [(row.holder, row.held_until) for row in leases.scalars()],
                sorted(runs.scalars()),
            )


@pytest.fixture
async def schema():
    async with scratch_schema(PG_DSN, Base.metadata, "configure_lease") as name:
        yield name


@pytest.fixture
async def lab(monkeypatch, schema):
    engine = create_async_engine(
        PG_DSN,
        pool_size=CONTENDERS + 2,
        pool_pre_ping=True,  # as the service's own engine
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "10s",
                "application_name": schema,
            }
        },
    )
    await assert_connected_schema(engine, schema)
    lab = _Lab(engine, schema)
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "stage_run_activity", AsyncMock())
    monkeypatch.setattr(ex_service.asyncio, "to_thread", lab.drive)
    ours = lab.device_id
    lab.device_id = lab.foreign_id
    lab.go_on.set()
    assert await lab.configure() == "SUCCESS"
    await lab.lease(lab.foreign_id, held_until=datetime.now(timezone.utc) - timedelta(days=1))
    lab.device_id = ours
    lab.go_on.clear()
    lab.entered.clear()
    lab.most_at_once = 0
    before = await lab.rows(lab.foreign_id)
    assert [len(kind) for kind in before] == [1, 1]
    try:
        yield lab
        assert await lab.rows(lab.foreign_id) == before
    finally:
        await engine.dispose()


@pytest.mark.parametrize("found", ["free", "expired"])
async def test_of_many_contenders_exactly_one_configures_the_device(lab, found):
    """They all ask before the winner's driver call ends: the others are refused, write no
    run, and never overlap it. Afterwards the device is free for the next."""
    if found == "expired":
        await lab.lease(lab.device_id, held_until=datetime.now(timezone.utc) - timedelta(seconds=1))
    asked = [asyncio.create_task(lab.configure()) for _ in range(CONTENDERS)]
    await asyncio.wait_for(lab.entered.wait(), 20)
    while sum(task.done() for task in asked) < CONTENDERS - 1:
        await asyncio.wait([t for t in asked if not t.done()], return_when="FIRST_COMPLETED")
    lab.go_on.set()
    answers = Counter(await asyncio.gather(*asked))
    assert answers == {"SUCCESS": 1, "device_configure_in_progress": CONTENDERS - 1}
    assert lab.most_at_once == 1
    leases, runs = await lab.rows(lab.device_id)
    assert (leases, len(runs)) == ([], 1)
    assert await lab.configure() == "SUCCESS"


async def test_a_contender_that_meets_an_uncommitted_lease_waits_and_is_refused(lab):
    """Two statements at the same instant: the second waits on the first's row, then reads
    it as held. It neither takes the lease nor fails."""
    holder, late = uuid.uuid4(), uuid.uuid4()
    async with lab.sf() as first, lab.sf() as second, lab.sf() as watcher:
        real_commit = first.commit
        first.commit = AsyncMock()
        assert await configure_lease._take(first, lab.device_id, holder)
        contender = asyncio.create_task(configure_lease._take(second, lab.device_id, late))
        waiting = text(f"SELECT count(*) {lab.sessions} AND wait_event_type = 'Lock'")
        async with asyncio.timeout(10):
            while not await watcher.scalar(waiting):
                await watcher.rollback()
                assert not contender.done()
        await real_commit()
        assert await contender is False
    [(held_by, _)], _ = await lab.rows(lab.device_id)
    assert held_by == holder


async def test_a_release_frees_only_the_lease_of_its_own_run(lab):
    """A run that lost its device (its process slept past the bound) ends after another run
    took it: the other's lease stays."""
    lost, theirs = uuid.uuid4(), uuid.uuid4()
    async with lab.sf() as db:
        with pytest.raises(HTTPException):
            async with configure_lease.device_lease(db, lab.device_id, lost):
                async with lab.sf() as other:
                    lease = await other.get(ConfigureLease, lab.device_id)
                    lease.held_until = datetime.now(timezone.utc) - timedelta(seconds=1)
                    await other.commit()
                    assert await configure_lease._take(other, lab.device_id, theirs)
                with pytest.raises(configure_lease.ConfigureLeaseSpent):
                    await configure_lease.latest_start(db, lab.device_id, lost)
                raise HTTPException(status_code=422)
    [(held_by, _)], _ = await lab.rows(lab.device_id)
    assert held_by == theirs


async def test_no_connection_is_held_while_the_driver_call_runs(lab):
    """The pool is not spent on slow devices, and a connection the server ends meanwhile
    does not turn a configure that succeeded into a failed run."""
    async with lab.sf() as watcher:
        await watcher.execute(text("SELECT 1"))  # a connection of its own, before the run's
        run = asyncio.create_task(lab.configure())
        await asyncio.wait_for(lab.entered.wait(), 20)
        others = f"{lab.sessions} AND pid <> pg_backend_pid()"
        states = (await watcher.execute(text(f"SELECT state {others}"))).scalars().all()
        assert states and set(states) == {"idle"}
        await watcher.execute(text(f"SELECT pg_terminate_backend(pid) {others}"))
    lab.go_on.set()
    assert await run == "SUCCESS"
    assert (await lab.rows(lab.device_id))[0] == []
