"""Postgres-live proof that a device's status in inventory follows who has the device, in
both directions and however late inventory applies a write (issues #2384, #2532, and #2533,
RES-HOLD-3, RES-HOLD-12 to RES-HOLD-15).

The unit suite (test_owed_release.py) covers every way a hold ends; SQLite has no row lock,
so what two writers do to each other is shown only here. The real create, cancel, edit,
scheduled activation, and sweep step run on connections of their own against each other,
over the fake device table of `tests/_inventory_stand_in.py`, which can hold a status write
back and judges its number as inventory does:

- two writes of one device, whichever inventory applies first, for every pair of a hold and
  a release: the one that drew its number later stands;
- a writer that stops anywhere, at the counter too, holds up no other;
- while inventory answers, a booking of the device waits for nothing;
- a release, and the sweep, another sweep, or the same reservation that comes to owe the
  device anew;
- seeded random runs of all of them, with inventory failing in every way it can and
  applying writes after their senders gave up.

A wait is seen in `pg_stat_activity` under the connection's own application name, never
assumed from a sleep. Every row is committed in a scratch schema of the test's own that
holds strangers' reservations first (issue #2245), compared after.
"""

import asyncio
import contextlib
import itertools
import json
import random
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

import herd_common.retry as retry_module
import httpx
import pytest
import respx
from app.config import settings
from app.models.owed_release import OwedRelease
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationCreate, ReservationUpdate
from app.services import owed_release, status_number
from app.services import reservation_service as svc
from app.tasks import expiration
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.util import await_only

from tests._inventory_stand_in import Inventory, device_record
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


OWNER = uuid.uuid4()
LIMIT = 20.0
PENDING = ReservationStatus.PENDING
PROVISION = ReservationStatus.PENDING_PROVISION
ACTIVE = ReservationStatus.ACTIVE
HOUR = timedelta(hours=1)
sweep = expiration._run_owed_release_reconcile

# Whose connections the code that runs now uses.
_ACTOR: ContextVar[str] = ContextVar("actor", default="first")


class _Gate:
    """A place a call stops at: `reached` when it got there, `go` to let it on."""

    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def stop(self):
        self.reached.set()
        await self.go.wait()


