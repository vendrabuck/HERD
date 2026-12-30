"""Postgres-live proof that a repeated release never frees a device a booking has taken,
and that none is lost (issue #2384, RES-HOLD-3, RES-HOLD-12, RES-HOLD-13).

The unit suite (test_owed_release.py) covers every way a hold ends; SQLite has no advisory
lock and no row lock, so who waits for whom is shown only here. The real create, cancel,
scheduled activation, and sweep step run on connections of their own against each other,
over the fake device table of `tests/_inventory_stand_in.py`, which can hold a status write
back:

- a release that is being written, and a create of its device: the create waits;
- a create that has its device locks and has not committed, and a release: the release
  waits, then finds the device held;
- a release that is being written, and a scheduled activation of its device: the activation
  has claimed its row and waits before it reserves;
- a release that is being written, and the sweep, another sweep, or the same reservation
  that comes to owe the device anew;
- seeded random runs of all of them, with inventory failing in every way it can.

A wait is seen in `pg_stat_activity` under the connection's own application name, never
assumed from a sleep. Every row is committed in a scratch schema of the test's own that
holds strangers' reservations first (issue #2245), compared after.
"""

import asyncio
import contextlib
import random
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

import herd_common.retry as retry_module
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
from app.services import owed_release
from app.services import reservation_service as svc
from app.tasks import expiration
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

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
        """Until a statement of `actor` waits for the lock `event` (`advisory` for a device
        lock, `transactionid` for a row another transaction has written or locked)."""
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


async def test_a_create_waits_for_a_release_that_is_being_written(bench):
    """The release looked for holders and found none; the device then reads AVAILABLE, so a
    booking that starts now comes past every check up to the device locks."""
    device = bench.device()
    await bench.owe(uuid.uuid4(), device)
    write = bench.hold_back("AVAILABLE")
    release = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)

    bench.inv.devices[device]["status"] = "AVAILABLE"
    create = bench.start("second", lambda: bench.create(device))
    await bench.waits_on("second", create, "advisory")
    write.go.set()
    await _done(release)
    booked = await _done(create)

    assert (booked.status, bench.inv.status(device)) == (ACTIVE, "RESERVED")
    assert [status for _, status in bench.inv.calls] == ["AVAILABLE", "RESERVED"]
    assert await bench.owed() == set()


async def test_a_release_waits_for_a_create_that_has_not_committed(bench, monkeypatch):
    device = bench.device()
    await bench.owe(uuid.uuid4(), device)
    judged = _Gate()
    real = svc._assert_no_window_conflicts

    async def with_its_locks(*args, **kwargs):
        await judged.stop()
        await real(*args, **kwargs)

    monkeypatch.setattr(svc, "_assert_no_window_conflicts", with_its_locks)
    bench.inv.devices[device]["status"] = "AVAILABLE"
    create = bench.start("second", lambda: bench.create(device))
    await asyncio.wait_for(judged.reached.wait(), LIMIT)

    # What the release reads of the device is older than the booking.
    bench.inv.devices[device]["status"] = "RESERVED"
    release = bench.start("first", sweep)
    await bench.waits_on("first", release, "advisory")
    judged.go.set()
    booked = await _done(create)
    await _done(release)

    assert (booked.status, bench.inv.status(device)) == (ACTIVE, "RESERVED")
    assert bench.inv.released() == []
    assert await bench.owed() == set()


@pytest.mark.parametrize("place", [0, 1])
async def test_a_scheduled_activation_waits_for_a_release_that_is_being_written(bench, place):
    """Its claim takes no device lock, so the release can have found no holder; the
    activation then waits before it reserves, whichever of its devices the release is of,
    and its RESERVED comes last."""
    device, another = bench.device(), bench.device(status="AVAILABLE")
    booked = [another]
    booked.insert(place, device)
    ended = await bench.insert(ACTIVE, device)
    write = bench.hold_back("AVAILABLE")
    release = bench.start("first", lambda: bench.cancel(ended))
    await asyncio.wait_for(write.reached.wait(), LIMIT)

    due = await bench.insert(PENDING, *booked)
    tick = bench.start("second", expiration._run_expiration_cycle)
    await bench.waits_on("second", tick, "advisory")
    assert await bench.status(due) == PROVISION
    write.go.set()
    await _done(release)
    await _done(tick)

    assert (await bench.status(due), bench.inv.status(device)) == (ACTIVE, "RESERVED")
    assert await bench.owed() == set()


