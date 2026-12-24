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

A second invariant (CFG-SCHED-2): for one device, configurations are sent to execution in
the order they were due (`scheduled_for`, then the job's id), whatever the checks answer. A
dry run sends none, so it has no turn. Its space:

  - the rule itself, for the listing and for the claim: every state of the other job,
    each of the two a dry run or not, due before, after, or at the same instant with a
    lower or a higher id, on the same device or on another;
  - two schedulers running the real loop side by side over three applies of one device:
    every pair of outcomes of the first two (answered at once or later, refused, never
    answered, failed, cancelled while it waits, its scheduler dead during the check) when
    all are due in one tick, and a part of the pairs a tick apart and at one instant;
  - a later apply that a second scheduler tries while the first still checks the earlier
    one, or while a claim the stale sweep took back is still out in its execute call, or
    after a claim that the database refused with a statement error;
  - the places of a tick: applies that cannot go yet take none from another device's job.

A third invariant (issue #2301, CFG-STATE-7): a claim that no longer holds its job at the
moment before the send sends nothing. A scheduler paused after its last check meets, when
it goes on, its job still held, swept and claimed by nobody, swept and cancelled, or swept
and sent by another scheduler.

Used ledger (issue #819 and docs/specs/TESTING.md): every test runs in a scratch schema of
its own, created and committed for the test and dropped after, whose tables are built from
the models and which already holds another device's jobs in every status, asserted
unchanged. The gate's own scheduler ticks over the inventory schema, so a due job seeded
there could be fired by it in the middle of a test; the suite writes nothing to that
schema (its only statements there are the scratch schemas' CREATE and DROP and the schema
check). The call to execution and the read of a run are patched, and so is the creator check,
except in the test of the account's state, which fakes the peers that check asks.

Env contract identical to the other inventory live-pg suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED, herd_common.pg_live_suite).
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from datetime import datetime, timedelta, timezone

import httpx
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


# The real check, before the `lab` fixture patches it.
CREATOR_CHECK = apply_scheduler._creator_still_authorized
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
                # Without them the planner may read the due jobs from the index on
                # (status, scheduled_for), and an ORDER BY that forgot `scheduled_for`
                # would still come out in its order.
                "enable_indexscan": "off",
                "enable_bitmapscan": "off",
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
        self.foreign_device_id: uuid.UUID

    async def add_device(self) -> None:
        """A new device, with one version, that the jobs added from here on belong to."""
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
                scheduled_for=values.pop("scheduled_for", datetime.now(timezone.utc) + due),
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
                select(DeviceConfigApplyJob).where(
                    DeviceConfigApplyJob.device_id == self.foreign_device_id
                )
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
        lab.foreign_device_id = lab.device_id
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

        async def no_such_run(client, run_id):
            # Every send here is answered, so a job still `running` is one whose scheduler
            # died before its send: execution never had its run (CFG-STATE-10).
            return None

        monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
        monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute)
        monkeypatch.setattr(apply_scheduler, "_read_run", no_such_run)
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


@pytest.mark.parametrize("active", [True, False], ids=["active", "not active"])
async def test_two_schedulers_keep_a_job_until_auth_says_whether_its_account_is_active(
    lab, monkeypatch, active
):
    """The real creator check, its peers faked at the HTTP transport, acl and reservations
    both saying yes throughout (CFG-AUTH-7). While auth does not answer, the job is put
    back; its answer then fires the job once, or ends it once with the reason of a no."""
    account = [httpx.ConnectError("down")]
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host != "auth":
            return httpx.Response(200, json={"allowed": True, "owns_active": True})
        if isinstance(account[0], Exception):
            raise account[0]
        return account[0]

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda: real_client(transport=httpx.MockTransport(answer))
    )
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    for peer in ("auth", "acl", "reservations"):
        monkeypatch.setattr(settings, f"{peer}_service_url", f"http://{peer}")
    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", CREATOR_CHECK)

    job_id = await lab.job()
    for _ in range(2):
        await _two_schedulers_at_once(lab, job_id)
        job = await lab.row(job_id)
        assert (job.status, job.claimed_at, job.fired_at, job.error) == ("pending",) + (None,) * 3
        assert job.check_unanswered_since is not None
    assert (set(asked), lab.executed) == ({"auth"}, [])

    account[0] = httpx.Response(200, json=[]) if active else httpx.Response(404, json={})
    await _two_schedulers_at_once(lab, job_id)
    job = await lab.row(job_id)
    if active:
        assert (job.status, job.error, lab.executed) == ("success", None, [job_id])
    else:
        assert (job.status, job.error) == ("skipped", apply_scheduler.CREATOR_UNAUTHORIZED_ERROR)
        assert (set(asked), lab.executed) == ({"auth"}, [])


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


