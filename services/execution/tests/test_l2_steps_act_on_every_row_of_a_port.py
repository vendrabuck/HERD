"""Every L2 step acts on each live row of a port, not on the port as if it had one row
(WIRE-L2-2, WIRE-L2-8, WIRE-TEARDOWN-6).

The staged sequences are those of _port_rows_stage.py, which the live-Postgres suite runs
too; the tests below them take one step each.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.services import l2_membership_service as l2
from app.services.l2_membership_service import (
    active_memberships_for_reservation,
    pending_joins_beside_an_active_row,
    settle_pending_join_beside_an_active_row,
)
from app.services.nats_consumer import WIRING_PACKAGE_UNLOADABLE_PREFIX, _apply_l2_memberships
from app.services.wiring.upstream import TransientUpstreamError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P3
from tests._ledger_live_key_index import drop_live_key_indexes
from tests._moved_join_stage import ACTIVE, OWED, PENDING
from tests._port_rows_stage import (
    ORDERS,
    SEQUENCES,
    T0,
    PortRowsStage,
    the_two_allocations_hold_one_number,
)
from tests._upstream_stub import StubUpstreamReader

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)
VLAN = 921
NIL = uuid.UUID(int=0)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def stage() -> PortRowsStage:
    return PortRowsStage(TestSessionLocal, VLAN)


@pytest.mark.parametrize("sequence", list(SEQUENCES))
async def test_each_row_of_a_port_is_settled_on_its_own_allocation(stage, sequence):
    await SEQUENCES[sequence](stage)


# --- a save and the port's ACTIVE rows (WIRE-L2-2) ---


@pytest.mark.parametrize("order", ORDERS)
async def test_a_save_that_keeps_the_port_changes_neither_of_its_active_rows(stage, order):
    """A limit by decision (section 13): both rows, and both numbers, stay."""
    rows = await stage.two_rows(ACTIVE, ACTIVE, order)
    before = [await stage.columns(r) for r in rows]
    await stage.save(P1, stage.far)
    assert stage.port_calls() == []
    assert [await stage.columns(r) for r in rows] == before


async def test_two_active_rows_of_one_number_are_each_removed():
    """The two allocations may hold one number. Each row's removal is driven all the same,
    the second a repeat of the first, and both rows end RELEASED."""
    stage = PortRowsStage(TestSessionLocal, VLAN, VLAN)
    rows = await stage.two_rows(ACTIVE, ACTIVE, "n0_first")
    await stage.save(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", VLAN)] * 2
    assert [(await stage.row(r))[0] for r in rows] == ["RELEASED", "RELEASED"]


@pytest.mark.parametrize("undrivable", ["login", "package"])
async def test_a_switch_that_cannot_be_driven_owes_both_removals_each_on_its_row(stage, undrivable):
    n0_row, n1_row = await stage.two_rows(ACTIVE, ACTIVE, "n0_first")
    if undrivable == "login":
        stage.refuse = {(stage.s1, "login")}
    else:
        stage.broken = {stage.s1}
    await stage.save(stage.far)
    assert stage.port_calls() == []
    assert await stage.row(n0_row) == ("FAILED", "RELEASED", stage.n0)
    assert await stage.row(n1_row) == ("FAILED", "RELEASED", stage.n1)


async def test_a_dropped_port_s_pending_join_is_settled_in_the_same_save(stage):
    """A pending join beside the ACTIVE row of the other allocation, at the attempts cap so
    that no tick drives it: the save that drops the port removes it from both numbers."""
    rows = await stage.two_rows(
        ACTIVE, PENDING, "n0_first", attempts=settings.wiring_retry_max_attempts
    )
    await stage.save(stage.far)
    assert stage.port_calls() == [
        ("remove_from_vlan", stage.older_vlan),
        ("remove_from_vlan", stage.vlan),
    ]
    assert [(await stage.row(r))[0] for r in rows] == ["RELEASED", "RELEASED"]
    await stage.check(held=False)


async def test_a_dropped_port_s_pending_join_with_no_number_is_released_undriven(stage):
    rows = await stage.two_rows(ACTIVE, PENDING, "n0_first", vlan_assignment_id=NIL)
    await stage.save(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.older_vlan)]
    assert [(await stage.row(r))[0] for r in rows] == ["RELEASED", "RELEASED"]


async def test_a_dropped_port_s_pinned_pending_join_is_left_as_it_is(stage):
    """WIRE-STALE-1's rule for a pinned reason, unchanged beside an ACTIVE row."""
    pinned = f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError"
    n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first", last_error=pinned)
    before = await stage.columns(n1_row)
    await stage.save(stage.far)
    assert (await stage.row(n0_row))[0] == "RELEASED"
    assert await stage.columns(n1_row) == before


