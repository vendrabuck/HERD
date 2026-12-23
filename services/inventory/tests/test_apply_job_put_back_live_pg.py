"""Postgres-live proof that a due apply job put back because a check was not answered
(issue #2254) keeps the claim rules: CFG-STATE-2, CFG-STATE-4, CFG-STATE-5, CFG-STATE-7,
CFG-STATE-9, CFG-SCHED-2.

Invariant: however many schedulers, cancels, and sweeps meet a job that is claimed, put
back, and claimed again, its configuration is sent to execution at most once per yes, and
never after a cancel that took. SQLite serializes every writer on one connection, so no
two writers contend for a row there. Here each writer is a real asyncio task on its own
Postgres connection, and a writer that must wait on another's row lock is seen waiting in
`pg_stat_activity`, by the application name of its own engine, before the lock is let go:

  - two schedulers whose claims wait on one row lock: one of them puts the job back, or
    fires it, and the job is sent once when the answer is yes;
  - a cancel that read the job before its claim and writes while the put-back is not yet
    committed answers 409, and one that writes after it takes, and the job never fires;
  - a claim whose job the stale sweep re-queued and another scheduler claimed since puts
    nothing back;
  - the listing takes jobs never put back first (PostgreSQL sorts nulls last unless told
    otherwise, SQLite first), then the one tried longest ago, and rows another scheduler
    has locked are passed over.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models and which already holds another device's jobs in every status, asserted
unchanged. The gate's own scheduler ticks over the inventory schema, so a due job seeded
there could be fired by it in the middle of a test; the suite writes nothing to that
schema (its only statements there are the scratch schemas' CREATE and DROP and the schema
check). The creator check and the call to execution are patched.

Env contract identical to the other inventory live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.config import settings
from app.database import Base
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.template import DeviceTemplate
from app.routers.apply_jobs import cancel_apply_job
from app.services import apply_scheduler
from herd_common.acl import AuthorityNotKnown
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


INVENTORY_SCHEMA = "inventory"
WAIT_SECONDS = 5.0
STATUSES = ("pending", "running", "success", "failed", "skipped", "cancelled")
ADMIN = {"sub": "00000000-0000-0000-0000-00000000a001", "role": "admin", "username": "pg"}


def _engine(schema: str, application_name: str = "herd_put_back"):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": schema,
                "lock_timeout": "10s",
                "idle_in_transaction_session_timeout": "30000",
                "application_name": application_name,
            }
        },
    )


class _Lab:
    """A scratch schema with another device's jobs, and the two patched steps of a fire."""

    def __init__(self, schema_name: str, engine):
        self.schema_name = schema_name
        self.sf = async_sessionmaker(engine, expire_on_commit=False)
        self.answer: bool | None = None  # the creator check: yes, no, or not known
        self.executed: list[uuid.UUID] = []
        self.version_id: uuid.UUID
        self.device_id: uuid.UUID

    async def add_device(self) -> None:
        async with self.sf() as s:
            template = DeviceTemplate(name=f"put-back-{uuid.uuid4().hex[:8]}", sections=[])
            s.add(template)
            await s.flush()
            device = Device(
                name=template.name,
                template_id=template.id,
                topology_type=TopologyType.PHYSICAL,
                status=DeviceStatus.AVAILABLE,
                field_data={},
            )
            s.add(device)
            await s.flush()
            version = DeviceConfigVersion(
                device_id=device.id,
                version_number=1,
                connection_type="Management",
                config={},
                created_by=uuid.uuid4(),
            )
            s.add(version)
            await s.commit()
            self.device_id, self.version_id = device.id, version.id

    async def job(self, *, due: timedelta = timedelta(seconds=-5), **values) -> uuid.UUID:
        async with self.sf() as s:
            job = DeviceConfigApplyJob(
                device_id=self.device_id,
                version_id=self.version_id,
                scheduled_for=datetime.now(timezone.utc) + due,
                created_by=uuid.uuid4(),
                **values,
            )
            s.add(job)
            await s.commit()
            return job.id

    async def row(self, job_id) -> DeviceConfigApplyJob:
        async with self.sf() as s:
            return await s.get(DeviceConfigApplyJob, job_id)

    async def foreign(self) -> dict:
        async with self.sf() as s:
            found = await s.execute(
                select(DeviceConfigApplyJob).where(DeviceConfigApplyJob.device_id != self.device_id)
            )
            return {
                j.id: (j.status, j.claimed_at, j.fired_at, j.error, j.check_unanswered_at)
                for j in found.scalars()
            }


