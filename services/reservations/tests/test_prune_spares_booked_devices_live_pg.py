"""Postgres-live proof that no order of an add and a prune takes a held device's wires
(RES-FORK-27, issue #2379).

The real `update_reservation` and the real sweep step run on their own connections with
their transactions held open against each other, over one stand-in fork that keeps
cabling's rule for the number of the device set (`_fork_stand_in.StandInFork`; cabling's
half is `services/cabling/tests/test_fork_device_set_live_pg.py`, and both services
together are `test_fork_device_set_live_pg.py`). SQLite, which the unit suite uses, takes
no row lock, so only this suite shows who waits for whom:

- the add holds its reservation's row, has told its number, and has not committed: the
  sweep waits for that row and then finds the device held;
- the sweep holds the row and reads the devices held: the add waits, then tells a higher
  number before it commits, and the sweep's prune, still on its way, changes nothing;
- two sweeps of one marker, an add that commits at each step of a sweep, and two calls that
  go past one number cabling was told.

A wait is seen in `pg_stat_activity` under the connection's own application name, never
assumed from a sleep. Every row is committed in a scratch schema of the test's own that
holds strangers' reservations first (issue #2245), compared after.
"""

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
    TopologyType,
)
from app.schemas.reservation import ReservationUpdate
from app.services import fork_device_set
from app.services import reservation_service as svc
from app.tasks.expiration import _run_pending_prune_reconcile
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests._fork_stand_in import StandInFork
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture(autouse=True)
def _edits_tell_cabling(edits_tell_cabling):
    """Every edit here makes its call to cabling (conftest.py stubs it elsewhere)."""


SVC = "app.services.reservation_service"
READS_THE_SET = "app.services.fork_device_set.device_set_to_send"
OWNER = uuid.uuid4()
LIMIT = 15.0


class _Gate:
    """A place a task stops at: `reached` when it got there, `go` to let it on."""

    def __init__(self):
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def stop(self):
        self.reached.set()
        await self.go.wait()


class _StopsHoldingTheRow(AsyncSession):
    """Stops once, right after it locked a reservation's row."""

    gate: _Gate | None = None

    async def execute(self, statement, *args, **kwargs):
        result = await super().execute(statement, *args, **kwargs)
        gate = type(self).gate
        if gate is not None and getattr(statement, "_for_update_arg", None) is not None:
            type(self).gate = None
            await gate.stop()
        return result


class _Actors:
    """The add and the sweep, each on its own named connections."""

    def __init__(self, ledger):
        self.ledger = ledger
        self._engines = {n: ledger.engine(application_name=n) for n in ("the_add", "the_sweep")}
        self._add = async_sessionmaker(self._engines["the_add"], expire_on_commit=False)
        self.sweeps_sessions = async_sessionmaker(
            self._engines["the_sweep"], expire_on_commit=False, class_=_StopsHoldingTheRow
        )
        self._started: list[asyncio.Task] = []

    def start(self, call) -> asyncio.Task:
        task = asyncio.create_task(call)
        self._started.append(task)
        return task

    async def dispose(self):
        """Ends what a failed test left open: a transaction that still holds a row would
        keep the scratch schema from being dropped."""
        _StopsHoldingTheRow.gate = None
        for task in self._started:
            task.cancel()
        await asyncio.gather(*self._started, return_exceptions=True)
        for engine in self._engines.values():
            await engine.dispose()

    async def book(self, *held, marker) -> uuid.UUID:
        now = datetime.now(timezone.utc)
        row = Reservation(
            id=uuid.uuid4(),
            user_id=OWNER,
            device_ids=[str(d) for d in held],
            topology_type=TopologyType.PHYSICAL,
            purpose="t",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            status=ReservationStatus.ACTIVE,
            pending_fork_prune_device_ids=[str(d) for d in marker] or None,
        )
        async with self.ledger.sessions() as db:
            db.add(row)
            await db.commit()
        return row.id

    async def add(self, rid, *device_ids):
        async with self._add() as db:
            data = ReservationUpdate(device_ids=list(device_ids))
            return await svc.update_reservation(db, rid, OWNER, data, token="t")

    async def sweep(self):
        await _run_pending_prune_reconcile()

    async def held(self, rid) -> set[str]:
        async with self.ledger.sessions() as db:
            stmt = select(ReservationDevice.device_id).where(
                ReservationDevice.reservation_id == rid
            )
            return {str(d) for d in (await db.execute(stmt)).scalars()}

    async def owed(self, rid):
        """The marker, or "SQL NULL"."""
        col = Reservation.pending_fork_prune_device_ids
        async with self.ledger.sessions() as db:
            stmt = select(col.is_(None), col).where(Reservation.id == rid)
            is_null, value = (await db.execute(stmt)).one()
            return "SQL NULL" if is_null else value

    async def wait_until_it_waits_for_a_lock(self, name: str, task: asyncio.Task):
        async def seen():
            while True:
                assert not task.done(), f"{name} did not wait: {task}"
                async with self.ledger.sessions() as db:
                    waiting = await db.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a"
                            " AND wait_event_type = 'Lock'"
                        ),
                        {"a": name},
                    )
                if waiting:
                    return
                await asyncio.sleep(0.02)

        await asyncio.wait_for(seen(), LIMIT)