@pytest.mark.parametrize("meanwhile", ["nothing", "swept", "cancelled", "sent by another"])
async def test_a_scheduler_that_paused_before_its_send_sends_only_under_its_claim(
    lab, monkeypatch, meanwhile
):
    """Scheduler 1 stops after its check of the earlier apply A, and goes on after what
    happened `meanwhile`. Sent again it would leave the device on A, or after a cancel that
    was answered 204."""
    first = await lab.job(due=timedelta(seconds=-50))
    second = await lab.job(due=timedelta(seconds=-40))
    paused, go_on = asyncio.Event(), asyncio.Event()

    async def creator_check(job):
        if not paused.is_set():
            paused.set()
            await go_on.wait()
        return True

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)

    async def scheduler_1():
        async with lab.sf() as db:
            job = await db.get(DeviceConfigApplyJob, first)
            await apply_scheduler.fire_job(db, job, client=None, claimed_at=long_ago)

    age = 0 if meanwhile == "nothing" else apply_scheduler.stale_running_after() + 1
    long_ago = datetime.now(timezone.utc) - timedelta(seconds=age)
    one = asyncio.create_task(scheduler_1())
    await asyncio.wait_for(paused.wait(), WAIT_SECONDS)
    async with lab.sf() as other:
        swept = await apply_scheduler._resweep_stale_running(other, datetime.now(timezone.utc))
        assert swept == (0 if meanwhile == "nothing" else 1)
        if meanwhile == "cancelled":
            await cancel_apply_job(first, ADMIN, other)
    if meanwhile == "sent by another":
        await apply_scheduler._fire_jobs(lab.sf, [first, second], client=None)
        assert lab.executed == [first, second]
    theirs = [(await lab.row(j)).run_id for j in (first, second)]
    go_on.set()
    await asyncio.wait_for(one, WAIT_SECONDS)

    statuses = [(await lab.row(j)).status for j in (first, second)]
    assert (statuses, lab.executed) == {
        "nothing": (["success", "pending"], [first]),
        "swept": (["pending", "pending"], []),
        "cancelled": (["cancelled", "pending"], []),
        "sent by another": (["success", "success"], [first, second]),
    }[meanwhile]
    if meanwhile == "sent by another":
        assert [(await lab.row(j)).run_id for j in (first, second)] == theirs
    due = await apply_scheduler._list_due_job_ids(lab.sf, datetime.now(timezone.utc))
    await apply_scheduler._fire_jobs(lab.sf, due, client=None)
    assert lab.executed == ([second] if meanwhile == "cancelled" else [first, second])


async def test_the_listing_takes_untried_jobs_first_then_the_longest_waiting(lab):
    now = datetime.now(timezone.utc)

    low, high = sorted([uuid.uuid4(), uuid.uuid4()])

    async def untried(due: int, job_id: uuid.UUID):
        await lab.add_device()  # a device each: the jobs of one device wait for each other
        return await lab.job(id=job_id, due=timedelta(seconds=due))

    async def waiting(seconds_ago: int, due: int):
        await lab.add_device()
        tried = now - timedelta(seconds=seconds_ago)
        return await lab.job(
            due=timedelta(seconds=due), check_unanswered_since=tried, check_unanswered_at=tried
        )

    recent = await waiting(10, due=-900)
    longest = await waiting(90, due=-300)
    untried_new = await untried(due=-5, job_id=low)
    untried_old = await untried(due=-50, job_id=high)
    order = [untried_old, untried_new, longest, recent]
    assert await apply_scheduler._list_due_job_ids(lab.sf, now) == order

    async with lab.sf() as db:
        assert [j.id for j in await apply_scheduler._due_jobs(db, now, limit=3)] == order[:3]
        # The three rows are locked by this session: a second listing passes over them.
        async with lab.sf() as other:
            assert [j.id for j in await apply_scheduler._due_jobs(other, now)] == [recent]