@pytest.fixture
async def lab(monkeypatch):
    name = f"put_back_{uuid.uuid4().hex[:12]}"
    inventory = _engine(INVENTORY_SCHEMA)
    await assert_connected_schema(inventory, INVENTORY_SCHEMA)
    async with inventory.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{name}"'))
    engine = _engine(name)
    try:
        await assert_connected_schema(engine, name)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        lab = _Lab(name, engine)
        await lab.add_device()
        for status in STATUSES:
            # None is due: the pending one lies ahead, the running one was just claimed.
            claimed = datetime.now(timezone.utc) if status == "running" else None
            await lab.job(due=timedelta(hours=1), status=status, claimed_at=claimed)
        await lab.add_device()
        before = await lab.foreign()
        assert len(before) == len(STATUSES)

        async def creator_check(job):
            if lab.answer is None:
                raise AuthorityNotKnown
            return lab.answer

        async def execute(client, job, config):
            lab.executed.append(job.id)
            return "success", uuid.uuid4(), None

        monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
        monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute)
        monkeypatch.setattr(settings, "apply_job_check_retry_seconds", 600)
        yield lab
        assert await lab.foreign() == before
    finally:
        await engine.dispose()
        async with inventory.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
        await inventory.dispose()


class _Writer:
    """A session factory on an engine of its own, so its lock wait has a name."""

    def __init__(self, lab: _Lab):
        self.name = f"herd_pb_{uuid.uuid4().hex[:12]}"
        self.engine = _engine(lab.schema_name, self.name)
        self.sf = async_sessionmaker(self.engine, expire_on_commit=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.engine.dispose()


async def _seen_waiting(lab: _Lab, writer: _Writer, task: asyncio.Task) -> None:
    """Return once `writer` waits on a lock; fail when it ends or never waits."""
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    async with lab.sf() as s:
        while asyncio.get_running_loop().time() < deadline:
            waiting = await s.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE application_name = :name AND wait_event_type = 'Lock'"
                ),
                {"name": writer.name},
            )
            if waiting:
                return
            assert not task.done(), "the writer ended without waiting on the row lock"
            await s.rollback()
            await asyncio.sleep(0.02)
    pytest.fail("the writer never waited on the row lock")


async def _two_schedulers_at_once(lab: _Lab, job_id) -> None:
    """Both schedulers listed the job; both claims are seen waiting on its row lock, held
    by a third connection, before it is let go."""
    async with _Writer(lab) as one, _Writer(lab) as two, lab.sf() as holder:
        await holder.execute(
            select(DeviceConfigApplyJob.id)
            .where(DeviceConfigApplyJob.id == job_id)
            .with_for_update()
        )
        tasks = [
            asyncio.create_task(apply_scheduler._fire_jobs(w.sf, [job_id], client=None))
            for w in (one, two)
        ]
        for writer, task in zip((one, two), tasks, strict=True):
            await _seen_waiting(lab, writer, task)
        await holder.rollback()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)


async def test_two_schedulers_put_a_job_back_and_then_fire_it_once(lab):
    job_id = await lab.job()
    await _two_schedulers_at_once(lab, job_id)
    job = await lab.row(job_id)
    assert (job.status, job.claimed_at, job.fired_at, job.error) == ("pending", None, None, None)
    first_try = job.check_unanswered_since
    assert first_try is not None and job.check_unanswered_at >= first_try
    assert lab.executed == []

    await _two_schedulers_at_once(lab, job_id)
    job = await lab.row(job_id)
    assert (job.status, job.check_unanswered_since) == ("pending", first_try)
    assert job.check_unanswered_at > first_try

    lab.answer = True
    await _two_schedulers_at_once(lab, job_id)
    assert (await lab.row(job_id)).status == "success"
    assert lab.executed == [job_id]


async def test_two_schedulers_end_a_job_kept_past_the_bound_once(lab):
    long_ago = datetime.now(timezone.utc) - timedelta(seconds=601)
    job_id = await lab.job(check_unanswered_since=long_ago, check_unanswered_at=long_ago)
    await _two_schedulers_at_once(lab, job_id)
    job = await lab.row(job_id)
    assert (job.status, job.error) == ("skipped", apply_scheduler.CREATOR_UNCHECKED_ERROR)
    assert job.fired_at is not None
    assert lab.executed == []


