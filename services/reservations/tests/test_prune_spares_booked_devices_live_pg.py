"""Postgres-live proof that no order of an add and a prune takes a held device's wires
(RES-FORK-26, issue #2379).

The real `update_reservation` and the real sweep step run on their own connections with
their transactions held open against each other, over one stand-in fork that keeps
cabling's permit rule (`_fork_prune_permits.StandInFork`; cabling's half is
`services/cabling/tests/test_fork_prune_permit_live_pg.py`). SQLite, which the unit suite
uses, takes no row lock, so only this suite shows who waits for whom:

- the add holds its reservation's row and has not committed: the sweep, which had read the
  marker and has its permit, waits for that row and then finds the device held;
- the sweep holds the row and has judged the device due a prune: the add waits, then voids
  the permit before it commits, and the prune, still on its way, changes nothing;
- two sweeps of one marker, and many adds against sweeps at random moments.

A wait is seen in `pg_stat_activity` under the connection's own application name, never
assumed from a sleep. Every row is committed in a scratch schema of the test's own that
holds strangers' reservations first (issue #2245), compared after.
"""

import asyncio
import random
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
from app.services import reservation_service as svc
from app.tasks.expiration import _run_pending_prune_reconcile
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests._fork_prune_permits import StandInFork
from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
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
            pending_fork_prune_device_ids=[str(d) for d in marker],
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
                patch("app.tasks.expiration.AsyncSessionLocal", new=made.sweeps_sessions),
            ):
                yield made
        finally:
            await made.dispose()


async def test_a_sweep_that_read_the_marker_waits_for_an_open_add_and_spares_the_device(actors):
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    judging, adding = _Gate(), _Gate()
    real_judge, real_void = svc._devices_due_a_prune, svc._void_fork_prune_permits

    async def judge(*args):
        await judging.stop()
        return await real_judge(*args)

    async def void(*args):
        await real_void(*args)
        await adding.stop()

    with (
        patch(f"{SVC}._cabling_fork_call", new=fork),
        patch(f"{SVC}._devices_due_a_prune", new=judge),
        patch(f"{SVC}._void_fork_prune_permits", new=void),
    ):
        sweep = actors.start(actors.sweep())
        await asyncio.wait_for(judging.reached.wait(), LIMIT)
        add = actors.start(actors.add(rid, a, b))
        await asyncio.wait_for(adding.reached.wait(), LIMIT)
        # The add holds the row and has committed nothing.
        assert await actors.held(rid) == {str(a)}
        judging.go.set()
        await actors.wait_until_it_waits_for_a_lock("the_sweep", sweep)
        adding.go.set()
        await asyncio.wait_for(asyncio.gather(add, sweep), LIMIT)

    assert fork.asked == [], "the sweep pruned a device the add had booked"
    assert fork.drawn == {str(a), str(b)}
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


async def test_an_add_waits_for_the_sweeps_judgment_and_voids_the_prune_that_follows(actors):
    a, b = uuid.uuid4(), uuid.uuid4()
    rid = await actors.book(a, marker=[b])
    fork = StandInFork([a, b])
    row_locked = _Gate()

    with patch(f"{SVC}._cabling_fork_call", new=fork):
        # The attempt's stamp is an UPDATE of its own; the judgment is the first FOR UPDATE.
        _StopsHoldingTheRow.gate = row_locked
        sweep = actors.start(actors.sweep())
        await asyncio.wait_for(row_locked.reached.wait(), LIMIT)
        add = actors.start(actors.add(rid, a, b))
        await actors.wait_until_it_waits_for_a_lock("the_add", add)

        async def the_add_commits_first():
            await asyncio.wait_for(asyncio.shield(add), LIMIT)

        fork.before_a_prune = the_add_commits_first
        row_locked.go.set()
        await asyncio.wait_for(asyncio.gather(add, sweep), LIMIT)

    assert (fork.asked, fork.refused_as_void) == ([[str(b)]], 1)
    assert fork.drawn == {str(a), str(b)}, "a prune sent before the add took the device"
    assert (await actors.held(rid), await actors.owed(rid)) == ({str(a), str(b)}, "SQL NULL")


async def test_two_sweeps_of_one_marker_prune_what_is_due_and_nothing_held(actors):
    a, b, c = (uuid.uuid4() for _ in range(3))
    rid = await actors.book(a, b, marker=[b, c])
    fork = StandInFork([a, b, c])
    with patch(f"{SVC}._cabling_fork_call", new=fork):
        await asyncio.wait_for(asyncio.gather(actors.sweep(), actors.sweep()), LIMIT)
        # One of the two may have found its permit void, and kept what is still owed.
        await actors.sweep()
    assert {d for named in fork.asked for d in named} == {str(c)}
    assert fork.drawn == {str(a), str(b)}
    assert await actors.owed(rid) == "SQL NULL"


async def test_adds_against_sweeps_at_random_moments_never_lose_a_held_device(actors):
    outcomes = set()
    for round_number in range(40):
        a, b = uuid.uuid4(), uuid.uuid4()
        rid = await actors.book(a, marker=[b])
        fork = StandInFork([a, b])
        held_before_the_prune: set[str] = set()

        async def read_what_is_held(rid=rid, into=held_before_the_prune):
            into |= await actors.held(rid)

        fork.before_a_prune = read_what_is_held

        async def after(seconds: float, call):
            await asyncio.sleep(seconds)
            await call

        with patch(f"{SVC}._cabling_fork_call", new=fork):
            await asyncio.wait_for(
                asyncio.gather(
                    after(random.uniform(0, 0.03), actors.add(rid, a, b)),
                    after(random.uniform(0, 0.03), actors.sweep()),
                ),
                LIMIT,
            )
        taken = set().union(*fork.released)
        assert not taken & held_before_the_prune, round_number
        assert await actors.held(rid) == {str(a), str(b)}
        assert await actors.owed(rid) == "SQL NULL"
        outcomes.add("pruned first" if taken else "spared")
    assert "spared" in outcomes
