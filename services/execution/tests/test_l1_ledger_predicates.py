"""Every L1 ledger read and write touches only the row its key names (the used-ledger rule).

An L1 row is keyed by (reservation, switch, canonical port pair). Each reader and
writer here is run against a ledger that holds, beside the row it means (or in place
of it), one row per key column that differs from the request in exactly that column:
another reservation, another switch, another first port, another second port, and
where a status decides, the same key in another status. The answer and every
neighbor row are then checked: a neighbor is never answered, reused, parked,
superseded, or written.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.services.l1_assignment_service import (
    FROZEN_BUILD_PENDING_RELEASE,
    active_assignments_for_reservation,
    due_failed_rows,
    failed_assignments_for_reservation,
    freeze_reservation_wiring,
    get_wiring_state,
    is_pair_active,
    pair_needs_release,
    record_l1_connect,
    record_l1_failed,
    release_l1_connection,
    supersede_release_if_reclaimed,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._migration_module import load_migration

compute_backfill_assignments = load_migration(
    "0014_l1_connection_assignments"
).compute_backfill_assignments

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
CA, CB = "1/1", "1/2"  # the requested pair, canonical
CA_2, CB_2 = "1/0", "1/3"  # a first port and a second port that differ, still canonical
PHYS = uuid.uuid4()
PHYS_2 = uuid.uuid4()

# One neighbor per key column, each differing from (RES, SW, CA, CB) in that column only.
NEIGHBOR_KEYS = {
    "other-reservation": (RES_2, SW, CA, CB),
    "other-switch": (RES, SW_2, CA, CB),
    "other-port-a": (RES, SW, CA_2, CB),
    "other-port-b": (RES, SW, CA, CB_2),
}


async def _seed(key, status, *, intended=None, attempts=0, phys=None, last_error=None, at=None):
    res, sw, a, b = key
    async with TestSessionLocal() as s:
        row = L1ConnectionAssignment(
            reservation_id=res,
            switch_device_id=sw,
            port_a=a,
            port_b=b,
            status=status,
            intended=intended or ("RELEASED" if status == "RELEASED" else "ACTIVE"),
            attempts=attempts,
            physical_connection_id=phys,
            last_error=last_error,
        )
        if at is not None:
            row.created_at = at
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _seed_neighbors(status, names=tuple(NEIGHBOR_KEYS), **kwargs):
    return {name: await _seed(NEIGHBOR_KEYS[name], status, **kwargs) for name in names}


async def _snapshot(ids):
    async with TestSessionLocal() as s:
        out = {}
        for name, row_id in ids.items():
            r = await s.get(L1ConnectionAssignment, row_id)
            out[name] = (r.status, r.intended, r.attempts, r.last_error, r.physical_connection_id)
        return out


async def _drop(row_id):
    """Remove a row (the other reservation's ACTIVE neighbor shares the key's ACTIVE
    unique slot, so it goes before the key's own ACTIVE row is seeded)."""
    async with TestSessionLocal() as s:
        await s.delete(await s.get(L1ConnectionAssignment, row_id))
        await s.commit()


async def _all_rows():
    async with TestSessionLocal() as s:
        return (await s.execute(select(L1ConnectionAssignment))).scalars().all()


async def _rows_of_key(key):
    res, sw, a, b = key
    return [
        r
        for r in await _all_rows()
        if (r.reservation_id, r.switch_device_id, r.port_a, r.port_b) == (res, sw, a, b)
    ]


KEY = (RES, SW, CA, CB)


# --- the readers ----------------------------------------------------------------


@pytest.mark.parametrize("order", ["as-given", "reversed"])
async def test_is_pair_active_answers_only_for_its_own_active_row(order):
    neighbors = await _seed_neighbors("ACTIVE")
    a, b = (CA, CB) if order == "as-given" else (CB, CA)
    async with TestSessionLocal() as s:
        assert await is_pair_active(s, RES, SW, a, b) is False
    await _drop(neighbors["other-reservation"])
    await _seed(KEY, "ACTIVE")
    async with TestSessionLocal() as s:
        assert await is_pair_active(s, RES, SW, a, b) is True


async def test_pair_needs_release_answers_only_for_its_own_live_row():
    neighbors = await _seed_neighbors("ACTIVE")
    async with TestSessionLocal() as s:
        assert await pair_needs_release(s, RES, SW, CA, CB) is False
    await _drop(neighbors["other-reservation"])
    await _seed(KEY, "ACTIVE")
    async with TestSessionLocal() as s:
        assert await pair_needs_release(s, RES, SW, CA, CB) is True


async def test_active_assignments_for_a_reservation_list_only_its_own():
    neighbors = await _seed_neighbors("ACTIVE")
    async with TestSessionLocal() as s:
        listed = {r.id for r in await active_assignments_for_reservation(s, RES)}
    assert listed == {
        neighbors["other-switch"],
        neighbors["other-port-a"],
        neighbors["other-port-b"],
    }


# --- record_l1_connect ------------------------------------------------------------


async def test_a_connect_supersedes_no_active_row_of_another_key():
    """The ACTIVE lookup that decides supersession matches switch and both ports:
    an ACTIVE row on another switch or another port is left ACTIVE."""
    neighbors = await _seed_neighbors("ACTIVE", ("other-switch", "other-port-a", "other-port-b"))
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l1_connect(s, RES, SW, CB, CA)
    assert row.id not in neighbors.values()
    assert (row.status, row.port_a, row.port_b) == ("ACTIVE", CA, CB)
    assert await _snapshot(neighbors) == before


async def test_a_connect_reuses_only_its_own_failed_row():
    """With no FAILED row of its own key, a connect inserts a new row and reuses no
    FAILED row of another key, nor a RELEASED row of its own key."""
    neighbors = await _seed_neighbors("FAILED")
    neighbors["released-same-key"] = await _seed(KEY, "RELEASED")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l1_connect(s, RES, SW, CA, CB)
    assert row.id not in neighbors.values()
    assert row.status == "ACTIVE"
    assert await _snapshot(neighbors) == before
    mine = await _rows_of_key(KEY)
    assert sorted(r.status for r in mine) == ["ACTIVE", "RELEASED"]


async def test_a_connect_on_a_frozen_reservation_parks_only_its_own_key():
    """A build that lands after the freeze is parked FAILED intended RELEASED with no
    attempt, on a new row: no live row of another key and no RELEASED row of its
    own key is turned into the park."""
    neighbors = await _seed_neighbors("FAILED")
    neighbors["released-same-key"] = await _seed(KEY, "RELEASED")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    async with TestSessionLocal() as s:
        row = await record_l1_connect(s, RES, SW, CA, CB)
    assert row.id not in neighbors.values()
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "FAILED",
        "RELEASED",
        0,
        FROZEN_BUILD_PENDING_RELEASE,
    )
    assert row.created_at is not None
    assert await _snapshot(neighbors) == before


