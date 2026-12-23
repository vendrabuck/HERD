"""Postgres-live proof that a burst of booking writers never waits on the pool for a
second connection (issue #2013, RES-CONFLICT-10).

Each writer commits, refreshes the row it answers with (which opens a transaction and
takes a pooled connection again), and then takes steps that open a session of their
own on the same pool: the fork create or the fork prune storing its outcome, and the
overlap report's ledger lookup. While the first connection stays idle in a
transaction, N writers on a pool of N each hold one and wait for another, nobody can
go on, and after `pool_timeout` every one of those steps fails: the report logs
`reservation_exclusive_recheck_failed` and the warning it exists for is lost.

Here the real service functions run on an engine with N connections and no overflow,
one row and one device per writer. The writers MEET at each such step: a barrier just
before it holds them until all N have come, then one of them counts, from an engine of
its own, the suite's connections that `pg_stat_activity` shows idle in a transaction,
and a second barrier lets them all go on together. The count must be 0, every writer
must log its overlap, and no step may fail. N = 1 on a pool of one connection is the
same rule with no concurrency: a writer that needed a second one could never finish.
The other case ends the writer's connection on the server just before the writer gives
it back: the answer, the later steps, and the report all stand.

The outcome is decided by those records, never by a clock. One bound on time is
asserted as well, half of the engine's `pool_timeout`, from the last meeting to the
last answer: a run that waited out the timeout is over it, and the lookups alone take
milliseconds. No sleep.

Gate-ledger scoping follows test_reservation_booking_race_live_pg.py (issue #819):
random owners and devices, a bystander's rows seeded first and compared whole, every
other reservation's hold snapshotted, own rows deleted in a finally. Two cases must write
rows that are ACTIVE now, so their outbox events are written already published: a
running relay never sends one for a device that does not exist.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import reservation_service as svc
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
H = timedelta(hours=1)
POOL_TIMEOUT_SECONDS = 6.0
BURST_BOUND_SECONDS = POOL_TIMEOUT_SECONDS / 2
# How long a writer waits for the others at a meeting: only a defect reaches it.
MEET_SECONDS = 60.0
OVERLAP = "reservation_exclusive_hold_overlap"
ENDED_LATE = "read_transaction_end_failed"


def _make_engine(application_name: str, **pool):
    return create_async_engine(
        PG_DSN,
        connect_args={
            "server_settings": {
                "search_path": "reservations",
                "application_name": application_name,
            }
        },
        **pool,
    )


@pytest.fixture
async def admin():
    """The test's own sessions: seeding, observing, and cleaning up, never a writer's."""
    engine = _make_engine("one-connection-admin")
    await assert_connected_schema(engine, "reservations")
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# A running sweep may stamp a stranger's row while this suite runs, so a stranger's
# rows are compared by what a booking writer could change, the bystander's whole.
WHOLE = "r::text"
HOLD = "r.user_id, r.status::text, r.start_time, r.end_time, r.purpose"


async def _snapshot(admin, columns, where, params):
    async with admin() as s:
        rows = await s.execute(
            text(f"SELECT r.id, {columns} FROM reservations r WHERE {where} ORDER BY r.id"), params
        )
        members = await s.execute(
            text(
                "SELECT d.reservation_id, d.device_id FROM reservation_devices d "
                f"JOIN reservations r ON r.id = d.reservation_id WHERE {where} ORDER BY 1, 2"
            ),
            params,
        )
        return [tuple(r) for r in rows], [tuple(m) for m in members]


class Burst:
    """N writers, each with its own owner and device, and what the test observed."""

    def __init__(self, admin, n):
        self.admin = admin
        self.n = n
        self.name = f"one-connection-{uuid.uuid4().hex[:12]}"
        self.owners = [uuid.uuid4() for _ in range(n)]
        self.bystander = uuid.uuid4()
        # Per writer: the device its report is about, one it holds exclusively.
        self.flips = [uuid.uuid4() for _ in range(n)]
        self.held = [uuid.uuid4() for _ in range(n)]
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.read_once: set[uuid.UUID] = set()
        self.others: dict[uuid.UUID, uuid.UUID] = {}
        self.arrive = asyncio.Barrier(n)
        self.leave = asyncio.Barrier(n)
        self.idle_in_transaction: list[tuple[str, int]] = []
        self.last_meeting = 0.0
        self.before: tuple = ()

    @property
    def everyone(self):
        return [*self.owners, self.bystander]

    async def insert(self, owner, devices, start, end, *, status=ReservationStatus.PENDING, **kw):
        rid = uuid.uuid4()
        dynamic = kw.pop("dynamic", False)
        async with self.admin() as s:
            row = Reservation(
                id=rid,
                user_id=owner,
                device_ids=[str(d) for d in devices],
                topology_type=TopologyType.PHYSICAL,
                purpose="live one connection",
                start_time=start,
                end_time=end,
                status=status,
                **kw,
            )
            if dynamic:
                row.dynamic_requests = [ReservationDynamicRequest(template_id=uuid.uuid4())]
            s.add(row)
            await s.commit()
        return rid

    async def seed(self):
        """The bystander's rows: for each writer the hold its report must name, over
        [+30h, +50h), and a CANCELLED row over the same span, which holds nothing."""
        for device in self.flips:
            self.others[device] = await self.insert(
                self.bystander, [device], self.now + 30 * H, self.now + 50 * H
            )
            await self.insert(
                self.bystander,
                [device],
                self.now + 30 * H,
                self.now + 50 * H,
                status=ReservationStatus.CANCELLED,
            )

    async def meet(self, step):
        """Hold the writers here until all have come, count the suite's connections
        idle in a transaction once, and let all go on together."""
        async with asyncio.timeout(MEET_SECONDS):
            if await self.arrive.wait() == 0:
                async with self.admin() as s:
                    idle = await s.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a "
                            "AND state LIKE 'idle in transaction%'"
                        ),
                        {"a": self.name},
                    )
                self.idle_in_transaction.append((step, idle))
            await self.leave.wait()
        self.last_meeting = time.monotonic()

    async def fetch_devices(self, ids, token=None):
        """Each writer's flip device shared on its first read and exclusive after."""
        answer = []
        for d in ids:
            shared = d in self.flips and d not in self.read_once
            self.read_once.add(d)
            answer.append(
                {
                    "id": str(d),
                    "name": f"live-{str(d)[:6]}",
                    "topology_type": "PHYSICAL",
                    "status": "AVAILABLE",
                    "exclusive": not shared,
                }
            )
        return answer

    async def staged_events(self, rid):
        async with self.admin() as s:
            return sorted(
                await s.scalars(
                    text("SELECT subject FROM outbox WHERE payload->>'reservation_id' = :rid"),
                    {"rid": str(rid)},
                )
            )

    async def delete_own_rows(self):
        async with self.admin() as s:
            ids = list(
                await s.scalars(
                    select(Reservation.id).where(Reservation.user_id.in_(self.everyone))
                )
            )
            for table in ("reservation_devices", "reservation_dynamic_requests"):
                await s.execute(
                    text(f"DELETE FROM {table} WHERE reservation_id = ANY(:ids)"), {"ids": ids}
                )
            await s.execute(
                text("DELETE FROM fork_wiring_ledger WHERE reservation_id = ANY(:ids)"),
                {"ids": ids},
            )
            await s.execute(
                text("DELETE FROM outbox WHERE payload->>'reservation_id' = ANY(:ids)"),
                {"ids": [str(i) for i in ids]},
            )
            await s.execute(text("DELETE FROM reservations WHERE id = ANY(:ids)"), {"ids": ids})
            await s.commit()


