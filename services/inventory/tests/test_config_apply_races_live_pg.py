"""Postgres-live proof of the device-configuration write races (issues #1095, #1088).

SQLite serializes every writer on one shared connection, so neither race below can
happen there. Both run as REAL concurrent asyncio tasks over SEPARATE sessions against
a real Postgres, through the production functions:

  - #1095, rule CFG-VER-5: two creates for one device both read the same maximum
    version number. The unique index ix_device_config_versions_device_version makes
    the second insert wait for the first commit and then fail with a unique violation;
    `_commit_new_version` classifies it (asyncpg's SQLSTATE 23505), rolls back,
    recomputes, and stores the next number. Both writes succeed with distinct numbers.
  - #1088, rule CFG-STATE-4: the cancel's compare-and-swap and the scheduler's claim
    (`fire_job`) race for one pending job, in both orders. Exactly one wins: a 204
    cancel means nothing reached execution; a claim that won means the cancel answered
    409 and the job fired.
  - #1834, rules CFG-SCHED-2 and CFG-STATE-8: a batch fired by `_fire_jobs` in which
    one job's claim fails with a statement error. PostgreSQL aborts that job's
    transaction (SQLite does not), so a batch on one session would fail every later
    claim; with a session per job the other jobs are claimed and fired, the job whose
    claim failed stays `pending`, never `failed`. A first job whose session still holds
    the listing's row locks when it fails (a failure that is not a statement error,
    so the transaction is open) does not leave the crash write or the next claim
    waiting on them.
  - #1945, rule CFG-VER-16: concurrent creates whose numbers collide each commit
    with exactly one `device.activity` outbox event; the rolled-back attempts leave
    none. The suite deletes its own device's events, which have no foreign key to go
    with the device.
  - #1834, rule CFG-STATE-7: the real stale sweep re-queues a job while its execute
    call is out. Left unclaimed, the execute's outcome is stored (job row, version
    run, device pointer) and a second fire of the job executes nothing; claimed again
    by another scheduler, nothing of the first outcome is stored. The claim is made
    with a claim time 400 seconds back and the sweep runs on the real clock, so on a
    shared database it re-queues only jobs already stale by its own rule.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED). Gate-ledger scoping (issue #819): the gate runs this against
its ALREADY-USED database, so every row this suite writes hangs off one device it
creates (template and device named with a random suffix), every job is scheduled an
hour ahead so the gate's live apply scheduler never finds it due (the test drives
`fire_job` directly), foreign config versions and foreign terminal jobs are
snapshotted before and after and must be unchanged, and the device and template are
deleted in a finally (versions and jobs cascade with the device).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.outbox import OutboxEvent
from app.models.template import DeviceTemplate
from app.routers import device_configs
from app.routers.apply_jobs import cancel_apply_job
from app.services import apply_scheduler
from app.services.apply_scheduler import fire_job
from fastapi import HTTPException
from herd_common.activity import ActivityKind, parse_activity_event
from herd_common.enums import TopologyType
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

# The unit-suite conftest sets DB_SCHEMA="", so the mapped tables carry no schema;
# the live database keeps them under "inventory". The server ends a session left idle
# inside a transaction for 30 seconds, so a test that fails while a session it lost
# track of holds row locks (the scheduler stall of #1834) fails instead of leaving
# its teardown waiting on those locks.
_CONNECT_ARGS = {
    "server_settings": {
        "search_path": "inventory",
        "idle_in_transaction_session_timeout": "30000",
    }
}

TERMINAL_JOB_STATUSES = ("success", "failed", "skipped", "cancelled")
# How long a blocked task is given to prove it is blocked.
BLOCK_SECONDS = 0.5
# How far ahead each job is scheduled, so the gate's live scheduler never claims it.
LEAD = timedelta(hours=1)
ADMIN = {"sub": "00000000-0000-0000-0000-00000000a001", "role": "admin", "username": "pg"}


def _make_engine():
    return create_async_engine(PG_DSN, connect_args=_CONNECT_ARGS)


pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def session_factory():
    engine = _make_engine()
    await assert_connected_schema(engine, "inventory")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _foreign_snapshot(session_factory, device_id: uuid.UUID) -> dict:
    async with session_factory() as s:
        versions = await s.execute(
            select(DeviceConfigVersion.id, DeviceConfigVersion.version_number).where(
                DeviceConfigVersion.device_id != device_id
            )
        )
        jobs = await s.execute(
            select(DeviceConfigApplyJob.id, DeviceConfigApplyJob.status).where(
                DeviceConfigApplyJob.device_id != device_id,
                DeviceConfigApplyJob.status.in_(TERMINAL_JOB_STATUSES),
            )
        )
        return {
            "versions": {r.id: r.version_number for r in versions},
            "jobs": {r.id: r.status for r in jobs},
        }


@pytest.fixture
async def device_id(session_factory):
    """One device of this test's own; foreign rows snapshotted; own rows deleted."""
    suffix = uuid.uuid4().hex[:10]
    template = DeviceTemplate(name=f"pg-live-cfg-{suffix}", sections=[])
    async with session_factory() as s:
        s.add(template)
        await s.flush()
        device = Device(
            name=f"pg-live-cfg-{suffix}",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            status=DeviceStatus.AVAILABLE,
            field_data={},
        )
        s.add(device)
        await s.commit()
    before = await _foreign_snapshot(session_factory, device.id)
    try:
        yield device.id
    finally:
        async with session_factory() as s:
            # The device's config versions stage activity events (issue #1945), which
            # have no foreign key to go with the device.
            await s.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.payload["device_id"].as_string() == str(device.id)
                )
            )
            await s.execute(delete(Device).where(Device.id == device.id))
            await s.execute(delete(DeviceTemplate).where(DeviceTemplate.id == template.id))
            await s.commit()
        assert await _foreign_snapshot(session_factory, device.id) == before