# The other job's status, and whether a check of it went unanswered.
OTHER_JOB = [
    ("pending", False),
    ("pending", True),
    ("running", False),
    ("running", True),
    ("success", True),
    ("failed", False),
    ("skipped", True),
    ("cancelled", True),
]
OTHER_IS_DUE = [
    "before",
    "at the same instant, lower id",
    "at the same instant, higher id",
    "after",
]


async def test_a_job_goes_unless_an_apply_of_its_device_due_earlier_is_not_finished(lab):
    """Every pair of jobs: what the listing and the claim make of the second one. The
    claim refuses it behind an apply that is not finished. The listing leaves it out behind
    one that runs or waits for an answer, and lists it after one not tried yet."""
    now = datetime.now(timezone.utc)
    at = now - timedelta(seconds=60)
    lab.answer = False  # a job that is claimed ends `skipped` and frees nothing else
    cases = list(
        itertools.product(
            OTHER_JOB, OTHER_IS_DUE, *[(False, True)] * 4
        )  # other a dry run, job a dry run, job tried before, one device
    )
    rows, pairs = [], []
    async with lab.sf() as s:
        template = DeviceTemplate(name=f"pairs-{uuid.uuid4().hex[:8]}", sections=[])
        s.add(template)
        await s.flush()

        async def device_with_version() -> dict:
            device_id, version_id = uuid.uuid4(), uuid.uuid4()
            s.add(
                Device(
                    id=device_id,
                    name=str(device_id),
                    template_id=template.id,
                    topology_type=TopologyType.PHYSICAL,
                    status=DeviceStatus.AVAILABLE,
                    field_data={},
                )
            )
            await s.flush()
            s.add(
                DeviceConfigVersion(
                    id=version_id,
                    device_id=device_id,
                    version_number=1,
                    connection_type="Management",
                    config={},
                    created_by=uuid.uuid4(),
                )
            )
            return {"device_id": device_id, "version_id": version_id}

        for (status, unanswered), due, other_dry, dry, tried, one_device in cases:
            low, high = sorted([uuid.uuid4(), uuid.uuid4()])
            # Due at different times, the ids say the opposite of the times.
            other_id, job_id = (
                (low, high) if due.endswith("lower id") or due == "after" else (high, low)
            )
            theirs = await device_with_version()
            mine = theirs if one_device else await device_with_version()
            seconds = {"before": -10, "after": 10}.get(due, 0)
            other = DeviceConfigApplyJob(
                id=other_id,
                scheduled_for=at + timedelta(seconds=seconds),
                status=status,
                claimed_at=now if status == "running" else None,
                check_unanswered_at=now if unanswered else None,
                dry_run=other_dry,
                created_by=uuid.uuid4(),
                **theirs,
            )
            job = DeviceConfigApplyJob(
                id=job_id,
                scheduled_for=at,
                status="pending",
                check_unanswered_at=now if tried else None,
                dry_run=dry,
                created_by=uuid.uuid4(),
                **mine,
            )
            rows += [job, other]  # stored in the wrong order, so only an ORDER BY helps
            goes_first = due == "before" or due.endswith("lower id")
            ahead = one_device and goes_first and not other_dry and not dry
            held = ahead and status in ("pending", "running")
            listed = not (held and (status == "running" or unanswered))
            pairs.append((other_id, job_id, held, listed))
        await s.flush()
        s.add_all(rows)
        await s.commit()
    assert len(pairs) == 512 and sum(held for _, _, held, _ in pairs) == 16

    async with lab.sf() as s:
        listing = [j.id for j in await apply_scheduler._due_jobs(s, now, limit=5000)]
    place = {job_id: n for n, job_id in enumerate(listing)}
    for case, (other_id, job_id, held, listed) in zip(cases, pairs, strict=True):
        assert (job_id in place) == listed, case
        if held and listed:
            assert place[other_id] < place[job_id], case

    for case, (_, job_id, held, _) in zip(cases, pairs, strict=True):
        async with lab.sf() as s:
            job = await s.get(DeviceConfigApplyJob, job_id)
            before = (job.claimed_at, job.check_unanswered_since, job.check_unanswered_at)
            await apply_scheduler.fire_job(s, job, client=None)
        job = await lab.row(job_id)
        if held:  # left as it was: it was not tried
            assert job.status == "pending", case
            after = (job.claimed_at, job.check_unanswered_since, job.check_unanswered_at)
            assert after == before, case
        else:
            assert (job.status, job.error) == (
                "skipped",
                apply_scheduler.CREATOR_UNAUTHORIZED_ERROR,
            ), case