async def test_a_holder_that_ends_while_its_device_is_set_reserved_again_releases_it_after(bench):
    """An earlier try was applied after the holder's RESERVED, and the sweep puts that right.
    It has the device lock while it writes, so the holder's own release comes last."""
    device = bench.device(status="AVAILABLE")
    await bench.owe(uuid.uuid4(), device)
    holder = await bench.insert(ACTIVE, device)
    write = bench.hold_back("RESERVED")
    repair = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    cancel = bench.start("second", lambda: bench.cancel(holder))
    await bench.waits_on("second", cancel, "advisory")
    assert await bench.status(holder) == ReservationStatus.CANCELLED
    write.go.set()
    await _done(repair)
    await _done(cancel)
    assert [status for _, status in bench.inv.calls] == ["RESERVED", "AVAILABLE"]
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def test_two_sweeps_that_set_one_device_reserved_again_look_for_its_holder_each(bench):
    """Two reservations owe one device that reads AVAILABLE under a holder. The holder ends
    while the first sweep writes: the second finds no holder and sets nothing RESERVED."""
    device = bench.device(status="AVAILABLE")
    await bench.owe(uuid.uuid4(), device)
    await bench.owe(uuid.uuid4(), device)
    holder = await bench.insert(ACTIVE, device)
    write = bench.hold_back("RESERVED")
    first = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    second = bench.start("second", sweep)
    await bench.waits_on("second", second, "advisory")
    await bench.end_and_stop(holder, device)
    write.go.set()
    await _done(first)
    await _done(second)
    await sweep()
    first_write, *later = [status for _, status in bench.inv.calls]
    assert (first_write, set(later)) == ("RESERVED", {"AVAILABLE"})
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def test_a_repeated_release_reads_its_device_after_a_write_that_is_under_way(bench):
    """The process of the holder stopped between its end and its first try, so its debt is a
    sweep's too. That sweep comes while another sets the device RESERVED for the holder: it
    waits for that write, and its own comes last."""
    device = bench.device(status="AVAILABLE")
    await bench.owe(uuid.uuid4(), device)
    holder = await bench.insert(ACTIVE, device)
    write = bench.hold_back("RESERVED")
    repair = bench.start("first", sweep)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await bench.end_and_stop(holder, device)
    release = bench.start("second", sweep)
    await bench.waits_on("second", release, "advisory")
    write.go.set()
    await _done(repair)
    await _done(release)
    assert [status for _, status in bench.inv.calls] == ["RESERVED", "AVAILABLE"]
    assert (bench.inv.status(device), await bench.owed()) == ("AVAILABLE", set())


async def test_a_repeated_release_reads_its_device_once_it_has_the_locks(bench):
    """An earlier try of the debt is applied over the holder's RESERVED while this one waits
    for the device's lock. Read before the wait, the device would be RESERVED still: the debt
    would be settled, and nothing would put the holder's status right."""
    device = bench.device()
    await bench.owe(uuid.uuid4(), device)
    await bench.insert(ACTIVE, device)
    async with bench.ledger.sessions() as s:
        await svc._acquire_device_locks(s, [device])
        release = bench.start("first", sweep)
        await bench.waits_on("first", release, "advisory")
        bench.inv.devices[device]["status"] = "AVAILABLE"
        await s.commit()
    await _done(release)
    assert bench.inv.calls == [([str(device)], "RESERVED")]
    assert (bench.inv.status(device), await bench.owed()) == ("RESERVED", set())


async def test_an_edit_whose_connections_are_lost_while_it_reserves_still_puts_back(bench):
    """A later edit takes the device off and releases it before the RESERVED of the edit
    that added it lands; meanwhile the database ends every connection of the first."""
    kept, added = bench.device(), bench.device(status="AVAILABLE")
    rid = await bench.insert(ACTIVE, kept)

    async def edit(*devices):
        async with bench.sessions() as s:
            body = ReservationUpdate(device_ids=list(devices))
            return await svc.update_reservation(s, rid, OWNER, body, token="t")

    write = bench.hold_back("RESERVED")
    first = bench.start("first", lambda: edit(kept, added))
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    await _done(bench.start("second", lambda: edit(kept)))
    assert bench.inv.status(added) == "AVAILABLE"
    await bench.lose_connections("first")
    write.go.set()
    assert set((await _done(first)).device_ids) == {kept, added}

    assert added not in await bench.held()
    assert bench.inv.status(added) == "AVAILABLE"
    assert await bench.owed() == set()


async def test_the_sweep_passes_by_a_debt_a_request_is_carrying_out(bench):
    """And the request settles its own debt alone, not another reservation's of the device."""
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
    assert await bench.owed() == {(mine, device), (stranger, device)}
    write.go.set()
    await _done(cancel)
    assert bench.inv.released() == [str(device)]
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
            await svc.release_owed_devices(s, rid, [device], context_label="t", repeated=True)

    release = bench.start("first", one_release)
    await asyncio.wait_for(write.reached.wait(), LIMIT)
    anew = bench.start("second", lambda: bench.owe(rid, device))
    await bench.waits_on("second", anew, "transactionid")
    write.go.set()
    await _done(anew)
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
    inventory failing in every way it can. Once it is well again and the sweep has run, a
    device is RESERVED if and only if a reservation in PENDING_PROVISION or ACTIVE has it."""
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