@pytest.fixture
async def actors(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "t")

    async def fetch(ids, *_args, **_kwargs):
        return [
            {
                "id": str(d),
                "name": "d",
                "status": "AVAILABLE",
                "topology_type": "PHYSICAL",
                "template_id": str(uuid.uuid4()),
                "exclusive": True,
            }
            for d in ids
        ]

    async with scratch_ledger(PG_DSN, "prune_spares") as ledger:
        made = _Actors(ledger)
        try:
            with (
                patch(f"{SVC}._fetch_devices", new=fetch),
                patch(f"{SVC}._fetch_devices_best_effort", new=fetch),
                patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
                # Once for the test: two sweeps at once would each restore the other's patch.
                patch(f"{SVC}.AsyncSessionLocal", new=made.sweeps_sessions),
                patch("app.services.fork_device_set.AsyncSessionLocal", new=made.sweeps_sessions),
                patch("app.tasks.expiration.AsyncSessionLocal", new=made.sweeps_sessions),
            ):
                yield made
        finally:
            await made.dispose()


async def test_a_sweep_that_read_the_marker_waits_for_an_open_add_and_spares_the_device(actors):
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    reading, adding = _Gate(), _Gate()
    real_read, real_tell = fork_device_set.device_set_to_send, svc._tell_device_set

    async def read(*args):
        await reading.stop()
        return await real_read(*args)

    async def tell(*args):
        await real_tell(*args)
        await adding.stop()

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(READS_THE_SET, new=read),
        patch(f"{SVC}._tell_device_set", new=tell),
    ):
        sweep = actors.start(actors.sweep())
        await asyncio.wait_for(reading.reached.wait(), LIMIT)
        add = actors.start(actors.add(rid, a, b))
        await asyncio.wait_for(adding.reached.wait(), LIMIT)
        # The add holds the row and has committed nothing.
        assert await actors.held(rid) == {str(a)}
        reading.go.set()
        await actors.wait_until_it_waits_for_a_lock("the_sweep", sweep)
        adding.go.set()
        await asyncio.wait_for(asyncio.gather(add, sweep), LIMIT)

    assert fork.asked == [], "the sweep pruned a device the add had booked"
    assert fork.drawn == {str(a), str(b)}
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