TICK = timedelta(seconds=30)
# Per outcome of an apply: what its creator check answers, try after try (the last answer
# stands), and how the job ends. "dead" is a scheduler that stops in the middle of the
# check: the row stays `running` under a claim old enough for the stale sweep.
OUTCOMES = {
    "yes": ([True], "success"),
    "yes at the second try": ([None, True], "success"),
    "yes at the third try": ([None, None, True], "success"),
    "no": ([False], "skipped"),
    "no at the second try": ([None, False], "skipped"),
    "never answered": ([None], "skipped"),
    "yes, and execution fails": ([True], "failed"),
    "cancelled while it waits": ([None], "cancelled"),
    "its scheduler dies": (["dead", True], "success"),
}


class _TwoSchedulers:
    """Two real loops, each on connections of its own, on one fake clock that moves a tick
    on when both have finished theirs. Every reading of the clock is a little later than
    the last, so no two claims have the same time."""

    def __init__(self, lab: _Lab, monkeypatch):
        self.lab = lab
        self.start = self.now = datetime.now(timezone.utc)
        self.jobs: dict[uuid.UUID, str] = {}
        self.tries: dict[uuid.UUID, int] = {}
        self.real_sleep = asyncio.sleep
        monkeypatch.setattr(apply_scheduler, "_utc_now", self.clock)
        monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", self.creator_check)
        monkeypatch.setattr(apply_scheduler, "_post_internal_execute", self.execute)
        monkeypatch.setattr(settings, "apply_scheduler_interval_seconds", 30)
        monkeypatch.setattr(settings, "apply_job_check_retry_seconds", 60)
        self.monkeypatch = monkeypatch

    def clock(self) -> datetime:
        self.now += timedelta(microseconds=1)
        return self.now

    async def creator_check(self, job):
        answers, _ = OUTCOMES[self.jobs[job.id]]
        nth = self.tries[job.id] = self.tries.get(job.id, 0) + 1
        answer = answers[min(nth, len(answers)) - 1]
        await self.real_sleep(0.001)  # let the other scheduler in
        if answer == "dead":
            long_ago = self.now - timedelta(seconds=301)
            async with self.lab.sf() as s:
                await s.execute(
                    update(DeviceConfigApplyJob)
                    .where(DeviceConfigApplyJob.id == job.id)
                    .values(claimed_at=long_ago)
                )
                await s.commit()
            raise AuthorityNotKnown  # the put-back finds another claim time: no write
        if answer is None:
            raise AuthorityNotKnown
        return answer

    async def execute(self, client, job, config):
        self.lab.executed.append(job.id)
        await self.real_sleep(0.001)
        if self.jobs[job.id] == "yes, and execution fails":
            return "failed", None, "execution failed"
        return "success", uuid.uuid4(), None

    async def unfinished(self) -> list[DeviceConfigApplyJob]:
        async with self.lab.sf() as s:
            return list(
                await s.scalars(
                    select(DeviceConfigApplyJob).where(
                        DeviceConfigApplyJob.id.in_(self.jobs),
                        DeviceConfigApplyJob.status.in_(("pending", "running")),
                    )
                )
            )

    async def run(self, most_ticks: int) -> None:
        """Tick until every job is finished; fail after `most_ticks`."""
        both, ticks, left = asyncio.Barrier(2), 0, [1]

        async def sleep(seconds):
            nonlocal ticks, left
            assert seconds == TICK.total_seconds(), "a tick failed"
            if await both.wait() == 0:
                for job in await self.unfinished():
                    if self.jobs[job.id] == "cancelled while it waits" and job.status == "pending":
                        async with self.lab.sf() as s:
                            await cancel_apply_job(job.id, payload=ADMIN, db=s)
                left, ticks = await self.unfinished(), ticks + 1
                self.now = self.start + ticks * TICK
            await both.wait()
            if not left or ticks == most_ticks:
                raise asyncio.CancelledError

        async with _Writer(self.lab) as one, _Writer(self.lab) as two:
            with self.monkeypatch.context() as patched:
                patched.setattr(apply_scheduler.asyncio, "sleep", sleep)
                loops = [
                    asyncio.create_task(apply_scheduler.run_scheduler_loop(w.sf))
                    for w in (one, two)
                ]
                ended = await asyncio.wait_for(asyncio.gather(*loops, return_exceptions=True), 60)
        assert [type(e) for e in ended] == [asyncio.CancelledError] * 2, ended
        assert left == [], f"not finished after {ticks} ticks"