def _new_version(device_id: uuid.UUID, tag: int) -> DeviceConfigVersion:
    return DeviceConfigVersion(
        device_id=device_id,
        connection_type="Management",
        config={"tag": tag},
        created_by=uuid.uuid4(),
    )


async def test_concurrent_creates_get_distinct_numbers(session_factory, device_id):
    both_read = asyncio.Barrier(2)
    real_next = device_configs._next_version_number
    reads: list[int] = []

    async def next_after_both_read(db, dev):
        number = await real_next(db, dev)
        reads.append(number)
        if len(reads) <= 2:
            # Both writers hold the same max+1 before either inserts: the race.
            await both_read.wait()
        return number

    async def create(tag: int) -> DeviceConfigVersion:
        async with session_factory() as db:
            version = _new_version(device_id, tag)
            await device_configs._commit_new_version(db, device_id, version)
            return version

    with patch.object(device_configs, "_next_version_number", new=next_after_both_read):
        a, b = await asyncio.wait_for(asyncio.gather(create(1), create(2)), timeout=20)

    assert reads[:2] == [1, 1]
    assert sorted([a.version_number, b.version_number]) == [1, 2]
    async with session_factory() as s:
        rows = (
            await s.execute(
                select(DeviceConfigVersion.version_number, DeviceConfigVersion.config).where(
                    DeviceConfigVersion.device_id == device_id
                )
            )
        ).all()
    assert sorted(r.version_number for r in rows) == [1, 2]
    assert sorted(r.config["tag"] for r in rows) == [1, 2]


