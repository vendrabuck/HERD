"""Every L2 step acts on each live row of a port, not on the port as if it had one row
(WIRE-L2-2).

The staged sequences are those of _port_rows_stage.py, which the live-Postgres suite runs
too; the tests below them take one step each.
"""

import uuid
from datetime import timedelta

import pytest
from app.config import settings
from app.database import Base
from app.services.l2_membership_service import active_memberships_for_reservation
from app.services.nats_consumer import WIRING_PACKAGE_UNLOADABLE_PREFIX
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P3
from tests._moved_join_stage import ACTIVE, PENDING
from tests._port_rows_stage import ORDERS, SEQUENCES, T0, PortRowsStage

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