class _Bench:
    def __init__(self, ledger, inv):
        self.ledger, self.inv = ledger, inv
        # The connections' names are this run's own: pg_stat_activity shows every run's.
        self._names = {n: f"{n}_{uuid.uuid4().hex[:12]}" for n in ("first", "second")}
        self._engines = {n: ledger.engine(application_name=a) for n, a in self._names.items()}
        self._sessions = {
            name: async_sessionmaker(engine, expire_on_commit=False)
            for name, engine in self._engines.items()
        }
        self._started: list[asyncio.Task] = []

    def sessions(self):
        return self._sessions[_ACTOR.get()]()

    def start(self, actor: str, call) -> asyncio.Task:
        async def run():
            _ACTOR.set(actor)
            return await call()

        task = asyncio.create_task(run())
        self._started.append(task)
        return task

    async def dispose(self):
        """Ends what a failed test left open: a transaction that still holds a row would
        keep the scratch schema from being dropped."""
        for task in self._started:
            task.cancel()
        await asyncio.gather(*self._started, return_exceptions=True)
        for engine in self._engines.values():
            await engine.dispose()

    def device(self, status="RESERVED") -> uuid.UUID:
        device_id = uuid.uuid4()
        self.inv.devices[device_id] = device_record(device_id, status=status)
        return device_id

    async def insert(self, status, *device_ids, start=None) -> uuid.UUID:
        now = datetime.now(timezone.utc)
        row = Reservation(
            id=uuid.uuid4(),
            user_id=OWNER,
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=start or now - HOUR,
            end_time=now + 2 * HOUR,
            status=status,
        )
        row.add_devices(device_ids, {})
        async with self.ledger.sessions() as s:
            s.add(row)
            await s.commit()
        return row.id

    async def owe(self, rid, *device_ids):
        async with self.sessions() as s:
            await owed_release.owe(s, rid, device_ids)
            await s.commit()

    async def owed(self) -> set[tuple[uuid.UUID, uuid.UUID]]:
        async with self.ledger.sessions() as s:
            rows = await s.execute(select(OwedRelease.reservation_id, OwedRelease.device_id))
            return {tuple(row) for row in rows}

    async def status(self, rid) -> ReservationStatus:
        async with self.ledger.sessions() as s:
            return await s.scalar(select(Reservation.status).where(Reservation.id == rid))

    async def held(self) -> set[uuid.UUID]:
        async with self.ledger.sessions() as s:
            rows = await s.execute(
                select(ReservationDevice.device_id)
                .join(Reservation, Reservation.id == ReservationDevice.reservation_id)
                .where(Reservation.status.in_((PROVISION, ACTIVE)))
            )
            return set(rows.scalars())

    async def create(self, *device_ids, starts_in=timedelta(0)) -> Reservation:
        now = datetime.now(timezone.utc)
        body = ReservationCreate(
            device_ids=list(device_ids),
            purpose="t",
            start_time=now + starts_in,
            end_time=now + starts_in + HOUR,
        )
        async with self.sessions() as s:
            return await svc.create_reservation(s, body, OWNER, "t")

    async def cancel(self, rid):
        async with self.sessions() as s:
            return await svc.cancel_reservation(s, rid, OWNER, "t")

    async def end_and_stop(self, rid, *device_ids):
        """`rid` is cancelled in a process that stops right after the commit."""
        async with self.ledger.sessions() as s:
            (await s.get(Reservation, rid)).status = ReservationStatus.CANCELLED
            await owed_release.owe(s, rid, device_ids)
            await s.commit()

    def hold_back(self, status: str) -> _Gate:
        """Stop the next batch that writes `status` before inventory applies it."""
        gate = _Gate()

        async def stop():
            if self.inv.calls[-1][1] == status:
                self.inv.on_call = None
                await gate.stop()

        self.inv.on_call = stop
        return gate

    async def waits_on(self, actor: str, task: asyncio.Task, event: str) -> None:
        """Until a statement of `actor` waits for the lock `event` (`transactionid` for a row
        another transaction has written or locked)."""
        async with asyncio.timeout(LIMIT):
            while True:
                assert not task.done(), f"{actor} waited for nothing: {task}"
                async with self.ledger.sessions() as s:
                    waits = await s.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"
                            " AND wait_event_type = 'Lock' AND wait_event = :event"
                        ),
                        {"name": self._names[actor], "event": event},
                    )
                if waits:
                    return
                await asyncio.sleep(0.02)

    async def lose_connections(self, actor: str) -> None:
        """The database ends every connection of `actor` that is in a transaction."""
        async with self.ledger.sessions() as s:
            await s.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                    " WHERE application_name = :name AND xact_start IS NOT NULL"
                ),
                {"name": self._names[actor]},
            )


@pytest.fixture
async def bench(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "internal-token-2384")
    async with scratch_ledger(PG_DSN, "owed") as ledger:
        with respx.mock(assert_all_called=False) as router:
            b = _Bench(ledger, Inventory(router, {}))
            monkeypatch.setattr(svc, "AsyncSessionLocal", b.sessions)
            monkeypatch.setattr(expiration, "AsyncSessionLocal", b.sessions)
            try:
                yield b
            finally:
                await b.dispose()


async def _done(task: asyncio.Task):
    return await asyncio.wait_for(task, LIMIT)


async def _edit(bench, rid, *devices):
    async with bench.sessions() as s:
        body = ReservationUpdate(device_ids=list(devices))
        return await svc.update_reservation(s, rid, OWNER, body, token="t")


# --- of two writes the one that drew its number later stands ------------------------------
#
# Each takes the device (RESERVED for an earlier reservation, or free) and returns a call
# that writes its status, a hold's or a release's.