@pytest.mark.parametrize("cancel_writes", ["before the put-back commits", "after it"])
async def test_a_cancel_that_spans_a_claim_and_its_put_back_tells_the_truth(lab, cancel_writes):
    """The cancel read the job while it was pending; a scheduler then claimed it and is
    putting it back. A write that comes before the put-back commits sees the committed
    `running` and answers 409, and the job goes on; one that comes after takes, and the
    job never fires."""
    job_id = await lab.job()
    async with _Writer(lab) as canceller, canceller.sf() as db, lab.sf() as scheduler:
        read, write = asyncio.Event(), asyncio.Event()
        real_execute = db.execute

        async def execute_when_told(*args, **kwargs):
            read.set()  # the cancel has read the job; its next statement is the write
            await write.wait()
            return await real_execute(*args, **kwargs)

        db.execute = execute_when_told
        cancel = asyncio.create_task(cancel_apply_job(job_id, payload=ADMIN, db=db))
        await asyncio.wait_for(read.wait(), timeout=10)

        real_commit, commits = scheduler.commit, []

        async def commit():
            commits.append(1)
            if len(commits) == 2 and cancel_writes == "before the put-back commits":
                write.set()
                await asyncio.wait({cancel}, timeout=10)
                assert cancel.done(), "the cancel waited for the put-back"
            await real_commit()

        scheduler.commit = commit
        job = await scheduler.get(DeviceConfigApplyJob, job_id)
        await apply_scheduler.fire_job(scheduler, job, client=None)
        assert len(commits) == 2  # the claim, then the put-back
        write.set()
        [answer] = await asyncio.wait_for(asyncio.gather(cancel, return_exceptions=True), 20)

    lab.answer = True
    if cancel_writes == "after it":
        assert answer is None
        expected = ("cancelled", [])
    else:
        assert (answer.status_code, answer.detail) == (409, "Job is 'running', not cancellable")
        expected = ("success", [job_id])
    await apply_scheduler._fire_jobs(lab.sf, [job_id], client=None)
    assert ((await lab.row(job_id)).status, lab.executed) == expected


async def test_a_claim_another_scheduler_took_over_puts_nothing_back(lab, monkeypatch):
    """The checks of the first claim outlast the stale sweep, and another scheduler claims
    the job: its claim stands, with its own time, and nothing is marked unanswered."""
    job_id = await lab.job()
    theirs = datetime.now(timezone.utc)

    async def check_outlasting_the_sweep(job):
        async with lab.sf() as other:
            await apply_scheduler._resweep_stale_running(
                other, datetime.now(timezone.utc) + timedelta(seconds=100)
            )
            assert (await lab.row(job_id)).status == "pending"
            await other.execute(
                update(DeviceConfigApplyJob)
                .where(DeviceConfigApplyJob.id == job_id)
                .values(status="running", claimed_at=theirs)
            )
            await other.commit()
        raise AuthorityNotKnown

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", check_outlasting_the_sweep)
    async with lab.sf() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        stale = datetime.now(timezone.utc) - timedelta(seconds=300)
        await apply_scheduler.fire_job(db, job, client=None, claimed_at=stale)

    job = await lab.row(job_id)
    assert (job.status, job.claimed_at) == ("running", theirs)
    assert (job.check_unanswered_since, job.check_unanswered_at) == (None, None)


async def test_the_listing_takes_untried_jobs_first_then_the_longest_waiting(lab):
    now = datetime.now(timezone.utc)

    async def waiting(seconds_ago: int, due: int):
        tried = now - timedelta(seconds=seconds_ago)
        return await lab.job(
            due=timedelta(seconds=due), check_unanswered_since=tried, check_unanswered_at=tried
        )

    recent = await waiting(10, due=-900)
    longest = await waiting(90, due=-300)
    untried_new = await lab.job(due=timedelta(seconds=-5))
    untried_old = await lab.job(due=timedelta(seconds=-50))
    order = [untried_old, untried_new, longest, recent]
    assert await apply_scheduler._list_due_job_ids(lab.sf, now) == order

    async with lab.sf() as db:
        assert [j.id for j in await apply_scheduler._due_jobs(db, now, limit=3)] == order[:3]
        # The three rows are locked by this session: a second listing passes over them.
        async with lab.sf() as other:
            assert [j.id for j in await apply_scheduler._due_jobs(other, now)] == [recent]