@pytest.mark.parametrize("apart", [5, 30, 0], ids=["one tick", "a tick apart", "one instant"])
async def test_two_schedulers_send_the_applies_of_a_device_in_the_order_they_were_due(
    lab, monkeypatch, apart
):
    """Three applies of one device; the third is a plain yes. Due in one tick: every pair of
    outcomes of the first two. Else: every outcome of the first before a second that is
    answered at once or never. Three devices at a time, so a tick's ten places hold every
    job."""
    schedulers = _TwoSchedulers(lab, monkeypatch)
    pairs = list(itertools.product(OUTCOMES, OUTCOMES if apart == 5 else ["yes", "never answered"]))
    for some in itertools.batched(pairs, 3):
        schedulers.jobs.clear()
        schedulers.now = schedulers.start = datetime.now(timezone.utc)
        lab.executed.clear()
        devices = []
        for first, second in some:
            await lab.add_device()
            # At one instant the ids are the order; else they are the opposite of it.
            ids = sorted((uuid.uuid4() for _ in range(3)), reverse=apart != 0)
            due = [schedulers.start + timedelta(seconds=apart * n - 10) for n in range(3)]
            # Stored last first, so neither the insert order nor `created_at` helps.
            for n, outcome in reversed(list(enumerate((first, second, "yes")))):
                schedulers.jobs[ids[n]] = outcome
                await lab.job(id=ids[n], scheduled_for=due[n])
            devices.append(ids)

        await schedulers.run(most_ticks=9)

        for ids in devices:
            outcomes = [schedulers.jobs[job_id] for job_id in ids]
            rows = [await lab.row(job_id) for job_id in ids]
            assert [r.status for r in rows] == [OUTCOMES[o][1] for o in outcomes], outcomes
            reached_execution = [
                job_id
                for job_id, r in zip(ids, rows, strict=True)
                if r.status in ("success", "failed")
            ]
            sent = [job_id for job_id in lab.executed if job_id in ids]
            assert sent == reached_execution, outcomes


async def test_a_later_apply_waits_while_another_scheduler_checks_the_earlier(lab, monkeypatch):
    """The earlier apply is at its first try, so nothing says yet that it will be put back.
    A second scheduler neither lists the later one nor claims it."""
    earlier = await lab.job(due=timedelta(seconds=-50))
    later = await lab.job(due=timedelta(seconds=-5))
    asked, answered = asyncio.Event(), asyncio.Event()

    async def creator_check(job):
        if job.id == earlier and not answered.is_set():
            asked.set()
            await answered.wait()
            raise AuthorityNotKnown
        return True

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
    async with _Writer(lab) as one, _Writer(lab) as two:
        first = asyncio.create_task(apply_scheduler._fire_jobs(one.sf, [earlier], client=None))
        await asyncio.wait_for(asked.wait(), timeout=10)
        assert await apply_scheduler._list_due_job_ids(two.sf, datetime.now(timezone.utc)) == []
        await apply_scheduler._fire_jobs(two.sf, [later], client=None)
        assert ((await lab.row(later)).status, lab.executed) == ("pending", [])
        answered.set()
        await asyncio.wait_for(first, timeout=10)
        assert (await lab.row(earlier)).check_unanswered_at is not None

        await apply_scheduler._fire_jobs(two.sf, [later], client=None)
        assert ((await lab.row(later)).status, lab.executed) == ("pending", [])
        await apply_scheduler._fire_jobs(two.sf, [earlier, later], client=None)
    assert lab.executed == [earlier, later]