async def _a_create(bench, device):
    bench.inv.devices[device]["status"] = "AVAILABLE"
    return lambda: bench.create(device)


async def _an_edit(bench, device):
    kept = bench.device()
    rid = await bench.insert(ACTIVE, kept)
    bench.inv.devices[device]["status"] = "AVAILABLE"
    return lambda: _edit(bench, rid, kept, device)


async def _a_scheduled_start(bench, device):
    await bench.insert(PENDING, device)
    return expiration._run_expiration_cycle


HOLDS = pytest.mark.parametrize("hold", [_a_create, _an_edit, _a_scheduled_start])


@HOLDS
@pytest.mark.parametrize("late", [True, False])
async def test_a_hold_stands_over_a_release_that_was_sent_before_it(bench, hold, late):
    """The release looked for holders and found none. It arrives after the hold's write or
    before it, and the hold waits for it in neither case. One that was overtaken stays owed, and
    the next tick finds the holder."""
    device = bench.device()
    await bench.owe(uuid.uuid4(), device)
    write = bench.hold_back("AVAILABLE")
    release = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)

    take = await hold(bench, device)
    if late:
        await _done(bench.start("second", take))
        assert bench.inv.status(device) == "RESERVED"
        write.go.set()
        await _done(release)
        assert (bench.inv.status(device), len(await bench.owed())) == ("RESERVED", 1)
        await sweep()
    else:
        write.go.set()
        await _done(release)
        await _done(bench.start("second", take))
    assert device in await bench.held()
    assert (bench.inv.status(device), await bench.owed()) == ("RESERVED", set())


@pytest.mark.parametrize(
    "numbers",
    [
        # The first answer moves the counter past the number the second write meets.
        pytest.param([4000] * 2, id="above-every-number-drawn"),
        # The other writes have moved the counter past it before the first answer.
        pytest.param([6] * 10, id="below-a-number-drawn-meanwhile"),
    ],
)
async def test_releases_beside_a_counter_that_is_behind_are_all_made(bench, numbers):
    """This database is older than inventory's, and every number is drawn before a write is
    answered. A number inventory names tells an old write from a newer one of this database in
    neither case, so no release it left out is settled."""
    devices = [bench.device() for _ in numbers]
    rids = [await bench.insert(ACTIVE, d) for d in devices]
    bench.inv.newest = dict(zip(devices, numbers, strict=True))
    all_drawn, sent = asyncio.Event(), []

    async def wait_for_all():
        sent.append(1)
        if len(sent) == len(devices):
            all_drawn.set()
        await all_drawn.wait()

    bench.inv.on_call = wait_for_all
    cancels = [
        bench.start(actor, lambda rid=rid: bench.cancel(rid))
        for rid, actor in zip(rids, itertools.cycle(("first", "second")))
    ]
    for cancel in cancels:
        await _done(cancel)
    released = {d for d in devices if bench.inv.status(d) == "AVAILABLE"}
    assert {device for _, device in await bench.owed()} == set(devices) - released
    await sweep()
    assert {bench.inv.status(d) for d in devices} == {"AVAILABLE"}
    assert await bench.owed() == set()