async def test_concurrent_creates_each_commit_with_exactly_one_activity_event(
    session_factory, device_id
):
    """Issue #1945, CFG-VER-16: four writers read the same max+1 at once, so all but
    one collide on the real unique index, roll back (their staged event with them),
    and retry. Each committed version has exactly one outbox event, at its
    `created_at`, and no event exists without a version. On PostgreSQL the staging's
    `pg_notify` statement autoflushes the session, so this also pins that a collision
    is raised at the commit, inside the retry, not at the staging. The `device_id`
    fixture deletes the events after."""
    writers = 4
    all_read = asyncio.Barrier(writers)
    real_next = device_configs._next_version_number
    reads: list[int] = []

    async def next_after_all_read(db, dev):
        number = await real_next(db, dev)
        reads.append(number)
        if len(reads) <= writers:
            await all_read.wait()
        return number

    async def create(tag: int) -> None:
        async with session_factory() as db:
            await device_configs._commit_new_version(db, device_id, _new_version(device_id, tag))

    with patch.object(device_configs, "_next_version_number", new=next_after_all_read):
        await asyncio.wait_for(asyncio.gather(*(create(tag) for tag in range(writers))), timeout=30)
    assert reads[:writers] == [1] * writers
    assert len(reads) > writers
    mine = OutboxEvent.payload["device_id"].as_string() == str(device_id)
    async with session_factory() as s:
        versions = (
            await s.execute(
                select(DeviceConfigVersion.version_number, DeviceConfigVersion.created_at).where(
                    DeviceConfigVersion.device_id == device_id
                )
            )
        ).all()
        events = (await s.execute(select(OutboxEvent).where(mine))).scalars().all()
    assert sorted(v.version_number for v in versions) == list(range(1, writers + 1))
    parsed = [parse_activity_event(e.payload) for e in events]
    assert {(p.kind, p.reservation_id, p.device_id) for p in parsed} == {
        (ActivityKind.CONFIG_VERSION, None, device_id)
    }
    assert sorted(p.occurred_at for p in parsed) == sorted(v.created_at for v in versions)
    assert {e.subject for e in events} == {"herd.inventory.activity"}


async def _pending_job(session_factory, device_id) -> uuid.UUID:
    async with session_factory() as s:
        version = _new_version(device_id, 0)
        version.version_number = 1
        s.add(version)
        await s.flush()
        job = DeviceConfigApplyJob(
            device_id=device_id,
            version_id=version.id,
            scheduled_for=datetime.now(timezone.utc) + LEAD,
            status="pending",
            created_by=uuid.UUID(ADMIN["sub"]),
        )
        s.add(job)
        await s.commit()
        return job.id


def _gate_first_commit(db, reached: asyncio.Event, release: asyncio.Event) -> None:
    """Hold this session's FIRST commit until `release`; later commits pass through.

    The write before that commit holds the row lock, so the other writer blocks on
    it for as long as the commit is held.
    """
    real_commit = db.commit
    state = {"held": False}

    async def gated():
        if not state["held"]:
            state["held"] = True
            reached.set()
            await release.wait()
        await real_commit()

    db.commit = gated


async def _status(session_factory, job_id) -> str:
    async with session_factory() as s:
        return (
            await s.execute(
                select(DeviceConfigApplyJob.status).where(DeviceConfigApplyJob.id == job_id)
            )
        ).scalar_one()


@pytest.fixture
def execute():
    post = AsyncMock(return_value=("success", None, None))
    with (
        patch("app.services.apply_scheduler._post_internal_execute", new=post),
        patch(
            "app.services.apply_scheduler._creator_still_authorized",
            new=AsyncMock(return_value=True),
        ),
    ):
        yield post


async def test_cancel_holds_the_row_first_claim_fires_nothing(session_factory, device_id, execute):
    job_id = await _pending_job(session_factory, device_id)
    reached, release = asyncio.Event(), asyncio.Event()

    async def cancel():
        async with session_factory() as db:
            _gate_first_commit(db, reached, release)
            await cancel_apply_job(job_id, payload=ADMIN, db=db)

    async def claim():
        async with session_factory() as db:
            job = await db.get(DeviceConfigApplyJob, job_id)
            assert job.status == "pending"
            await fire_job(db, job, client=None)

    cancel_task = asyncio.create_task(cancel())
    await asyncio.wait_for(reached.wait(), timeout=10)
    claim_task = asyncio.create_task(claim())
    await asyncio.sleep(BLOCK_SECONDS)
    assert not claim_task.done(), "the claim did not wait for the cancel's row lock"
    release.set()
    await asyncio.wait_for(asyncio.gather(cancel_task, claim_task), timeout=20)

    execute.assert_not_awaited()
    assert await _status(session_factory, job_id) == "cancelled"