@pytest.fixture
async def make_burst(admin):
    """A burst of n writers over seeded foreign rows, which must come through whole."""
    made: list[Burst] = []

    async def strangers(burst):
        where = "r.user_id <> ALL(:mine)"
        return await _snapshot(admin, HOLD, where, {"mine": burst.everyone})

    async def bystanders(burst):
        return await _snapshot(admin, WHOLE, "r.user_id = :who", {"who": burst.bystander})

    async def make(n):
        burst = Burst(admin, n)
        made.append(burst)
        await burst.seed()
        burst.before = (await strangers(burst), await bystanders(burst))
        return burst

    try:
        yield make
        for burst in made:
            assert (await strangers(burst), await bystanders(burst)) == burst.before
    finally:
        for burst in made:
            await burst.delete_own_rows()


# --- the writers: each returns its row, driven through the real service function -----


async def _future_create(burst, i, session):
    body = ReservationCreate(
        device_ids=[burst.flips[i]],
        start_time=burst.now + 30 * H,
        end_time=burst.now + 31 * H,
        purpose="t",
    )
    return await svc.create_reservation(session, body, burst.owners[i], "t")


async def _present_create(burst, i, session):
    """Starts now and runs into the other hold; ACTIVE with a topology, so it owes a
    fork create before its report."""
    body = ReservationCreate(
        device_ids=[burst.flips[i], burst.held[i]],
        topology_id=uuid.uuid4(),
        start_time=burst.now,
        end_time=burst.now + 31 * H,
        purpose="t",
    )
    return await svc.create_reservation(session, body, burst.owners[i], "t")