@HOLDS
@pytest.mark.parametrize("end", ["cancel", "sweep"])
async def test_a_release_stands_over_a_hold_that_was_sent_before_it(bench, hold, end):
    """The hold's RESERVED arrives after its reservation has ended and the release was
    answered: by the cancel itself, or by a sweep after the cancel's process has stopped."""
    device = bench.device()
    take = await hold(bench, device)
    write = bench.hold_back("RESERVED")
    holding = bench.start("first", take)
    await asyncio.wait_for(write.reached.wait(), LIMIT)

    async with bench.ledger.sessions() as s:
        rid = await s.scalar(
            select(ReservationDevice.reservation_id).where(ReservationDevice.device_id == device)
        )
    if end == "cancel":
        await _done(bench.start("second", lambda: bench.cancel(rid)))
    else:
        await bench.end_and_stop(rid, device)
        await _done(bench.start("second", sweep))
    assert await bench.owed() == set()
    write.go.set()
    await _done(holding)
    assert await bench.status(rid) == ReservationStatus.CANCELLED
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def test_a_writer_that_stops_before_it_reads_the_holders_holds_up_no_other(
    bench, monkeypatch
):
    """Its number is lower, so what it writes when it goes on changes nothing, although it reads
    the holders last."""
    device = bench.device()
    reads = _Gate()
    real = svc._devices_a_reservation_holds

    async def stops_once(db, device_ids):
        monkeypatch.setattr(svc, "_devices_a_reservation_holds", real)
        await reads.stop()
        return await real(db, device_ids)

    monkeypatch.setattr(svc, "_devices_a_reservation_holds", stops_once)
    first = bench.start("first", lambda: _write(bench, device))
    await asyncio.wait_for(reads.reached.wait(), LIMIT)
    assert await _done(bench.start("second", lambda: _write(bench, device))) == set()
    assert (first.done(), bench.inv.status(device)) == (False, "AVAILABLE")
    reads.go.set()
    with pytest.raises(svc.StatusWriteOutrun):
        await _done(first)
    assert bench.inv.status(device) == "AVAILABLE"


@pytest.mark.parametrize("statement", ["draw", "catch_up"])
async def test_a_process_that_stops_at_the_counter_holds_up_no_other(bench, statement):
    """The earliest place a process can stop once it has locked the counter's row is where the
    answer to that statement comes. The row is free by then, so every other write goes on."""
    device, stopped, go_on = bench.device(), asyncio.Event(), asyncio.Event()
    await _write(bench, device)  # the row is there
    kind = {"draw": "INSERT", "catch_up": "UPDATE"}[statement]
    engine = bench._engines["first"].sync_engine

    def stop(conn, cursor, sql, *_):
        if sql.startswith(kind) and "status_write_counter" in sql and not stopped.is_set():
            stopped.set()
            await_only(go_on.wait())

    event.listen(engine, "after_cursor_execute", stop)
    if statement == "catch_up":
        bench.inv.newest[device] = 4000
    first = bench.start("first", lambda: _write(bench, device))
    await asyncio.wait_for(stopped.wait(), LIMIT)
    other = bench.device()
    assert await _done(bench.start("second", lambda: _write(bench, other))) == set()
    assert (first.done(), bench.inv.status(other)) == (False, "AVAILABLE")
    go_on.set()
    await asyncio.wait({first}, timeout=LIMIT)
    assert (first.exception() is None) == (statement == "draw")


@pytest.mark.parametrize("change", ["taken", "ended", "ended-and-owed-before"])
async def test_an_older_truth_that_lands_last_is_put_right(bench, monkeypatch, change):
    """The lower of two numbers reads the holders last. The holder changes between the two
    reads, in a process that stops before its own write. The release with the lower number
    writes the new truth and is settled; then the older truth lands, with the higher number.
    The sweep still knows of the change: the holder is there, or its release is owed, anew
    when the settled one was of the same reservation."""
    device = bench.device("RESERVED" if change == "taken" else "AVAILABLE")
    earlier, other = uuid.uuid4(), uuid.uuid4()
    if change != "taken":
        holder = await bench.insert(ACTIVE, device)
        earlier = holder if change == "ended-and-owed-before" else earlier
    await bench.owe(earlier, device)
    await bench.owe(other, device)
    old, new = ("AVAILABLE", "RESERVED") if change == "taken" else ("RESERVED", "AVAILABLE")
    reads = _Gate()
    real = svc._devices_a_reservation_holds

    async def stops_once(db, device_ids):
        if not reads.reached.is_set():
            await reads.stop()
        return await real(db, device_ids)

    async def release(rid):
        async with bench.sessions() as s:
            await svc.release_owed_devices(s, rid, [device], context_label="t")

    monkeypatch.setattr(svc, "_devices_a_reservation_holds", stops_once)
    lower = bench.start("first", lambda: release(earlier))
    await asyncio.wait_for(reads.reached.wait(), LIMIT)
    write = bench.hold_back(old)
    higher = bench.start("second", lambda: release(other))
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    if change == "taken":
        await bench.insert(ACTIVE, device)
    else:
        await bench.end_and_stop(holder, device)
    reads.go.set()
    await _done(lower)
    assert bench.inv.status(device) == new
    write.go.set()
    await _done(higher)
    assert bench.inv.status(device) == old
    assert await bench.owed() == (set() if change == "taken" else {(holder, device)})
    await sweep()
    assert (bench.inv.status(device), await bench.owed()) == (new, set())