async def test_claim_holds_the_row_first_cancel_answers_409(session_factory, device_id, execute):
    job_id = await _pending_job(session_factory, device_id)
    reached, release = asyncio.Event(), asyncio.Event()

    async def claim():
        async with session_factory() as db:
            job = await db.get(DeviceConfigApplyJob, job_id)
            _gate_first_commit(db, reached, release)
            await fire_job(db, job, client=None)

    async def cancel():
        async with session_factory() as db:
            await cancel_apply_job(job_id, payload=ADMIN, db=db)

    claim_task = asyncio.create_task(claim())
    await asyncio.wait_for(reached.wait(), timeout=10)
    cancel_task = asyncio.create_task(cancel())
    await asyncio.sleep(BLOCK_SECONDS)
    assert not cancel_task.done(), "the cancel did not wait for the claim's row lock"
    release.set()
    results = await asyncio.wait_for(
        asyncio.gather(claim_task, cancel_task, return_exceptions=True), timeout=20
    )

    assert results[0] is None
    refusal = results[1]
    assert isinstance(refusal, HTTPException)
    assert refusal.status_code == 409
    # The claim's fire_job carries on to its terminal write once released, so the
    # cancel's re-read sees running or already success; never a 204.
    assert refusal.detail in (
        "Job is 'running', not cancellable",
        "Job is 'success', not cancellable",
    )
    execute.assert_awaited_once()
    assert await _status(session_factory, job_id) == "success"


async def _pending_jobs(session_factory, device_id, count: int) -> list[uuid.UUID]:
    """`count` pending jobs on one version of the device, in creation order. Dry runs, so
    that none waits for its turn behind another of its device (CFG-SCHED-2): these tests
    are about the sessions and the locks of a batch."""
    async with session_factory() as s:
        version = _new_version(device_id, 0)
        version.version_number = 1
        s.add(version)
        await s.flush()
        jobs = [
            DeviceConfigApplyJob(
                device_id=device_id,
                version_id=version.id,
                scheduled_for=datetime.now(timezone.utc) + LEAD,
                status="pending",
                dry_run=True,
                created_by=uuid.UUID(ADMIN["sub"]),
            )
            for _ in range(count)
        ]
        s.add_all(jobs)
        await s.commit()
        return [job.id for job in jobs]


def _claim_fails_for(job_id: uuid.UUID, *, holding_locks_on: list[uuid.UUID] | None = None):
    """fire_job whose claim for `job_id` fails; every other job is fired for real.

    By default the claim fails with a statement error (division by zero, SQLSTATE
    22012), which aborts the session's transaction. With `holding_locks_on`, the
    session first locks those rows FOR UPDATE, as the listing does, and the claim
    then fails in Python, so the transaction stays open and keeps its locks (an
    aborted PostgreSQL transaction has already let go of its locks)."""
    real = apply_scheduler.fire_job

    async def fire(db, job, client, *, claimed_at):
        if job.id == job_id:
            if holding_locks_on:
                await db.execute(
                    select(DeviceConfigApplyJob.id)
                    .where(DeviceConfigApplyJob.id.in_(holding_locks_on))
                    .with_for_update()
                )
                raise RuntimeError("the claim failed")
            await db.execute(text("SELECT 1 / 0"))
        await real(db, job, client, claimed_at=claimed_at)

    return patch.object(apply_scheduler, "fire_job", fire)


async def test_a_claim_that_fails_mid_batch_leaves_the_other_jobs_fired(
    session_factory, device_id, execute
):
    first, broken, last = await _pending_jobs(session_factory, device_id, 3)

    with _claim_fails_for(broken):
        await asyncio.wait_for(
            apply_scheduler._fire_jobs(session_factory, [first, broken, last], client=None),
            timeout=20,
        )

    assert await _status(session_factory, first) == "success"
    assert await _status(session_factory, broken) == "pending"
    assert await _status(session_factory, last) == "success"
    assert execute.await_count == 2


async def test_a_first_claim_that_fails_holding_the_row_locks_stalls_nothing(
    session_factory, device_id, execute
):
    first, second = await _pending_jobs(session_factory, device_id, 2)

    with _claim_fails_for(first, holding_locks_on=[first, second]):
        # Bounded: a crash write or a claim waiting on the failed session's locks
        # would wait for as long as that session stayed open.
        await asyncio.wait_for(
            apply_scheduler._fire_jobs(session_factory, [first, second], client=None),
            timeout=20,
        )

    assert await _status(session_factory, first) == "pending"
    assert await _status(session_factory, second) == "success"
    execute.assert_awaited_once()


