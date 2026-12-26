"""Every L2 membership read and write touches only the row its key names (the used-ledger rule).

A membership row is keyed by (reservation, switch, port). Each reader and writer
here runs against a ledger holding, beside the row it means (or in place of it), one
row per key column that differs from the request in exactly that column, and where
a status decides, the same key in another status. The answer and every neighbor are
checked. The migration backfill that rebuilds memberships from run history is pinned
on the order of its runs and on ties.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.vlan_assignment import VlanAssignment
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_LOST_ALLOCATION_RELEASED,
    JOIN_UNDO_PENDING_REMOVAL,
    active_memberships_for_reservation,
    all_memberships_for_reservation,
    due_failed_l2_rows,
    failed_memberships_for_reservation,
    is_membership_active,
    membership_needs_remove,
    membership_owes_undo,
    port_holds_number_live,
    record_l2_failed,
    record_l2_membership_active,
    release_l2_membership,
    settle_undone_join,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._ledger_live_key_index import drop_live_key_indexes
from tests._migration_module import load_migration

compute_backfill_l2_memberships = load_migration(
    "0019_backfill_l2_port_assignments"
).compute_backfill_l2_memberships

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


RES = uuid.uuid4()
RES_2 = uuid.uuid4()
SW = uuid.uuid4()
SW_2 = uuid.uuid4()
PORT, PORT_2 = "0/0/1", "0/0/2"
KEY = (RES, SW, PORT)
NEIGHBOR_KEYS = {
    "other-reservation": (RES_2, SW, PORT),
    "other-switch": (RES, SW_2, PORT),
    "other-port": (RES, SW, PORT_2),
}
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _alloc(reservation=RES, vlan_id=100, status="ACTIVE"):
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=reservation,
            fabric_id=uuid.uuid4(),
            vlan_id=vlan_id,
            switch_device_ids=[str(SW), str(SW_2)],
            defined_switch_ids=[str(SW), str(SW_2)],
            status=status,
        )
        s.add(va)
        await s.commit()
        await s.refresh(va)
        return va.id


async def _seed(key, status, va, *, intended=None, attempts=0, last_error=None, at=None):
    res, sw, port = key
    async with TestSessionLocal() as s:
        row = L2PortAssignment(
            reservation_id=res,
            vlan_assignment_id=va,
            switch_device_id=sw,
            port=port,
            status=status,
            intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
            attempts=attempts,
            last_error=last_error,
        )
        if at is not None:
            row.created_at = at
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_neighbors(status, va, **kwargs):
    return {name: await _seed(key, status, va, **kwargs) for name, key in NEIGHBOR_KEYS.items()}


async def _snapshot(ids):
    async with TestSessionLocal() as s:
        out = {}
        for name, row_id in ids.items():
            r = await s.get(L2PortAssignment, row_id)
            out[name] = (r.status, r.intended, r.attempts, r.last_error, r.vlan_assignment_id)
        return out


OWED = {"intended": "RELEASED", "last_error": JOIN_UNDO_PENDING_REMOVAL}


# --- readers ------------------------------------------------------------------------


async def test_a_membership_owes_an_undo_only_by_its_own_row():
    va = await _alloc()
    await _seed_neighbors("FAILED", va, **OWED)
    async with TestSessionLocal() as s:
        assert await membership_owes_undo(s, RES, SW, PORT) is False
    await _seed(KEY, "FAILED", va, **OWED)
    async with TestSessionLocal() as s:
        assert await membership_owes_undo(s, RES, SW, PORT) is True


async def test_a_port_holds_a_number_live_only_on_its_own_switch():
    va = await _alloc(vlan_id=100)
    await _seed((RES_2, SW_2, PORT), "ACTIVE", va)
    async with TestSessionLocal() as s:
        assert await port_holds_number_live(s, SW, PORT, 100) is False
    await _seed((RES_2, SW, PORT), "ACTIVE", va)
    async with TestSessionLocal() as s:
        assert await port_holds_number_live(s, SW, PORT, 100) is True


@pytest.mark.parametrize("check", ["is-active", "needs-remove"])
async def test_the_membership_gates_answer_only_for_their_own_row(check):
    va = await _alloc()
    reader = is_membership_active if check == "is-active" else membership_needs_remove
    neighbors = await _seed_neighbors("ACTIVE", va)
    async with TestSessionLocal() as s:
        assert await reader(s, RES, SW, PORT) is False
    async with TestSessionLocal() as s:
        await s.delete(await s.get(L2PortAssignment, neighbors["other-reservation"]))
        await s.commit()
    await _seed(KEY, "ACTIVE", va)
    async with TestSessionLocal() as s:
        assert await reader(s, RES, SW, PORT) is True


async def test_the_reservation_listings_hold_only_its_rows_in_creation_order():
    va = await _alloc()
    late = await _seed(
        (RES, SW, PORT), "FAILED", va, last_error="boom", at=T0 + timedelta(minutes=2)
    )
    early = await _seed((RES, SW_2, PORT), "FAILED", va, last_error="boom", at=T0)
    active = await _seed((RES, SW, PORT_2), "ACTIVE", va, at=T0 + timedelta(minutes=1))
    oldest = await _seed(
        (RES_2, SW, PORT), "FAILED", va, last_error="boom", at=T0 - timedelta(minutes=1)
    )
    await _seed((RES_2, SW_2, PORT_2), "ACTIVE", va, at=T0 - timedelta(minutes=1))
    async with TestSessionLocal() as s:
        every = [r.id for r in await all_memberships_for_reservation(s, RES)]
        failed = [r.id for r in await failed_memberships_for_reservation(s, RES)]
        active_rows = [r.id for r in await active_memberships_for_reservation(s, RES)]
        due = [r.id for r in await due_failed_l2_rows(s, 2, 5, now=T0 + timedelta(hours=1))]
    assert every == [early, active, late]
    assert failed == [early, late]
    assert active_rows == [active]
    assert due == [oldest, early]


# --- writers ------------------------------------------------------------------------


async def test_settling_an_undone_join_settles_only_its_own_row():
    va = await _alloc()
    neighbors = await _seed_neighbors("FAILED", va, **OWED)
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        assert await settle_undone_join(s, RES, SW, PORT, vlan_assignment_id=va) is False
    assert await _snapshot(neighbors) == before
    own = await _seed(KEY, "FAILED", va, **OWED, attempts=2)
    async with TestSessionLocal() as s:
        assert await settle_undone_join(s, RES, SW, PORT, vlan_assignment_id=va) is True
    async with TestSessionLocal() as s:
        row = await s.get(L2PortAssignment, own)
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "FAILED",
        "ACTIVE",
        0,
        JOIN_LOST_ALLOCATION_RELEASED,
    )
    assert await _snapshot(neighbors) == before


async def test_settling_refuses_two_owing_rows_and_leaves_nothing_for_the_next_commit():
    """Two FAILED rows of one key both owing the undo, so the UPDATE matches 2. The
    function refuses (its rowcount is not 1) and promises nothing written and the
    session rolled back: the caller's next commit on the same session
    (release_l2_membership in the removal path) must not write the refused UPDATE.
    Since #2029 the one-live-row index refuses such a key, so it is seeded below the
    guard (tests/_ledger_live_key_index.py), the ledger as it stood before #2029."""
    await drop_live_key_indexes(test_engine)
    va = await _alloc()
    owing = {
        "first": await _seed(KEY, "FAILED", va, **OWED, attempts=2),
        "second": await _seed(KEY, "FAILED", va, **OWED, attempts=3),
    }
    before = await _snapshot(owing)
    async with TestSessionLocal() as s:
        assert await settle_undone_join(s, RES, SW, PORT, vlan_assignment_id=va) is False
        await s.commit()
    assert await _snapshot(owing) == before