@contextlib.contextmanager
def _at_the_counter(bench, answer, *, at=1):
    """The `at`-th statement on the counter's row of the actor "first" is refused by the
    database, or cancelled once it has run."""
    engine, seen = bench._engines["first"].sync_engine, []

    def before(conn, cursor, sql, parameters, *_):
        if "status_write_counter" in sql:
            seen.append(sql)
            if len(seen) == at and answer == "refused":
                return "SELECT 1/0", ()
        return sql, parameters

    def after(conn, cursor, sql, *_):
        if "status_write_counter" in sql and len(seen) == at and answer == "cancelled":
            raise asyncio.CancelledError

    event.listen(engine, "before_cursor_execute", before, retval=True)
    event.listen(engine, "after_cursor_execute", after)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)


@pytest.mark.parametrize("answer", ["taken", "refused", "cancelled"])
@pytest.mark.parametrize("statement", ["draw", "catch_up"])
async def test_a_statement_on_the_counter_leaves_the_session_as_it_was(bench, statement, answer):
    """The mode that makes the database end its transaction never reaches the session, whatever
    comes of the statement: what the session writes next can be rolled back."""
    ends = {"taken": contextlib.nullcontext(), "refused": pytest.raises(DBAPIError)}
    async with bench.sessions() as s:
        with (
            _at_the_counter(bench, answer),
            ends.get(answer) or pytest.raises(asyncio.CancelledError),
        ):
            if statement == "draw":
                await status_number.draw(s)
            else:
                await status_number.catch_up(s, 9)
        assert not s.in_transaction()
        await owed_release.owe(s, uuid.uuid4(), [uuid.uuid4()])
        await s.rollback()
    assert await bench.owed() == set()


@pytest.mark.parametrize("statement", ["draw", "catch_up"])
async def test_a_statement_on_the_counter_waits_for_no_second_connection(bench, statement):
    """Its caller is in a transaction. It has given that connection back by the time the
    statement takes one, so callers that fill the pool never wait for each other."""
    engine, in_use = bench._engines["first"].sync_engine, []

    @event.listens_for(engine, "before_cursor_execute")
    def count(conn, cursor, sql, *_):
        if "status_write_counter" in sql:
            in_use.append(engine.pool.checkedout())

    async with bench.sessions() as s:
        await s.execute(text("SELECT 1"))
        await (status_number.draw(s) if statement == "draw" else status_number.catch_up(s, 9))
    assert in_use == [1]


async def test_a_create_whose_last_number_is_refused_ends_in_one_transaction(bench, monkeypatch):
    """Inventory took its first write and the answer was lost. The process stops between the
    claim that fails the reservation and the commit: the claim is gone with it, so the backstop
    still finds the reservation, and the device is free again."""
    device = bench.device("AVAILABLE")
    bench.inv.modes = ["lost", "refuse"]
    real = svc.stamp_purpose_classify_requested

    def stops(reservation):
        raise asyncio.CancelledError

    monkeypatch.setattr(svc, "stamp_purpose_classify_requested", stops)
    with _at_the_counter(bench, "refused", at=3), pytest.raises(asyncio.CancelledError):
        await bench.create(device)
    monkeypatch.setattr(svc, "stamp_purpose_classify_requested", real)
    async with bench.ledger.sessions() as s:
        row = await s.scalar(select(Reservation).where(Reservation.user_id == OWNER))
        assert row.status == PROVISION
        row.provision_started_at = datetime.now(timezone.utc) - timedelta(days=1)
        await s.commit()
    assert (bench.inv.status(device), await bench.owed()) == ("RESERVED", set())
    await expiration._run_expiration_cycle()
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def _write(bench, device):
    async with bench.sessions() as s:
        return await svc.write_device_statuses(s, [device])