@pytest.mark.parametrize("claimed_again", [False, True])
async def test_a_later_apply_waits_for_a_claim_the_sweep_took_back(lab, monkeypatch, claimed_again):
    """The earlier apply's execute call outlasts the stale sweep. The later one waits until
    the earlier has an outcome: from that call, or from the scheduler that claimed it since
    (which sends it once more, CFG-STATE-7)."""
    earlier = await lab.job(due=timedelta(seconds=-50))
    later = await lab.job(due=timedelta(seconds=-5))
    lab.answer = True

    async def execute(client, job, config):
        lab.executed.append(job.id)
        if lab.executed == [earlier]:
            async with lab.sf() as other:
                await apply_scheduler._resweep_stale_running(other, datetime.now(timezone.utc))
            assert (await lab.row(earlier)).status == "pending"
            await apply_scheduler._fire_jobs(lab.sf, [later], client=None)
            assert (await lab.row(later)).status == "pending"
            if claimed_again:
                await apply_scheduler._fire_jobs(lab.sf, [earlier, later], client=None)
        return "success", uuid.uuid4(), None

    monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute)
    async with lab.sf() as db:
        job = await db.get(DeviceConfigApplyJob, earlier)
        stale = datetime.now(timezone.utc) - timedelta(seconds=400)
        await apply_scheduler.fire_job(db, job, client=None, claimed_at=stale)
    await apply_scheduler._fire_jobs(lab.sf, [later], client=None)
    assert lab.executed == [earlier] * (2 if claimed_again else 1) + [later]


@pytest.mark.parametrize("raises", ["in its claim", "after its claim"])
async def test_a_later_apply_waits_for_one_whose_claim_raised_and_not_for_a_crash(
    lab, monkeypatch, raises
):
    """A job whose claim raised is still `pending` and goes first at the next tick; one
    that crashed after its claim is `failed`, and the later one goes on."""
    earlier = await lab.job(due=timedelta(seconds=-50))
    later = await lab.job(due=timedelta(seconds=-5))
    real, crashes = apply_scheduler.fire_job, [1]

    async def creator_check(job):
        if job.id == earlier and crashes:
            crashes.pop()
            raise RuntimeError("the check crashed")
        return True

    async def fire(db, job, client, *, claimed_at):
        if job.id == earlier and crashes and raises == "in its claim":
            crashes.pop()
            raise RuntimeError("the claim failed")
        await real(db, job, client, claimed_at=claimed_at)

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
    monkeypatch.setattr(apply_scheduler, "fire_job", fire)
    await apply_scheduler._fire_jobs(lab.sf, [earlier, later], client=None)
    if raises == "after its claim":
        assert ((await lab.row(earlier)).status, lab.executed) == ("failed", [later])
        return
    assert ((await lab.row(earlier)).status, lab.executed) == ("pending", [])
    due = await apply_scheduler._list_due_job_ids(lab.sf, datetime.now(timezone.utc))
    assert due == [earlier, later]
    await apply_scheduler._fire_jobs(lab.sf, due, client=None)
    assert lab.executed == [earlier, later]