# A claim this old is past the stale threshold (CFG-STATE-5) by the real clock, so the
# real sweep re-queues it without a clock moved forward; a sweep run with a later
# "now" would also re-queue other suites' recently claimed jobs on a shared database.
STALE_CLAIM_AGE = timedelta(seconds=apply_scheduler.STALE_RUNNING_AFTER_SECONDS + 100)


async def _job_record(session_factory, job_id) -> tuple:
    async with session_factory() as s:
        job = await s.get(DeviceConfigApplyJob, job_id)
        version = await s.get(DeviceConfigVersion, job.version_id)
        device = await s.get(Device, job.device_id)
        return (
            job.status,
            job.claimed_at,
            job.fired_at,
            job.run_id,
            version.last_apply_run_id,
            device.current_config_version_id,
            version.id,
        )


def _execute_with_a_sweep(session_factory, job_id, run_id, *, then_reclaimed_at=None):
    """`_post_internal_execute` during whose call the stale sweep (another replica's
    tick, the real `_resweep_stale_running`) re-queues the job, and, with
    `then_reclaimed_at`, another scheduler claims it again; it answers success."""
    calls: list[uuid.UUID] = []

    async def execute(client, job, config):
        calls.append(job.id)
        if len(calls) == 1:
            async with session_factory() as other:
                await apply_scheduler._resweep_stale_running(other, datetime.now(timezone.utc))
            assert await _status(session_factory, job_id) == "pending"
            if then_reclaimed_at is not None:
                async with session_factory() as other:
                    await other.execute(
                        update(DeviceConfigApplyJob)
                        .where(
                            DeviceConfigApplyJob.id == job_id,
                            DeviceConfigApplyJob.status == "pending",
                        )
                        .values(status="running", claimed_at=then_reclaimed_at)
                    )
                    await other.commit()
        return "success", run_id, None

    return calls, execute


async def test_a_job_the_sweep_requeued_during_its_execute_stores_the_outcome_once(
    session_factory, device_id
):
    job_id = await _pending_job(session_factory, device_id)
    run_id = uuid.uuid4()
    calls, execute = _execute_with_a_sweep(session_factory, job_id, run_id)

    with (
        patch.object(apply_scheduler, "_post_internal_execute", new=execute),
        patch.object(
            apply_scheduler, "_creator_still_authorized", new=AsyncMock(return_value=True)
        ),
    ):
        async with session_factory() as db:
            job = await db.get(DeviceConfigApplyJob, job_id)
            claimed_at = datetime.now(timezone.utc) - STALE_CLAIM_AGE
            await asyncio.wait_for(fire_job(db, job, None, claimed_at=claimed_at), timeout=20)
        # The next tick, for this job: nothing is left to fire.
        await asyncio.wait_for(
            apply_scheduler._fire_jobs(session_factory, [job_id], client=None), timeout=20
        )

    status, _, fired_at, stored_run, version_run, pointer, version_id = await _job_record(
        session_factory, job_id
    )
    assert calls == [job_id]
    assert status == "success"
    assert fired_at is not None
    assert (stored_run, version_run, pointer) == (run_id, run_id, version_id)


async def test_a_job_reclaimed_during_its_execute_stores_nothing_of_the_first_outcome(
    session_factory, device_id
):
    job_id = await _pending_job(session_factory, device_id)
    theirs = datetime.now(timezone.utc).replace(microsecond=654321)
    calls, execute = _execute_with_a_sweep(
        session_factory, job_id, uuid.uuid4(), then_reclaimed_at=theirs
    )

    with (
        patch.object(apply_scheduler, "_post_internal_execute", new=execute),
        patch.object(
            apply_scheduler, "_creator_still_authorized", new=AsyncMock(return_value=True)
        ),
    ):
        async with session_factory() as db:
            job = await db.get(DeviceConfigApplyJob, job_id)
            claimed_at = (datetime.now(timezone.utc) - STALE_CLAIM_AGE).replace(microsecond=123456)
            await asyncio.wait_for(fire_job(db, job, None, claimed_at=claimed_at), timeout=20)

    assert calls == [job_id]
    status, claimed, fired_at, stored_run, version_run, pointer, _ = await _job_record(
        session_factory, job_id
    )
    assert (status, claimed, fired_at) == ("running", theirs, None)
    assert (stored_run, version_run, pointer) == (None, None, None)