async def test_an_add_waits_for_the_sweeps_read_and_outruns_the_prune_that_follows(actors):
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    row_locked, marker_read = _Gate(), _Gate()
    real_read, real_marked = fork_device_set.device_set_to_send, svc._devices_marked_for_a_prune

    async def read(*args):
        if not row_locked.reached.is_set():
            _StopsHoldingTheRow.gate = row_locked
        return await real_read(*args)

    async def marked(*args):
        found = await real_marked(*args)
        if not marker_read.reached.is_set():
            await marker_read.stop()
        return found

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(READS_THE_SET, new=read),
        patch(f"{SVC}._devices_marked_for_a_prune", new=marked),
    ):
        sweep = actors.start(actors.sweep())
        await asyncio.wait_for(row_locked.reached.wait(), LIMIT)
        tells = _Gate()
        real_tell = svc._tell_device_set

        async def tell(*args):
            await tells.stop()
            await real_tell(*args)

        with patch(f"{SVC}._tell_device_set", new=tell):
            add = actors.start(actors.add(rid, a, b))
            await actors.wait_until_it_waits_for_a_lock("the_add", add)
            row_locked.go.set()
            # The add has the row now and has told nothing; the sweep judged B due.
            await asyncio.wait_for(tells.reached.wait(), LIMIT)
            await asyncio.wait_for(marker_read.reached.wait(), LIMIT)

            async def the_add_commits_first():
                tells.go.set()
                await asyncio.wait_for(asyncio.shield(add), LIMIT)

            fork.before_a_prune = the_add_commits_first
            marker_read.go.set()
            await asyncio.wait_for(asyncio.gather(add, sweep), LIMIT)

    assert (fork.asked, fork.refused_as_older) == ([[str(b)]], 1)
    assert fork.drawn == {str(a), str(b)}, "a prune sent before the add took the device"
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


async def test_a_sweep_that_read_a_marker_another_settled_prunes_nothing(actors):
    """The first sweep has read the marker and asked nothing yet; the second prunes the
    device and clears the marker; a tab that still draws it stores its draft."""
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    reading = _Gate()
    real_read = fork_device_set.device_set_to_send

    async def read(*args):
        if not reading.reached.is_set():
            await reading.stop()
        return await real_read(*args)

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(READS_THE_SET, new=read),
    ):
        first = actors.start(actors.sweep())
        await asyncio.wait_for(reading.reached.wait(), LIMIT)
        await asyncio.wait_for(actors.sweep(), LIMIT)
        assert (fork.asked, await actors.owed(rid)) == ([[str(b)]], "SQL NULL")
        fork.draw(b)
        reading.go.set()
        await asyncio.wait_for(first, LIMIT)
        assert fork.asked == [[str(b)]]
        await asyncio.wait_for(actors.add(rid, a, b), LIMIT)
    assert fork.drawn == {str(a), str(b)}
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


@pytest.mark.parametrize("first_prune", ["ok", "no_fork"])
async def test_a_late_end_of_a_prune_leaves_the_newer_debt(actors, first_prune):
    """The first removal's prune is carried out, or finds no fork yet, and its end is held
    open. The device is added, wired, and removed again; while the second prune is on its
    way the first ends and the device is added once more."""
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, b, marker=[])
    fork = StandInFork([a, b])
    fork.how = first_prune
    ending, ended = _Gate(), asyncio.Event()
    real_clear = svc._clear_pending_fork_prune

    async def clear(*args):
        if ending.reached.is_set():
            return await real_clear(*args)
        await ending.stop()
        await real_clear(*args)
        ended.set()

    async def the_first_ends_then_the_add_commits():
        ending.go.set()
        await asyncio.wait_for(ended.wait(), LIMIT)
        await asyncio.wait_for(actors.add(rid, a, b), LIMIT)

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(f"{SVC}._clear_pending_fork_prune", new=clear),
        patch("herd_common.retry.asyncio.sleep", new=AsyncMock()),
    ):
        first = actors.start(actors.add(rid, a))
        await asyncio.wait_for(ending.reached.wait(), LIMIT)
        assert fork.drawn == ({str(a)} if first_prune == "ok" else {str(a), str(b)})
        await asyncio.wait_for(actors.add(rid, a, b), LIMIT)
        fork.how = "ok"
        fork.draw(b)
        fork.before_a_prune = the_first_ends_then_the_add_commits
        await asyncio.wait_for(asyncio.gather(first, actors.add(rid, a)), LIMIT)

    assert fork.drawn == {str(a), str(b)}, "a prune sent before the last add took its device"
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