async def test_a_release_releases_only_its_own_row():
    va = await _alloc()
    neighbors = await _seed_neighbors("FAILED", va, intended="RELEASED")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        assert await release_l2_membership(s, RES, SW, PORT) is None
    own = await _seed(KEY, "FAILED", va, intended="RELEASED")
    async with TestSessionLocal() as s:
        row = await release_l2_membership(s, RES, SW, PORT)
    assert row.id == own and row.status == "RELEASED"
    assert await _snapshot(neighbors) == before


async def test_a_join_reuses_only_its_own_failed_row():
    va = await _alloc()
    neighbors = await _seed_neighbors("FAILED", va, last_error="boom")
    neighbors["released"] = await _seed(KEY, "RELEASED", va)
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l2_membership_active(s, RES, va, SW, PORT)
    assert row.id not in neighbors.values()
    assert (row.status, row.intended) == ("ACTIVE", "ACTIVE")
    assert await _snapshot(neighbors) == before


async def test_a_join_supersedes_only_a_frozen_reservations_active_row_on_its_port():
    """A frozen reservation's ACTIVE row on the same switch and port is parked as a
    stale join; its rows on another port, and its rows that are not ACTIVE, are not.
    The row that is not ACTIVE sits on another allocation of that reservation: since
    #2029 a second live row on the stale row's own allocation is refused."""
    va = await _alloc()
    va_2 = await _alloc(reservation=RES_2, vlan_id=200)
    va_3 = await _alloc(reservation=RES_2, vlan_id=300)
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=RES_2, frozen=True, frozen_at=T0))
        await s.commit()
    untouched = {
        "other-port": await _seed((RES_2, SW, PORT_2), "ACTIVE", va_2),
        "not-active": await _seed(
            (RES_2, SW, PORT), "FAILED", va_3, intended="RELEASED", attempts=2, last_error="x"
        ),
    }
    before = await _snapshot(untouched)
    stale = await _seed((RES_2, SW, PORT), "ACTIVE", va_2)
    async with TestSessionLocal() as s:
        row = await record_l2_membership_active(s, RES, va, SW, PORT)
    assert row.status == "ACTIVE"
    assert await _snapshot(untouched) == before
    async with TestSessionLocal() as s:
        parked = await s.get(L2PortAssignment, stale)
    assert (parked.status, parked.intended) == ("FAILED", "RELEASED")