async def test_numbers_drawn_at_once_are_all_different_and_follow_the_commits(bench):
    """Eight writers draw ten each: a number is above every one that had been committed when
    it was asked for."""
    drawn: list[int] = []

    async def draws():
        for _ in range(10):
            async with bench.sessions() as s:
                before = max(drawn, default=0)
                number = await status_number.draw(s)
                assert number > before
                await s.commit()
            drawn.append(number)

    await _done(asyncio.gather(*(bench.start(a, draws) for a in ("first", "second") * 4)))
    assert sorted(drawn) == list(range(1, 81))


async def test_a_booking_waits_for_nothing_while_inventory_takes_a_release(bench):
    """The device reads AVAILABLE while its release is under way, so a booking that starts now
    comes past every check, takes the device's lock, and ends before the release does."""
    device = bench.device(status="AVAILABLE")
    await bench.owe(uuid.uuid4(), device)
    write = bench.hold_back("AVAILABLE")
    release = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    booked = await _done(bench.start("second", lambda: bench.create(device)))
    assert (booked.status, release.done()) == (ACTIVE, False)
    write.go.set()
    await _done(release)
    assert bench.inv.status(device) == "RESERVED"
    await sweep()
    assert (bench.inv.status(device), await bench.owed()) == ("RESERVED", set())


async def test_two_sweeps_that_set_one_device_reserved_again_look_for_its_holder_each(bench):
    """Two reservations owe one device that reads AVAILABLE under a holder. The holder ends
    while the first sweep writes: the second finds no holder, and its write stands."""
    device = bench.device(status="AVAILABLE")
    await bench.owe(uuid.uuid4(), device)
    await bench.owe(uuid.uuid4(), device)
    holder = await bench.insert(ACTIVE, device)
    write = bench.hold_back("RESERVED")
    first = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await bench.end_and_stop(holder, device)
    await _done(bench.start("second", sweep))
    write.go.set()
    await _done(first)
    await sweep()
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def test_an_edit_whose_connections_are_lost_while_it_reserves_answers_all_the_same(bench):
    """A later edit takes the device off and releases it before the RESERVED of the edit that
    added it arrives; meanwhile the database ends every connection of the first."""
    kept, added = bench.device(), bench.device(status="AVAILABLE")
    rid = await bench.insert(ACTIVE, kept)
    write = bench.hold_back("RESERVED")
    first = bench.start("first", lambda: _edit(bench, rid, kept, added))
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await _done(bench.start("second", lambda: _edit(bench, rid, kept)))
    assert bench.inv.status(added) == "AVAILABLE"
    await bench.lose_connections("first")
    write.go.set()
    assert set((await _done(first)).device_ids) == {kept, added}
    assert added not in await bench.held()
    assert (bench.inv.status(added), await bench.owed()) == ("AVAILABLE", set())


async def test_a_request_settles_its_own_debt_alone(bench):
    """Not another reservation's of the device. A sweep that comes while inventory answers the
    request tries the same debt, and neither is held up by the other."""
    device = bench.device()
    stranger = uuid.uuid4()
    await bench.owe(stranger, device)
    async with bench.ledger.sessions() as s:
        debt = await s.get(OwedRelease, (stranger, device))
        debt.tried_at = datetime.now(timezone.utc) + HOUR  # not this tick's
        await s.commit()
    mine = await bench.insert(ACTIVE, device)
    write = bench.hold_back("AVAILABLE")
    cancel = bench.start("first", lambda: bench.cancel(mine))
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await _done(bench.start("second", sweep))
    assert await bench.owed() == {(stranger, device)}
    write.go.set()
    await _done(cancel)
    assert bench.inv.status(device) == "AVAILABLE"
    assert await bench.owed() == {(stranger, device)}