# --- record_l1_failed by key ------------------------------------------------------


async def test_a_failure_by_key_writes_only_its_own_row():
    neighbors = await _seed_neighbors("FAILED", attempts=2, last_error="old")
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l1_failed(
            s, RES, SW, CB, CA, 3, "disconnect failed", PHYS, intended="RELEASED"
        )
    assert row.id not in neighbors.values()
    assert (row.status, row.intended, row.attempts, row.last_error) == (
        "FAILED",
        "RELEASED",
        3,
        "disconnect failed",
    )
    assert row.physical_connection_id == PHYS
    assert await _snapshot(neighbors) == before


@pytest.mark.parametrize(
    ("stored_phys", "expected_phys"), [(None, PHYS), (PHYS_2, PHYS_2)], ids=["unset", "set"]
)
async def test_a_repeat_failure_by_key_accumulates_and_fills_only_an_unset_connection(
    stored_phys, expected_phys
):
    await _seed(KEY, "FAILED", intended="RELEASED", attempts=2, phys=stored_phys)
    async with TestSessionLocal() as s:
        row = await record_l1_failed(
            s, RES, SW, CA, CB, 3, "disconnect failed", PHYS, intended="RELEASED"
        )
    assert (row.attempts, row.physical_connection_id) == (5, expected_phys)


# --- record_l1_failed by row identity ---------------------------------------------


@pytest.mark.parametrize("intended", ["ACTIVE", "RELEASED"])
async def test_a_failure_by_row_identity_never_writes_a_row_in_another_status(intended):
    """The write expects the row FAILED: a row that moved on to RELEASED is left as
    it is, in either direction."""
    released = await _seed(KEY, "RELEASED")
    before = await _snapshot({"row": released})
    async with TestSessionLocal() as s:
        answer = await record_l1_failed(
            s, RES, SW, CA, CB, 3, "failed", intended=intended, row_id=released
        )
    assert answer is None
    assert await _snapshot({"row": released}) == before
    assert len(await _all_rows()) == 1


@pytest.mark.parametrize(
    ("stored_phys", "expected_phys"), [(None, PHYS), (PHYS_2, PHYS_2)], ids=["unset", "set"]
)
async def test_a_failure_by_row_identity_fills_only_its_own_unset_connection(
    stored_phys, expected_phys
):
    target = await _seed(KEY, "FAILED", attempts=1, phys=stored_phys)
    neighbors = await _seed_neighbors("FAILED", attempts=1)
    before = await _snapshot(neighbors)
    async with TestSessionLocal() as s:
        row = await record_l1_failed(
            s, RES, SW, CA, CB, 3, "connect failed", PHYS, intended="ACTIVE", row_id=target
        )
    assert row.id == target
    assert (row.status, row.attempts, row.physical_connection_id) == ("FAILED", 4, expected_phys)
    assert await _snapshot(neighbors) == before


# --- supersede_release_if_reclaimed -----------------------------------------------


async def _release_row():
    row_id = await _seed(KEY, "FAILED", intended="RELEASED")
    async with TestSessionLocal() as s:
        return await s.get(L1ConnectionAssignment, row_id)