async def _refuse_every_claim_of(lab: _Lab, job_id: uuid.UUID) -> None:
    """A trigger that makes the claim's own UPDATE of this job fail, and no other write."""
    async with lab.sf() as s:
        await s.execute(
            text(
                "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        await s.execute(
            text(
                "CREATE TRIGGER refuse BEFORE UPDATE ON device_config_apply_jobs "
                f"FOR EACH ROW WHEN (OLD.id = '{job_id}' AND NEW.status = 'running') "
                "EXECUTE FUNCTION refuse()"
            )
        )
        await s.commit()


async def test_a_later_apply_waits_for_one_whose_claim_the_database_refused(lab):
    """A trigger refuses the earlier apply's own claim UPDATE, which aborts that
    transaction. The crash write leaves the apply `pending`, so the later one is not sent
    before it, and another device's job of the same batch is."""
    earlier = await lab.job(due=timedelta(seconds=-50))
    later = await lab.job(due=timedelta(seconds=-40))
    await lab.add_device()
    other = await lab.job()
    lab.answer = True
    await _refuse_every_claim_of(lab, earlier)

    await apply_scheduler._fire_jobs(lab.sf, [earlier, later, other], client=None)
    waits = [await lab.row(job_id) for job_id in (earlier, later)]
    assert [(j.status, j.claimed_at, j.error) for j in waits] == [("pending", None, None)] * 2
    assert lab.executed == [other]

    async with lab.sf() as s:
        await s.execute(text("DROP TRIGGER refuse ON device_config_apply_jobs"))
        await s.commit()
    due = await apply_scheduler._list_due_job_ids(lab.sf, datetime.now(timezone.utc))
    await apply_scheduler._fire_jobs(lab.sf, due, client=None)
    assert lab.executed == [other, earlier, later]


@pytest.mark.parametrize("status", ["pending", "running"])
async def test_applies_that_wait_their_turn_take_no_place_in_a_tick(lab, status):
    """Twelve applies behind one that waits, or that a scheduler is firing, leave the ten
    places of a tick to other devices."""
    now = datetime.now(timezone.utc)
    ahead = await lab.job(
        due=timedelta(seconds=-90),
        status=status,
        claimed_at=now if status == "running" else None,
        check_unanswered_at=now if status == "pending" else None,
    )
    for n in range(12):
        await lab.job(due=timedelta(seconds=n - 60))
    await lab.add_device()
    other = await lab.job()
    expected = [other, ahead] if status == "pending" else [other]
    assert await apply_scheduler._list_due_job_ids(lab.sf, now) == expected


async def test_applies_behind_an_untried_one_are_listed_after_another_devices_job(lab, monkeypatch):
    """Ten untried applies of one device, the first of them not answered, and a job of
    another device due after them all. The nine behind the first could only be refused, so
    the other device's job has a place and is sent in the same tick."""
    queue = [await lab.job(due=timedelta(seconds=n - 60)) for n in range(10)]
    await lab.add_device()
    other = await lab.job()

    async def creator_check(job):
        if job.id == other:
            return True
        raise AuthorityNotKnown

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
    due = await apply_scheduler._list_due_job_ids(lab.sf, datetime.now(timezone.utc))
    assert due == [queue[0], other, *queue[1:9]]
    await apply_scheduler._fire_jobs(lab.sf, due, client=None)
    assert lab.executed == [other]
    assert [(await lab.row(job_id)).status for job_id in queue] == ["pending"] * 10


async def test_applies_behind_a_refused_claim_are_listed_after_a_waiting_job(lab):
    """The database refuses every claim of the first of ten applies of one device, so it
    stays untried and the nine behind it can never go. Another device's job, put back once,
    has a place in the next tick and is sent."""
    queue = [await lab.job(due=timedelta(seconds=n - 60)) for n in range(10)]
    await _refuse_every_claim_of(lab, queue[0])
    await lab.add_device()
    waiting = await lab.job()
    await apply_scheduler._fire_jobs(lab.sf, [waiting], client=None)
    assert (await lab.row(waiting)).check_unanswered_at is not None

    lab.answer = True
    due = await apply_scheduler._list_due_job_ids(lab.sf, datetime.now(timezone.utc))
    assert due == [queue[0], waiting, *queue[1:9]]
    await apply_scheduler._fire_jobs(lab.sf, due, client=None)
    assert lab.executed == [waiting]
    assert [(await lab.row(job_id)).status for job_id in queue] == ["pending"] * 10