async def test_two_sweeps_at_once_write_each_device_once(bench):
    devices = [bench.device() for _ in range(40)]
    for device in devices:
        await bench.owe(uuid.uuid4(), device)
    await _done(asyncio.gather(bench.start("first", sweep), bench.start("second", sweep)))
    assert sorted(bench.inv.released()) == sorted(str(d) for d in devices)
    assert {bench.inv.status(d) for d in devices} == {"AVAILABLE"}
    assert await bench.owed() == set()


async def test_two_sweeps_at_once_count_a_refused_try_once(bench):
    device, rid = bench.device(), uuid.uuid4()
    await bench.owe(rid, device)
    bench.inv.refused = {device}
    await _done(asyncio.gather(bench.start("first", sweep), bench.start("second", sweep)))
    async with bench.ledger.sessions() as s:
        debt = await s.get(OwedRelease, (rid, device))
    assert debt.refusals == len(bench.inv.released())


async def test_a_device_owed_anew_during_its_release_is_still_owed_after(bench):
    """The later debt may be for a later hold, which the release under way knows nothing of.
    One release and not a sweep, whose next look in the same tick may settle the later debt."""
    device, rid = bench.device(), uuid.uuid4()
    await bench.owe(rid, device)
    write = bench.hold_back("AVAILABLE")

    async def one_release():
        async with bench.sessions() as s:
            await svc.release_owed_devices(s, rid, [device], context_label="t")

    release = bench.start("first", one_release)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await _done(bench.start("second", lambda: bench.owe(rid, device)))
    write.go.set()
    await _done(release)
    assert bench.inv.released() == [str(device)]
    assert await bench.owed() == {(rid, device)}


async def test_devices_owed_anew_and_their_release_lock_their_rows_in_one_order(bench):
    """A release locks its rows lowest device first; here it has the first and not yet the
    second when the reservation comes to owe both again, named the other way round."""
    low, high = sorted((bench.device(), bench.device()))
    rid = uuid.uuid4()
    await bench.owe(rid, low, high)
    async with bench.ledger.sessions() as s:
        debts = await owed_release.read(s, rid, [low, high])
        await owed_release.confirm(s, debts[:1])
        anew = bench.start("second", lambda: bench.owe(rid, high, low))
        await bench.waits_on("second", anew, "transactionid")
        assert await owed_release.confirm(s, debts[1:]) == debts[1:]
        await s.commit()
    await _done(anew)


async def test_what_the_sweep_finds_is_stored_in_the_order_a_change_owes_it(bench):
    """A change that owes the lower device first and then the higher one, beside a sweep that
    found both and names them the other way round: the sweep waits, holding neither row."""
    low, high = sorted((bench.device(), bench.device()))
    rid = uuid.uuid4()

    async def finds():
        async with bench.sessions() as s:
            await owed_release.owe_unless_owed(s, [(rid, high), (rid, low)])
            await s.commit()

    async with bench.ledger.sessions() as s:
        await owed_release.owe(s, rid, [low])
        found = bench.start("second", finds)
        await bench.waits_on("second", found, "transactionid")
        await owed_release.owe(s, rid, [high])
        await s.commit()
    await _done(found)
    assert await bench.owed() == {(rid, low), (rid, high)}


async def test_the_order_is_never_tried_first_then_longest_ago(bench):
    now = datetime.now(timezone.utc)
    devices = [bench.device() for _ in range(4)]
    rid = uuid.uuid4()
    async with bench.ledger.sessions() as s:
        for device, tried, owed in zip(
            devices, (now - HOUR, None, now - 2 * HOUR, None), (4, 3, 2, 1), strict=True
        ):
            s.add(
                OwedRelease(
                    reservation_id=rid,
                    device_id=device,
                    owed_at=now - owed * HOUR,
                    tried_at=tried,
                )
            )
        await s.commit()
    await sweep()
    assert bench.inv.released() == [str(devices[i]) for i in (1, 3, 2, 0)]