@pytest.mark.parametrize(
    ("holder", "reclaimed"),
    [
        ((RES_2, SW_2, CA, CB, "ACTIVE"), False),
        ((RES_2, SW, CA, CB, "FAILED"), False),
        ((RES_2, SW, CA_2, CB_2, "ACTIVE"), False),
        ((RES, SW, CA, "1/9", "ACTIVE"), False),
        ((RES_2, SW, CA, "1/9", "ACTIVE"), True),
        ((RES_2, SW, "1/0", CB, "ACTIVE"), True),
        ((RES_2, SW, "1/0", CA, "ACTIVE"), True),
    ],
    ids=[
        "another-switch",
        "not-active",
        "disjoint-ports",
        "same-reservation",
        "shares-first-port-as-first",
        "shares-second-port-as-second",
        "shares-first-port-as-second",
    ],
)
async def test_a_release_is_superseded_only_by_another_reservations_active_row_on_a_shared_port(
    holder, reclaimed
):
    row = await _release_row()
    res, sw, a, b, status = holder
    await _seed((res, sw, a, b), status)
    async with TestSessionLocal() as s:
        answer = await supersede_release_if_reclaimed(s, row)
    assert answer is reclaimed
    [mine] = await _rows_of_key(KEY)
    assert mine.status == ("RELEASED" if reclaimed else "FAILED")


async def test_a_connect_records_the_physical_connection_it_was_given():
    async with TestSessionLocal() as s:
        row = await record_l1_connect(s, RES, SW, CA, CB, PHYS)
    async with TestSessionLocal() as s:
        stored = await s.get(L1ConnectionAssignment, row.id)
    assert stored.physical_connection_id == PHYS


async def test_a_release_releases_only_its_own_row():
    neighbors = await _seed_neighbors("FAILED", intended="RELEASED")
    before = await _snapshot(neighbors)
    own = await _seed(KEY, "FAILED", intended="RELEASED")
    async with TestSessionLocal() as s:
        row = await release_l1_connection(s, RES, SW, CB, CA)
    assert row.id == own and row.status == "RELEASED"
    assert await _snapshot(neighbors) == before


async def test_freezing_an_already_recorded_reservation_answers_its_state_row():
    async with TestSessionLocal() as s:
        await freeze_reservation_wiring(s, RES)
    async with TestSessionLocal() as s:
        frozen_at = (await get_wiring_state(s, RES)).frozen_at
    async with TestSessionLocal() as s:
        again = await freeze_reservation_wiring(s, RES)
    assert again is not None and again.reservation_id == RES and again.frozen is True
    async with TestSessionLocal() as s:
        assert (await get_wiring_state(s, RES)).frozen_at == frozen_at


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def test_failed_rows_are_listed_and_picked_oldest_first():
    """Both the reservation's failed listing and the retry channel's due pick are in
    creation order, whatever order the rows were written in."""
    late = await _seed(KEY, "FAILED", last_error="boom", at=T0 + timedelta(minutes=2))
    early = await _seed(NEIGHBOR_KEYS["other-switch"], "FAILED", last_error="boom", at=T0)
    middle = await _seed(
        NEIGHBOR_KEYS["other-port-a"], "FAILED", last_error="boom", at=T0 + timedelta(minutes=1)
    )
    async with TestSessionLocal() as s:
        listed = [r.id for r in await failed_assignments_for_reservation(s, RES)]
        due = [r.id for r in await due_failed_rows(s, 2, 5, now=T0 + timedelta(hours=1))]
    assert listed == [early, middle, late]
    assert due == [early, middle]


def _run(action, created, reservation=RES, a=CA, b=CB):
    return {
        "status": "SUCCESS",
        "action": action,
        "device_id": SW,
        "port_a": a,
        "port_b": b,
        "created_at": created,
        "reservation_id": reservation,
    }


@pytest.mark.parametrize("order", ["oldest-first", "newest-first"])
async def test_the_backfill_keeps_the_latest_disconnect_whatever_the_run_order(order):
    """A connect between two disconnects is not live: the later disconnect wins,
    read from the runs in either order."""
    runs = [
        _run("disconnect_ports", T0),
        _run("disconnect_ports", T0 + timedelta(minutes=2)),
    ]
    if order == "newest-first":
        runs.reverse()
    runs.append(_run("connect_ports", T0 + timedelta(minutes=1)))
    assert compute_backfill_assignments(runs) == []


async def test_the_backfill_breaks_a_timestamp_tie_strictly():
    """Two connects at the same instant: the first read wins. A disconnect at the
    same instant as the connect leaves the pair not live."""
    tie = [
        _run("connect_ports", T0, reservation=RES),
        _run("connect_ports", T0, reservation=RES_2),
    ]
    assert compute_backfill_assignments(tie) == [
        {"reservation_id": RES, "switch_device_id": SW, "port_a": CA, "port_b": CB}
    ]
    assert compute_backfill_assignments([*tie, _run("disconnect_ports", T0)]) == []