async def _patch_edit(burst, i, session):
    """Adds the flip device and removes a held one from an ACTIVE row, so it owes a
    holder-aware release, which reads on its own session, and a prune."""
    keep = uuid.uuid4()
    mine = await burst.insert(
        burst.owners[i],
        [burst.held[i], keep],
        burst.now + 29 * H,
        burst.now + 31 * H,
        status=ReservationStatus.ACTIVE,
    )
    body = ReservationUpdate(device_ids=[keep, burst.flips[i]])
    return await svc.update_reservation(session, mine, burst.owners[i], body, token="t")


async def _provision_result(burst, i, session):
    mine = await burst.insert(
        burst.owners[i],
        [burst.held[i]],
        burst.now + 29 * H,
        burst.now + 31 * H,
        status=ReservationStatus.PENDING_PROVISION,
        dynamic=True,
        topology_id=uuid.uuid4(),
        provision_started_at=burst.now,
    )
    row, applied = await svc.apply_provision_result(
        session, mine, succeeded=True, device_ids=[burst.flips[i]]
    )
    assert applied is True
    return row


CREATED = "herd.reservations.created"
UPDATED = "herd.reservations.updated"
WIRED = "herd.reservations.wiring_changed"
PENDING, ACTIVE = ReservationStatus.PENDING, ReservationStatus.ACTIVE
# writer, the steps it meets the others at, its row's status, the events it stages.
WRITERS = [
    pytest.param(_future_create, ["lookup"], PENDING, [], id="future_create"),
    pytest.param(
        _present_create, ["fork", "lookup"], ACTIVE, [CREATED, WIRED], id="present_create"
    ),
    pytest.param(_patch_edit, ["prune", "lookup"], ACTIVE, [UPDATED, WIRED], id="patch"),
    pytest.param(
        _provision_result, ["fork", "lookup"], ACTIVE, [CREATED, WIRED], id="provision_result"
    ),
]