async def test_active_rows_are_read_oldest_first_whatever_order_they_were_written_in(stage):
    await stage.seed_n1()
    late = await stage.seed_row(P3, created_at=T0 + timedelta(minutes=2))
    tied = [await stage.seed_row(f"0/1/{i}", created_at=T0) for i in range(6)]
    async with TestSessionLocal() as s:
        rows = await active_memberships_for_reservation(s, stage.a)
    assert [r.id for r in rows] == [*sorted(tied), late]


# --- a pending join beside an ACTIVE row of its port (WIRE-L2-8) ---


@pytest.mark.parametrize("by", ["tick", "save"])
async def test_a_pending_join_whose_number_the_port_holds_is_released_with_its_allocation(by):
    await the_two_allocations_hold_one_number(PortRowsStage(TestSessionLocal, VLAN, VLAN), by)


@pytest.mark.parametrize("order", ORDERS)
async def test_a_join_that_lands_in_the_pass_settles_a_twin_of_one_number(order):
    """Two pending joins whose allocations hold one number: the one the tick joins keeps
    the number, and the gate releases the other and its allocation with no removal."""
    stage = PortRowsStage(TestSessionLocal, VLAN, VLAN)
    n0_row, n1_row = await stage.two_rows(PENDING, PENDING, order)
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("add_to_vlan", VLAN)]
    joined, other = (n0_row, n1_row) if order == "n0_first" else (n1_row, n0_row)
    assert (await stage.row(joined))[:2] == ACTIVE
    assert (await stage.row(other))[0] == "RELEASED"
    # N0 keeps its member P2, so only N1 is left with none.
    assert await stage.n1_status() == ("RELEASED" if order == "n0_first" else "ACTIVE")


@pytest.mark.parametrize("by", ["tick", "save"])
async def test_a_pending_join_with_no_number_is_released_and_no_allocation_is_made(stage, by):
    n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first", vlan_assignment_id=NIL)
    stage.joined = False
    before = await stage.allocations()
    await (stage.tick if by == "tick" else stage.save)(P1, stage.far)
    assert stage.port_calls() == []
    assert (await stage.row(n1_row))[0] == "RELEASED"
    assert (await stage.row(n0_row))[:2] == ACTIVE
    assert await stage.allocations() == before


async def test_a_pending_join_on_a_released_allocation_owes_its_number(stage):
    """The number of a RELEASED allocation still resolves, and the add may have landed on
    it: the row is parked, never released undriven, as a stale join's is."""
    _n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first")
    await stage.release_allocation(stage.n1)
    before = await stage.allocations()
    await stage.tick(P1, stage.far)
    assert await stage.row(n1_row) == (*OWED, stage.n1)
    assert await stage.allocations() == before
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    assert (await stage.row(n1_row))[0] == "RELEASED"


@pytest.mark.parametrize("by", ["tick", "manual_retry", "save"])
async def test_a_pending_join_another_pass_holds_is_left_to_it(stage, by):
    """A live claim: the holder is inside the row's add. Nothing on the row changes."""
    until = datetime.now(timezone.utc) + timedelta(hours=1)
    rows = await stage.two_rows(ACTIVE, PENDING, "n0_first", claimed_until=until)
    before = [await stage.columns(r) for r in rows]
    await getattr(stage, by)(P1, stage.far)
    assert stage.port_calls() == []
    assert [await stage.columns(r) for r in rows] == before


async def test_the_manual_retry_settles_a_pending_join_at_the_cap(stage):
    cap = settings.wiring_retry_max_attempts
    await stage.two_rows(ACTIVE, PENDING, "n0_first", attempts=cap)
    assert await stage.manual_retry(P1, stage.far) == []
    await stage.check_owed_beside(ACTIVE)


async def test_a_tick_that_cannot_read_the_forks_intent_settles_it_all_the_same(stage):
    """The settlement needs neither the intent nor cabling's fabric: the port is joined,
    and nothing is driven."""
    await stage.two_rows(ACTIVE, PENDING, "n0_first")
    with patch.object(
        StubUpstreamReader,
        "read_fork_intent",
        new=AsyncMock(side_effect=TransientUpstreamError("cabling down")),
    ):
        await stage.tick(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)