async def test_a_sweep_waits_for_the_read_of_another_and_both_settle(actors):
    """The first holds the row as it reads; the second waits, then settles the marker while
    the first one's prune is on its way. Both judged the same devices, so that prune is
    carried out, and finds nothing left."""
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    row_locked = _Gate()
    real_read = fork_device_set.device_set_to_send

    async def read(*args):
        if not row_locked.reached.is_set():
            _StopsHoldingTheRow.gate = row_locked
        return await real_read(*args)

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(READS_THE_SET, new=read),
    ):
        first = actors.start(actors.sweep())
        await asyncio.wait_for(row_locked.reached.wait(), LIMIT)
        second = actors.start(actors.sweep())
        await actors.wait_until_it_waits_for_a_lock("the_sweep", second)
        row_locked.go.set()
        await asyncio.wait_for(asyncio.gather(first, second), LIMIT)

    assert fork.refused_as_older == 0
    assert {tuple(named) for named in fork.asked} == {(str(b),)}
    assert (fork.drawn, await actors.owed(rid)) == ({str(a)}, "SQL NULL")


async def test_two_calls_go_past_one_number_together(actors):
    """Cabling was told 9 by an edit that never committed, and refused both calls. The one
    that waits for the other's row finds the number raised, and raises it no further."""
    a = uuid.uuid4()
    rid = await actors.book(a, marker=[])
    row_locked = _Gate()
    _StopsHoldingTheRow.gate = row_locked
    first = actors.start(fork_device_set.device_set_to_send(rid, 9))
    await asyncio.wait_for(row_locked.reached.wait(), LIMIT)
    second = actors.start(fork_device_set.device_set_to_send(rid, 9))
    await actors.wait_until_it_waits_for_a_lock("the_sweep", second)
    row_locked.go.set()
    found = await asyncio.wait_for(asyncio.gather(first, second), LIMIT)
    assert [(f.number, f.device_ids) for f in found] == [(10, (a,)), (10, (a,))]


async def test_two_sweeps_of_one_marker_prune_what_is_due_and_nothing_held(actors):
    a, b, c = (uuid.uuid4() for _ in range(3))
    rid = await actors.book(a, b, marker=[b, c])
    fork = StandInFork([a, b, c])
    with patch(f"{SVC}._cabling_fork_call", new=fork):
        await asyncio.wait_for(asyncio.gather(actors.sweep(), actors.sweep()), LIMIT)
        assert fork.drawn == {str(a), str(b)}, "neither sweep's prune was carried out"
        # One may have kept the other from clearing the marker.
        await actors.sweep()
    assert {d for named in fork.asked for d in named} == {str(c)}
    assert fork.drawn == {str(a), str(b)}
    assert await actors.owed(rid) == "SQL NULL"


# Where an add commits, from first to last: before the sweep stamps the row, before its
# attempt reads the devices held, before it reads the marker, as the prune arrives at
# cabling, and before its end is stored.
STEPS = [
    "_stamp_pending_prune_attempt",
    "device_set_to_send",
    "_devices_marked_for_a_prune",
    "the_prune_arrives",
    "_clear_pending_fork_prune",
]


@pytest.mark.parametrize("step", STEPS)
async def test_an_add_that_commits_at_any_step_of_a_sweep_keeps_what_the_fork_holds(actors, step):
    """The sweep has read the marker and stops before the step until the add committed.
    Only the prune that was carried out before the add took the device out of the fork."""
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    at_the_step = _Gate()

    if step == "the_prune_arrives":
        fork.before_a_prune = at_the_step.stop
        stopping = contextlib.nullcontext()
    else:
        module = fork_device_set if step == "device_set_to_send" else svc
        real = getattr(module, step)

        async def stop_first(*args, **kwargs):
            if not at_the_step.reached.is_set():
                await at_the_step.stop()
            return await real(*args, **kwargs)

        owner = "app.tasks.expiration" if step == STEPS[0] else module.__name__
        stopping = patch(f"{owner}.{step}", new=stop_first)

    with patch(f"{SVC}._cabling_fork_call", new=fork), stopping:
        sweep = actors.start(actors.sweep())
        await asyncio.wait_for(at_the_step.reached.wait(), LIMIT)
        await asyncio.wait_for(actors.add(rid, a, b), LIMIT)
        at_the_step.go.set()
        await asyncio.wait_for(sweep, LIMIT)

    pruned_first = step == "_clear_pending_fork_prune"
    assert fork.drawn == ({str(a)} if pruned_first else {str(a), str(b)})
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")