async def _run(burst, writer, monkeypatch):
    """Run the burst's writers at once on a pool of n connections and no overflow, as
    the app's engine is built otherwise. Returns their rows and the seconds from the
    last meeting to the last answer."""
    engine = _make_engine(
        burst.name,
        pool_size=burst.n,
        max_overflow=0,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    writers_sessions = set()
    real_lookup, real_enqueue = svc._holding_windows, svc.enqueue_event

    async def lookup(db, *args, **kwargs):
        if db not in writers_sessions:
            # The report's own session: it has taken no connection yet.
            await burst.meet("lookup")
        return await real_lookup(db, *args, **kwargs)

    async def fork_create(*args, **kwargs):
        await burst.meet("fork")
        return 1

    async def cabling(method, path, **kwargs):
        assert path.endswith("/prune-devices"), path
        await burst.meet("prune")
        return httpx.Response(200, json={"changed": True, "version_number": 2, "released": []})

    async def enqueue(session, model, subject, payload, **kwargs):
        event_id = await real_enqueue(session, model, subject, payload, **kwargs)
        (await session.get(model, event_id)).published_at = datetime.now(timezone.utc)
        return event_id

    async def one(i):
        async with sessions() as session:
            writers_sessions.add(session)
            row = await writer(burst, i, session)
            # Read the answer as the response does, on the writer's session.
            return row.id, row.status, {uuid.UUID(str(d)) for d in row.device_ids}, row.updated_at

    monkeypatch.setattr(settings, "internal_api_token", "t")
    try:
        with (
            patch(f"{SVC}.AsyncSessionLocal", new=sessions),
            patch(f"{SVC}._holding_windows", new=lookup),
            patch(f"{SVC}.enqueue_event", new=enqueue),
            patch(f"{SVC}._fetch_devices", new=burst.fetch_devices),
            patch(f"{SVC}._fetch_devices_best_effort", new=burst.fetch_devices),
            patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
            patch(f"{SVC}._validate_topology_connectivity", new=AsyncMock()),
            patch(f"{SVC}._create_reservation_fork", new=fork_create),
            patch(f"{SVC}._cabling_fork_call", new=cabling),
        ):
            answers = await asyncio.gather(*(one(i) for i in range(burst.n)))
            return answers, time.monotonic() - burst.last_meeting
    finally:
        await engine.dispose()


def _actions(caplog):
    return [r for r in caplog.records if hasattr(r, "action")]


async def _assert_every_writer_reported_and_did_its_steps(burst, answers, status, events, caplog):
    records = _actions(caplog)
    failed = {r.action for r in records if r.action.endswith("_failed")} - {ENDED_LATE}
    assert failed == set()
    reported = {
        (r.reservation_id, r.other_reservation_id, r.device_id)
        for r in records
        if r.action == OVERLAP
    }
    assert reported == {
        (str(rid), str(burst.others[d]), str(d))
        for d, (rid, _, _, _) in zip(burst.flips, answers, strict=True)
    }
    for flip, (rid, answered, devices, _) in zip(burst.flips, answers, strict=True):
        assert answered == status
        assert flip in devices
        assert await burst.staged_events(rid) == events


@pytest.mark.parametrize("n", [1, 4])
@pytest.mark.parametrize("writer, steps, status, events", WRITERS)
async def test_a_burst_of_writers_as_large_as_the_pool_reports_every_overlap(
    writer, steps, status, events, n, make_burst, monkeypatch, caplog
):
    burst = await make_burst(n)
    with caplog.at_level(logging.WARNING, logger=svc.logger.name):
        answers, seconds = await _run(burst, writer, monkeypatch)
    assert burst.idle_in_transaction == [(step, 0) for step in steps]
    assert ENDED_LATE not in {r.action for r in _actions(caplog)}
    await _assert_every_writer_reported_and_did_its_steps(burst, answers, status, events, caplog)
    assert seconds < BURST_BOUND_SECONDS


@pytest.mark.parametrize("writer, steps, status, events", WRITERS)
async def test_a_writer_whose_connection_died_after_its_commit_answers_and_reports(
    writer, steps, status, events, make_burst, monkeypatch, caplog
):
    """The server ends the writer's connection once its writes are committed, before
    the writer gives it back. On a pool of one, the later steps get a new connection,
    the overlap is reported, and the answer is read from the row as it was loaded."""
    burst = await make_burst(1)
    real_end = svc._end_read_transaction
    ended: list[int] = []

    async def end_after_the_connection_died(db):
        if not ended:
            # The pids first, then each ended by its number: in one statement the server
            # may call pg_terminate_backend before it applies the name filter, and end
            # connections that are not this test's.
            async with burst.admin() as s:
                ended.extend(
                    await s.scalars(
                        text("SELECT pid FROM pg_stat_activity WHERE application_name = :a"),
                        {"a": burst.name},
                    )
                )
                for pid in ended:
                    assert await s.scalar(
                        text("SELECT pg_terminate_backend(:pid, 10000)"), {"pid": pid}
                    )
        await real_end(db)

    with (
        patch(f"{SVC}._end_read_transaction", new=end_after_the_connection_died),
        caplog.at_level(logging.WARNING, logger=svc.logger.name),
    ):
        answers, _ = await _run(burst, writer, monkeypatch)
    assert len(ended) == 1
    assert ENDED_LATE in {r.action for r in _actions(caplog)}
    await _assert_every_writer_reported_and_did_its_steps(burst, answers, status, events, caplog)