async def test_the_gate_writes_nothing_when_the_row_itself_was_joined(stage):
    """The ACTIVE row on the op's own allocation is the row the retry loaded, joined by
    another pass since: the gate skips the add and changes no column."""
    n0_row, n1_row = await stage.two_rows(OWED, ACTIVE, "n0_first")
    before = [await stage.columns(r) for r in (n0_row, n1_row)]
    add = {
        "switch_device_id": stage.s1,
        "port": P1,
        "vlan_assignment_id": stage.n1,
        "vlan_id": VLAN,
        "row_id": n1_row,
    }
    await stage._run(
        stage.wires(P1),
        lambda r: _apply_l2_memberships(stage.a, [], [add], r.fresh(), stage.factory()),
    )
    assert stage.port_calls() == []
    assert [await stage.columns(r) for r in (n0_row, n1_row)] == before


async def test_only_an_active_row_on_another_allocation_settles_a_pending_join(stage):
    """A ledger from before the one-live-row index: an ACTIVE row on the pending join's own
    allocation is not a second allocation of the port, and the row is left as it is."""
    await drop_live_key_indexes(test_engine)
    await stage.seed_n1()
    await stage.seed_row(P1)
    pending = await stage.seed_row(P1, status="FAILED")
    before = await stage.columns(pending)
    async with TestSessionLocal() as s:
        assert await pending_joins_beside_an_active_row(s, reservation_id=stage.a) == []
        assert await settle_pending_join_beside_an_active_row(s, pending) is None
        await s.commit()
    assert await stage.columns(pending) == before


@pytest.mark.parametrize("neighbor", ["reservation", "switch", "port", "status"])
async def test_an_active_row_of_another_key_settles_no_pending_join(stage, neighbor):
    await stage.seed()
    pending = await stage.seed_row(P1, status="FAILED")
    other = {
        "reservation": lambda: PortRowsStage.seed_row(
            _as_reservation(stage, uuid.uuid4()), P1, vlan_assignment_id=stage.n0
        ),
        "switch": lambda: stage.seed_row(P1, switch=stage.s3, vlan_assignment_id=stage.n0),
        "port": lambda: stage.seed_row(P3, vlan_assignment_id=stage.n0),
        "status": lambda: stage.seed_row(
            P1, status="FAILED", intended="RELEASED", vlan_assignment_id=stage.n0
        ),
    }
    await other[neighbor]()
    async with TestSessionLocal() as s:
        assert await pending_joins_beside_an_active_row(s, row_ids=[pending]) == []
        assert await settle_pending_join_beside_an_active_row(s, pending) is None


def _as_reservation(stage: PortRowsStage, reservation_id: uuid.UUID) -> PortRowsStage:
    other = PortRowsStage(TestSessionLocal, VLAN)
    other.a, other.s1, other.n1 = str(reservation_id), stage.s1, stage.n1
    return other


@pytest.mark.parametrize("change", ["joined", "parked", "active_row_left"])
async def test_a_row_that_changed_after_the_pass_read_it_is_judged_as_it_stands(stage, change):
    """The settlement reads the row again under its lock, not the pass's copy."""
    n0_row, n1_row = await stage.two_rows(ACTIVE, PENDING, "n0_first")
    real = l2.settle_pending_join_beside_an_active_row
    seen = []

    async def change_then_settle(db, row_id):
        if change == "active_row_left":
            await stage.set_row(n0_row, status="RELEASED", intended="RELEASED")
        else:
            status = "ACTIVE" if change == "joined" else "FAILED"
            intended = "ACTIVE" if change == "joined" else "RELEASED"
            await stage.set_row(n1_row, status=status, intended=intended, last_error="theirs")
        seen.append(await stage.columns(n1_row))
        return await real(db, row_id)

    with patch.object(l2, "settle_pending_join_beside_an_active_row", new=change_then_settle):
        await stage.tick(P1, stage.far)
    assert await stage.columns(n1_row) == seen[0]


# --- the end of the reservation (WIRE-TEARDOWN-6) ---


async def test_the_teardown_releases_a_join_with_no_number_beside_an_active_row(stage):
    rows = await stage.two_rows(ACTIVE, PENDING, "n0_first", vlan_assignment_id=NIL)
    await stage.freeze()
    await stage.teardown()
    assert stage.port_calls() == [("remove_from_vlan", stage.older_vlan)]
    assert [(await stage.row(r))[0] for r in rows] == ["RELEASED", "RELEASED"]