@pytest.mark.parametrize("seed", range(12))
async def test_random_runs_end_with_reserved_exactly_where_a_reservation_holds(
    bench, monkeypatch, seed
):
    """Creates, cancels, releases, scheduled bookings, ticks, and two sweeps at once, with
    inventory failing in every way it can and applying one write in four after its sender gave
    up. Once inventory is well again, one run of the sweep puts every device right, and what
    is applied after that changes none: a device is RESERVED if and only if a reservation in
    PENDING_PROVISION or ACTIVE has it."""
    rnd = random.Random(seed)
    devices = [bench.device(status="AVAILABLE") for _ in range(4)]
    real_sleep = asyncio.sleep

    async def short(_):
        await real_sleep(0)

    monkeypatch.setattr(retry_module, "asyncio", type("A", (), {"sleep": staticmethod(short)}))

    async def slow_and_unwell():
        await real_sleep(rnd.random() * 0.01)
        # Most releases fail, so that many devices are owed while others book them.
        well = 0.3 if bench.inv.calls[-1][1] == "AVAILABLE" else 0.85
        unwell = rnd.choice(["lost", "refuse", "unreachable", "reject"])
        bench.inv.mode = "ok" if rnd.random() < well else unwell

    bench.inv.on_call = slow_and_unwell
    late = []

    async def applies_some_too_late(request):
        body = json.loads(request.content)
        if bench.inv.on_call is None or rnd.random() < 0.75:
            return await bench.inv._status_batch(request)
        late.append(body)
        if rnd.random() < 0.5:  # while the run goes on, else after its last sweep
            asyncio.get_running_loop().call_later(rnd.random() * 0.05, apply_one)
        raise httpx.ReadTimeout("no answer in time", request=request)

    def apply_one():
        if late:
            body = late.pop(rnd.randrange(len(late)))
            ids = [uuid.UUID(i) for i in body["device_ids"]]
            bench.inv.apply(ids, body["status"], body["only_from"], body["write_number"])

    bench.inv.route.mock(side_effect=applies_some_too_late)

    async def books():
        for _ in range(8):
            wanted = rnd.sample(devices, rnd.choice([1, 2]))
            # A device that is owed cannot be booked from now, only for later.
            starts_in = rnd.choice([timedelta(0), *[timedelta(minutes=10)] * 3])
            # A device that is held, not AVAILABLE, or not RESERVED in three tries.
            with contextlib.suppress(ValueError, LookupError, RuntimeError):
                booked = await bench.create(*wanted, starts_in=starts_in)
                if starts_in:
                    async with bench.sessions() as s:
                        row = await s.get(Reservation, booked.id)
                        row.start_time = datetime.now(timezone.utc)
                        await s.commit()
                await real_sleep(rnd.random() * 0.02)
                async with bench.sessions() as s:
                    end = rnd.choice([svc.cancel_reservation, svc.release_reservation, None])
                    if end is not None:
                        await end(s, booked.id, OWNER, "t")

    async def ticks():
        for _ in range(16):
            await sweep()
            await expiration._run_expiration_cycle()
            await real_sleep(rnd.random() * 0.01)

    async with asyncio.timeout(60):
        await asyncio.gather(
            *(bench.start("first", books) for _ in range(4)),
            bench.start("first", ticks),
            bench.start("second", ticks),
        )
    bench.inv.on_call, bench.inv.mode = None, "ok"
    await sweep()
    assert await bench.owed() == set()
    held = await bench.held()
    assert {d for d in devices if bench.inv.status(d) == "RESERVED"} == held.intersection(devices)
    while late:
        apply_one()
    assert {d for d in devices if bench.inv.status(d) == "RESERVED"} == held.intersection(devices)