async def test_a_join_over_its_own_failed_row_settles_only_that_row_active():
    va = await _alloc()
    neighbors = await _seed_neighbors("FAILED", va, intended="RELEASED", last_error="boom")
    before = await _snapshot(neighbors)
    own = await _seed(KEY, "FAILED", va, intended="RELEASED", attempts=2, last_error="boom")
    async with TestSessionLocal() as s:
        row = await record_l2_membership_active(s, RES, va, SW, PORT)
    assert row.id == own
    async with TestSessionLocal() as s:
        stored = await s.get(L2PortAssignment, own)
    assert (stored.status, stored.intended, stored.last_error) == ("ACTIVE", "ACTIVE", None)
    assert await _snapshot(neighbors) == before


async def test_a_join_on_a_frozen_reservation_answers_its_park():
    va = await _alloc()
    async with TestSessionLocal() as s:
        s.add(ReservationWiringState(reservation_id=RES, frozen=True, frozen_at=T0))
        await s.commit()
    async with TestSessionLocal() as s:
        row = await record_l2_membership_active(s, RES, va, SW, PORT)
    assert row is not None
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "FAILED",
        "RELEASED",
        0,
        FROZEN_JOIN_PENDING_REMOVAL,
    )


async def test_a_failure_by_row_identity_writes_only_that_row():
    va = await _alloc()
    target = await _seed(KEY, "FAILED", va, intended="RELEASED", attempts=1, last_error="old")
    neighbors = await _seed_neighbors(
        "FAILED", va, intended="RELEASED", attempts=1, last_error="old"
    )
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l2_failed(
            s, RES, va, SW, PORT, 3, "remove failed", intended="RELEASED", row_id=target
        )
    assert row is not None and row.id == target
    assert (row.attempts, row.last_error) == (4, "remove failed")
    assert await _snapshot(neighbors) == before


# --- the backfill -------------------------------------------------------------------


def _run(action, created, port=PORT):
    return {
        "status": "SUCCESS",
        "action": action,
        "reservation_id": RES,
        "device_id": SW,
        "port_a": port,
        "created_at": created,
    }


ALLOC = {"status": "ACTIVE", "reservation_id": RES, "id": "va-1", "switch_device_ids": [SW]}
LIVE = [{"reservation_id": RES, "vlan_assignment_id": "va-1", "switch_device_id": SW, "port": PORT}]


async def test_the_backfill_keeps_a_join_with_no_removal():
    assert compute_backfill_l2_memberships([_run("add_to_vlan", T0)], [ALLOC]) == LIVE


@pytest.mark.parametrize("order", ["oldest-first", "newest-first"])
async def test_the_backfill_keeps_a_join_made_after_its_latest_removal(order):
    adds = [_run("add_to_vlan", T0), _run("add_to_vlan", T0 + timedelta(minutes=2))]
    if order == "newest-first":
        adds.reverse()
    runs = [*adds, _run("remove_from_vlan", T0 + timedelta(minutes=1))]
    assert compute_backfill_l2_memberships(runs, [ALLOC]) == LIVE


@pytest.mark.parametrize("order", ["oldest-first", "newest-first"])
async def test_the_backfill_drops_a_join_removed_after_it(order):
    removes = [_run("remove_from_vlan", T0), _run("remove_from_vlan", T0 + timedelta(minutes=2))]
    if order == "newest-first":
        removes.reverse()
    runs = [*removes, _run("add_to_vlan", T0 + timedelta(minutes=1))]
    assert compute_backfill_l2_memberships(runs, [ALLOC]) == []


async def test_the_backfill_drops_a_join_removed_at_the_same_instant():
    runs = [_run("add_to_vlan", T0), _run("remove_from_vlan", T0)]
    assert compute_backfill_l2_memberships(runs, [ALLOC]) == []
