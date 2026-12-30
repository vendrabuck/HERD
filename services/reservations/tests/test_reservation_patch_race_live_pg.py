"""Postgres-live proof that a reservation PATCH obeys the hold rule under a racing cancel.

Issue #994. `update_reservation` read the row's status once, spent seconds on
inventory and cabling HTTP calls, wrote inventory BEFORE committing, and committed
with no status check, so a cancel that committed during the PATCH still got the
added device set RESERVED (a device held by nobody) and a `reservation.updated`
staged on a terminal row. The edit now commits under a self-transition status
compare-and-swap and writes inventory only after the commit; a cancel that commits
after the edit writes the newer status of the added device.

test_reservation_patch_hold.py pins each path deterministically on SQLite, which
never contends for a row and shares one connection between sessions. This file runs
PATCH and cancel as REAL concurrent asyncio tasks over SEPARATE Postgres sessions,
through the real production functions:

  - cancel during the PATCH's device fetch (before its commit): the PATCH must keep
    nothing, stage nothing, and write no RESERVED;
  - cancel during the PATCH's post-commit RESERVED flip: the added device's last
    inventory write must be AVAILABLE;
  - a jittered loop firing the cancel at offsets straddling the PATCH's commit, so
    the row lock itself is contended.

Asserted in every case: the row ends CANCELLED, exactly one `reservation.cancelled`
is staged, a `reservation.updated` exists only when the PATCH returned, and the
added device is never left with RESERVED as its last write.

An edit of the device set also re-reads the row's status under its row lock before that
compare-and-swap, and either check alone closes this race: these tests stay green when one
of the two is removed and fail when both are. The compare-and-swap alone is pinned by
test_reservation_patch_hold.py (test_patch_route_answers_409_when_the_status_guard_loses).

Env contract and scoping are identical to test_reservation_status_cas_live_pg.py: every
test runs in a scratch schema of its own that already holds strangers' reservations
(issues #2245 and #819), owns a random user and random device ids, and compares every
other reservation before and after.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.schemas.reservation import ReservationUpdate
from app.services.reservation_service import (
    ReservationStatusChanged,
    cancel_reservation,
    update_reservation,
)
from herd_common.pg_live_suite import pg_live_target
from sqlalchemy import select

from tests._scratch_ledger import scratch_ledger

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


SVC = "app.services.reservation_service"
ACTIVE = ReservationStatus.ACTIVE
CANCELLED = ReservationStatus.CANCELLED

# Long enough that a task started inside a slow step provably lands inside it,
# short enough to keep the suite quick.
SLOW_SECONDS = 0.4


@pytest.fixture
async def ledger():
    async with scratch_ledger(PG_DSN, "patch_race") as made:
        yield made


@pytest.fixture
def session_factory(ledger):
    return ledger.sessions


@pytest.fixture
async def scope(session_factory):
    """Per-test ownership: a random user and device set.

    Yields an object carrying the ids, a `foreign_snapshot()` for the untouched-rows
    assertion, and `events()` scoped to this test's reservations.
    """

    class Scope:
        user_id = uuid.uuid4()
        device_ids = [uuid.uuid4(), uuid.uuid4()]
        started = datetime.now(timezone.utc)

        async def my_ids(self):
            async with session_factory() as s:
                return set(
                    (
                        await s.execute(
                            select(Reservation.id).where(Reservation.user_id == self.user_id)
                        )
                    )
                    .scalars()
                    .all()
                )

        async def foreign_snapshot(self):
            async with session_factory() as s:
                rows = await s.execute(
                    select(Reservation.id, Reservation.status).where(
                        Reservation.user_id != self.user_id
                    )
                )
                return {r.id: r.status for r in rows}

        async def events(self, subject=None):
            mine = {str(i) for i in await self.my_ids()}
            async with session_factory() as s:
                stmt = select(OutboxEvent).where(OutboxEvent.created_at >= self.started)
                if subject:
                    stmt = stmt.where(OutboxEvent.subject == subject)
                rows = (await s.execute(stmt)).scalars().all()
            return [r for r in rows if r.payload.get("reservation_id") in mine]

    sc = Scope()
    yield sc, await sc.foreign_snapshot()


def _device(device_id):
    return {
        "id": str(device_id),
        "name": f"live-{str(device_id)[:6]}",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
    }


class Inventory:
    """Fake inventory status write; `flipping` is set once a RESERVED write began.

    A call is recorded when its simulated write LANDS, after the RESERVED sleep,
    not when it starts (issue #1136). A cancel that releases the row's devices
    while the flip sleeps therefore lands BEFORE the RESERVED write. As inventory
    does (RES-HOLD-14), a write leaves out each device one with a higher number has
    listed, so the added device's last write is AVAILABLE only when the cancel's
    number is the higher one.
    """

    def __init__(self, flip_seconds=0.0):
        self.calls: list[tuple[list[str], str]] = []
        self.flipping = asyncio.Event()
        self.flip_seconds = flip_seconds
        self.newest: dict = {}

    async def __call__(self, ids, status, number):
        if status == "RESERVED":
            self.flipping.set()
            await asyncio.sleep(self.flip_seconds)
        taken = [i for i in ids if self.newest.get(i, 0) <= number]
        self.newest.update(dict.fromkeys(taken, number))
        self.calls.append(([str(i) for i in taken], status))
        return list(ids)

    def last_write_for(self, device_id):
        writes = [st for ids, st in self.calls if str(device_id) in ids]
        return writes[-1] if writes else None


async def _insert_active(session_factory, sc, device_ids):
    rid = uuid.uuid4()
    now = datetime.now(timezone.utc)
    async with session_factory() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=sc.user_id,
                device_ids=[str(d) for d in device_ids],
                topology_type=TopologyType.PHYSICAL,
                purpose="live pg patch",
                start_time=now - timedelta(minutes=5),
                end_time=now + timedelta(hours=1),
                status=ACTIVE,
            )
        )
        await s.commit()
    return rid


async def _status_of(session_factory, rid):
    async with session_factory() as s:
        return (
            await s.execute(select(Reservation.status).where(Reservation.id == rid))
        ).scalar_one()


async def _events_for(sc, rid, subject):
    return [e for e in await sc.events(subject) if e.payload["reservation_id"] == str(rid)]


async def _patch_versus_cancel(session_factory, sc, *, fetch_seconds, flip_seconds, cancel_on):
    """Run a PATCH-add and a cancel on one ACTIVE row as concurrent tasks.

    cancel_on is ("fetch", delay) to fire `delay` seconds after the PATCH's device
    fetch began, or ("flip", delay) to fire after its post-commit RESERVED write
    began. Returns (rid, held, added, patch outcome, cancel result, inventory).
    """
    held, added = uuid.uuid4(), uuid.uuid4()
    rid = await _insert_active(session_factory, sc, [held])
    inv = Inventory(flip_seconds=flip_seconds)
    fetching = asyncio.Event()

    async def slow_fetch(ids, token):
        fetching.set()
        await asyncio.sleep(fetch_seconds)
        return [_device(d) for d in ids]

    async def best_effort(ids):
        return [_device(d) for d in ids]

    async def do_patch():
        async with session_factory() as db:
            try:
                return await update_reservation(
                    db, rid, sc.user_id, ReservationUpdate(device_ids=[held, added]), token="t"
                )
            except ReservationStatusChanged as exc:
                return exc

    async def do_cancel():
        where, delay = cancel_on
        await (fetching if where == "fetch" else inv.flipping).wait()
        if delay:
            await asyncio.sleep(delay)
        async with session_factory() as db:
            return await cancel_reservation(db, rid, sc.user_id, "tok")

    svc = "app.services.reservation_service"
    with (
        patch(f"{svc}._fetch_devices", new=slow_fetch),
        patch(f"{svc}._fetch_devices_best_effort", new=best_effort),
        patch(f"{svc}._update_device_statuses", new=inv),
        patch(f"{svc}._archive_reservation_fork_best_effort", new=AsyncMock()),
        patch(f"{svc}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()),
    ):
        if cancel_on[0] == "flip":
            # The flip may never start if the cancel is meant to land after it; a
            # cancel waiting on it would hang, so release it when the PATCH ends.
            patch_task = asyncio.create_task(do_patch())
            patch_task.add_done_callback(lambda _t: inv.flipping.set())
            patched, cancelled = await asyncio.gather(patch_task, do_cancel())
        else:
            patched, cancelled = await asyncio.gather(do_patch(), do_cancel())
    return rid, held, added, patched, cancelled, inv


async def test_cancel_during_the_patch_checks_keeps_nothing_of_the_patch(session_factory, scope):
    sc, foreign_before = scope
    rid, held, added, patched, cancelled, inv = await _patch_versus_cancel(
        session_factory, sc, fetch_seconds=SLOW_SECONDS, flip_seconds=0, cancel_on=("fetch", 0)
    )
    assert isinstance(patched, ReservationStatusChanged)
    assert str(patched) == (
        "Reservation changed status during the update (ACTIVE to CANCELLED); nothing was changed"
    )
    assert cancelled.status == CANCELLED
    assert await _status_of(session_factory, rid) == CANCELLED
    async with session_factory() as s:
        row = (await s.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()
    assert [str(d) for d in row.device_ids] == [str(held)]
    assert await _events_for(sc, rid, "herd.reservations.updated") == []
    assert len(await _events_for(sc, rid, "herd.reservations.cancelled")) == 1
    assert inv.last_write_for(added) is None
    assert inv.calls == [([str(held)], "AVAILABLE")]
    assert await sc.foreign_snapshot() == foreign_before


async def test_cancel_during_the_post_commit_flip_leaves_the_added_device_released(
    session_factory, scope
):
    sc, foreign_before = scope
    rid, held, added, patched, cancelled, inv = await _patch_versus_cancel(
        session_factory, sc, fetch_seconds=0, flip_seconds=SLOW_SECONDS, cancel_on=("flip", 0)
    )
    assert isinstance(patched, Reservation)
    assert cancelled.status == CANCELLED
    assert await _status_of(session_factory, rid) == CANCELLED
    assert len(await _events_for(sc, rid, "herd.reservations.updated")) == 1
    assert len(await _events_for(sc, rid, "herd.reservations.cancelled")) == 1
    # The flip landed after the cancel's release, and left the device out as the older write.
    assert inv.calls[-1] == ([], "RESERVED")
    assert inv.last_write_for(added) == "AVAILABLE"
    assert inv.last_write_for(held) == "AVAILABLE"
    assert await sc.foreign_snapshot() == foreign_before


async def test_patch_versus_cancel_jittered_around_the_patch_commit(session_factory, scope):
    """Fire the cancel at offsets straddling the PATCH's commit so the row lock is contended.

    The first offset makes the PATCH lose and the last fires well after the PATCH
    returned, so both branches run on every pass (issue #1136); the jittered ones
    between them contend for the row lock and land inside the post-commit flip.
    """
    sc, foreign_before = scope
    rng = random.Random(994)
    offsets = (
        [0.0]
        + [rng.uniform(SLOW_SECONDS - 0.05, SLOW_SECONDS + 0.05) for _ in range(7)]
        + [SLOW_SECONDS + 0.5]
    )
    outcomes = set()
    for offset in offsets:
        rid, held, added, patched, cancelled, inv = await _patch_versus_cancel(
            session_factory,
            sc,
            fetch_seconds=SLOW_SECONDS,
            flip_seconds=0.05,
            cancel_on=("fetch", offset),
        )
        assert cancelled.status == CANCELLED
        assert await _status_of(session_factory, rid) == CANCELLED, f"offset {offset}"
        assert len(await _events_for(sc, rid, "herd.reservations.cancelled")) == 1
        updated = await _events_for(sc, rid, "herd.reservations.updated")
        if isinstance(patched, ReservationStatusChanged):
            outcomes.add("patch_lost")
            assert updated == []
            assert inv.last_write_for(added) is None
        else:
            outcomes.add("patch_won")
            assert len(updated) == 1
            assert inv.last_write_for(added) == "AVAILABLE", f"offset {offset}"
        assert inv.last_write_for(held) == "AVAILABLE"
    assert outcomes == {"patch_lost", "patch_won"}
    assert await sc.foreign_snapshot() == foreign_before
