"""Every L2 step acts on each live row of a port, not on the port as if it had one row
(WIRE-L2-2, WIRE-L2-8, WIRE-TEARDOWN-6).

The staged sequences are those of _port_rows_stage.py, which the live-Postgres suite runs
too; the tests below them take one step each.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.services import l2_membership_service as l2
from app.services.l2_membership_service import (
    active_memberships_for_reservation,
    pending_joins_beside_an_active_row,
    record_l2_membership_active,
    settle_pending_join_beside_an_active_row,
)
from app.services.nats_consumer import WIRING_PACKAGE_UNLOADABLE_PREFIX, _apply_l2_memberships
from app.services.wiring.upstream import TransientUpstreamError
from app.services.wiring_claim import WiringRowClaims
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1, P3
from tests._ledger_live_key_index import drop_live_key_indexes
from tests._moved_join_stage import ACTIVE, OWED, PENDING
from tests._port_rows_stage import (
    ORDERS,
    PINNED,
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


@pytest.mark.parametrize("step", ["before_the_plan", "at_the_gate"])
async def test_a_claim_taken_after_the_tick_loaded_the_row_is_respected(stage, step):
    """The claim is read under the row's lock at the settlement, not when the tick selected
    the row: another pass that claimed it in between keeps it, unchanged."""
    first = ACTIVE if step == "before_the_plan" else PENDING
    _n0_row, n1_row = await stage.two_rows(first, PENDING, "n0_first")
    until = datetime.now(timezone.utc) + timedelta(hours=1)
    name = "pending_joins_beside_an_active_row" if first == ACTIVE else "is_membership_active"
    real, claimed = getattr(l2, name), []

    async def then_another_pass_claims(*args, **kwargs):
        answer = await real(*args, **kwargs)
        if answer and not claimed:
            await stage.set_row(n1_row, claimed_until=until)
            claimed.append(await stage.columns(n1_row))
        return answer

    with patch.object(l2, name, new=then_another_pass_claims):
        await stage.tick(P1, stage.far)
    assert claimed == [await stage.columns(n1_row)]
    assert ("add_to_vlan", stage.vlan) not in stage.port_calls()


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


# --- a retry's add that lands after its row was parked (WIRE-LEDGER-2) ---


async def _claimed(stage: PortRowsStage, row_id) -> WiringRowClaims:
    claims = WiringRowClaims()
    async with TestSessionLocal() as s:
        assert await claims.claim(s, L2PortAssignment, row_id, intended="ACTIVE")
    return claims


async def _the_add_lands(stage: PortRowsStage, row_id, claims, allocation=None):
    async with TestSessionLocal() as s:
        return await record_l2_membership_active(
            s, stage.a, allocation or stage.n1, stage.s1, P1, row_id=row_id, claims=claims
        )


async def test_a_landed_add_leaves_the_row_a_save_parked_owing_the_removal(stage, caplog):
    """The save dropped the port after the claim of a retry inside its add had ended, and
    could not log in to the switch, so it left the row owing the removal. The add lands: the
    row goes on owing it, under the reason that says its join landed, every other column as
    the save left it, and one line says so."""
    await stage.seed()
    row = await stage.seed_row(P1, status="FAILED", attempts=2)
    claims = await _claimed(stage, row)
    await stage.set_row(row, claimed_until=None)
    stage.refuse = {(stage.s1, "login")}
    await stage.save(stage.far)
    assert await stage.row(row) == (*OWED, stage.n1)
    before = await stage.columns(row)
    with caplog.at_level(logging.WARNING):
        answered = await _the_add_lands(stage, row, claims)
    assert (answered.id, answered.status, answered.intended) == (row, *OWED)
    assert answered.last_error == l2.LANDED_JOIN_PENDING_REMOVAL
    names = [c.name for c in L2PortAssignment.__table__.c]
    after = dict(zip(names, await stage.columns(row), strict=True))
    changed = {n for n, was in zip(names, before, strict=True) if after[n] != was}
    assert changed == {"last_error", "revision"}
    lines = [r for r in caplog.records if getattr(r, "action", "") == "l2_join_left_parked_row"]
    assert [r.vlan_assignment_id for r in lines] == [str(stage.n1)]
    stage.refuse = set()
    await stage.tick(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    assert await stage.state() == {}


@pytest.mark.parametrize("reason", ["JOIN_UNDO_PENDING_REMOVAL", "FROZEN_JOIN_PENDING_REMOVAL"])
async def test_a_landed_add_keeps_the_reason_of_a_row_parked_for_a_landed_add(stage, reason):
    """The two reasons #1413 judges by the row's own number carry more than that (a lost
    join's undo turns the row back into a join), so the flip that is not made keeps them."""
    await stage.seed()
    row = await stage.seed_row(P1, status="FAILED")
    claims = await _claimed(stage, row)
    parked = {"intended": "RELEASED", "last_error": getattr(l2, reason)}
    await stage.set_row(row, claimed_until=None, **parked)
    await _the_add_lands(stage, row, claims)
    assert await stage.row(row) == (*OWED, stage.n1)
    assert await stage.last_error(row) == getattr(l2, reason)


async def _owes_a_landed_join(stage: PortRowsStage, **values) -> uuid.UUID:
    """P1's one row owes the removal of a join that landed on N1, and P1 is in N1."""
    await stage.seed()
    stage.configured[stage.s1, P1] = {stage.vlan}
    reason = l2.LANDED_JOIN_PENDING_REMOVAL
    return await stage.seed_row(
        P1, status="FAILED", intended="RELEASED", **{"last_error": reason, **values}
    )


@pytest.mark.parametrize("by", ["key", "row_id"])
async def test_a_failed_removal_keeps_the_reason_of_a_landed_join(stage, by, caplog):
    """Either failure writer, with one line that a removal failed: the row is still judged
    by its own number, so with a row on a second number of the port the removal is driven."""
    row = await _owes_a_landed_join(stage)
    async with TestSessionLocal() as s:
        with caplog.at_level(logging.WARNING):
            await l2.record_l2_failed(
                *(s, stage.a, stage.n1, stage.s1, P1, 1, "remove_from_vlan failed: boom"),
                intended="RELEASED",
                row_id=row if by == "row_id" else None,
            )
    actions = [getattr(r, "action", "") for r in caplog.records]
    assert actions.count("l2_landed_add_removal_failed") == 1
    kept = (await stage.rows_of())[stage.n1]
    assert (kept.id, kept.attempts, kept.last_error) == (row, 1, l2.LANDED_JOIN_PENDING_REMOVAL)
    second = await stage.a_second_number_on_the_port()
    await stage.tick(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]
    await stage.check_only({second})


@pytest.mark.parametrize("by", ["key", "row_id"])
@pytest.mark.parametrize("cause", list(PINNED))
async def test_a_pinned_reason_is_recorded_before_the_reason_of_a_landed_join(
    stage, by, cause, caplog
):
    """Either failure writer: the pinned reason comes first, so no tick selects the row, and
    the row's own reason stays behind it, once however often the removal is refused. A
    retryable failure after that leaves the row's own reason alone on it."""
    row = await _owes_a_landed_join(stage)
    pinned = PINNED[cause](stage.s1)

    async def refused(reason: str) -> str:
        async with TestSessionLocal() as s:
            await l2.record_l2_failed(
                *(s, stage.a, stage.n1, stage.s1, P1, 0, reason),
                intended="RELEASED",
                row_id=row if by == "row_id" else None,
            )
        assert await stage.row(row) == (*OWED, stage.n1)
        return await stage.last_error(row)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            assert await refused(pinned) == f"{pinned}; {l2.LANDED_JOIN_PENDING_REMOVAL}"
            assert await stage.tick(stage.far) == []
        assert await refused("remove_from_vlan failed: boom") == l2.LANDED_JOIN_PENDING_REMOVAL
    actions = [getattr(r, "action", "") for r in caplog.records]
    assert actions.count("l2_landed_add_removal_failed") == 3
    await stage.tick(stage.far)
    assert stage.port_calls() == [("remove_from_vlan", stage.vlan)]


async def test_the_ledger_and_the_code_recognise_a_landed_join_s_reason_alike(stage):
    """`_owes_landed_join` in SQL and `owes_a_landed_join` in Python, over reasons that hold
    the constant whole, behind another reason, cut short, in another case, or not at all."""
    reason = l2.LANDED_JOIN_PENDING_REMOVAL
    pinned = [f"{text(stage.s1)}; {reason}" for text in PINNED.values()]
    others = [None, "", "x", reason[1:], reason[:-1], f"{reason} ", reason.upper()]
    others += [text(stage.s1) for text in PINNED.values()]
    others += [l2.JOIN_UNDO_PENDING_REMOVAL, l2.FROZEN_JOIN_PENDING_REMOVAL]
    await stage.seed()
    rows = {
        await stage.seed_row(f"0/2/{i}", status="FAILED", intended="RELEASED", last_error=text): (
            text
        )
        for i, text in enumerate([reason, *pinned, *others])
    }
    # The same reason on a row of the join direction owes nothing.
    build = await stage.seed_row("0/3/0", status="FAILED", last_error=reason)
    async with TestSessionLocal() as s:
        found = set(await s.scalars(select(L2PortAssignment.id).where(l2._owes_landed_join())))
    assert build not in found
    assert {rows[i] for i in found} == {reason, *pinned}
    assert {t for t in rows.values() if l2.owes_a_landed_join(t)} == {reason, *pinned}


async def test_a_landed_join_s_removal_is_settled_by_a_holder_of_its_number(stage):
    """The own-number rule in the other direction: no call when the port holds N1's number
    live through another row."""
    row = await _owes_a_landed_join(stage)
    twin = await stage.allocation(stage.vlan, stage.older_fabric, [stage.s1])
    await stage.seed_row(P1, vlan_assignment_id=twin)
    await stage.tick(P1, stage.far)
    assert stage.port_calls() == []
    assert (await stage.row(row))[0] == "RELEASED"
    assert stage.on_the_port() == {stage.vlan}


@pytest.mark.parametrize("pinned", [False, True], ids=["owed", "refused_with_a_pin"])
@pytest.mark.parametrize("frozen", [False, True], ids=["live", "frozen"])
async def test_a_failed_re_add_over_a_landed_join_s_removal(stage, frozen, pinned):
    """A build failure by key on the row's own allocation. On a live reservation the port
    has a pending join, which the next tick drives; on a frozen one the row goes on owing
    the removal under the reason that says so, alone, so the tick drives that."""
    reason = l2.LANDED_JOIN_PENDING_REMOVAL
    if pinned:
        reason = f"{PINNED['package_broken'](stage.s1)}; {reason}"
    row = await _owes_a_landed_join(stage, attempts=2, last_error=reason)
    if frozen:
        await stage.freeze()
    async with TestSessionLocal() as s:
        await l2.record_l2_failed(
            *(s, stage.a, stage.n1, stage.s1, P1, 1, "add_to_vlan failed: boom"),
            intended="ACTIVE",
        )
    left = (await stage.rows_of())[stage.n1]
    assert left.id == row
    assert (left.intended, left.attempts, left.last_error) == (
        ("RELEASED", 0, l2.LANDED_JOIN_PENDING_REMOVAL)
        if frozen
        else ("ACTIVE", 3, "add_to_vlan failed: boom")
    )
    await stage.tick(P1, stage.far)
    driven = "remove_from_vlan" if frozen else "add_to_vlan"
    assert stage.port_calls() == [(driven, stage.vlan)]


async def test_a_save_settles_before_it_checks_the_allocations():
    """N0 and N1 hold one number. The save joins P1 on N0, on the row that owes a removal
    there, beside a pinned pending join on N1. The settlement releases that join, the last
    row naming N1, and the reservation-wide check after it releases N1 in the same save."""
    stage = PortRowsStage(TestSessionLocal, VLAN, VLAN)
    await stage.seed()
    stage.join_components()
    pinned = f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError"
    pending = await stage.seed_row(P1, status="FAILED", last_error=pinned)
    owed = await stage.seed_row(
        P1, status="FAILED", intended="RELEASED", vlan_assignment_id=stage.n0
    )
    await stage.save(P1, stage.far)
    assert stage.port_calls() == [("add_to_vlan", VLAN)]
    assert await stage.row(owed) == (*ACTIVE, stage.n0)
    assert (await stage.row(pending))[0] == "RELEASED"
    assert await stage.allocation_status(stage.n1) == "RELEASED"


@pytest.mark.parametrize("claim", ["held", "cleared", "taken_over"])
async def test_a_landed_add_joins_a_row_still_intended_whatever_its_claim(stage, claim):
    """Only the direction is compared (WIRE-CLAIM-8's limit on a success flip stands)."""
    await stage.seed()
    row = await stage.seed_row(P1, status="FAILED")
    claims = await _claimed(stage, row)
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    if claim != "held":
        await stage.set_row(row, claimed_until=None if claim == "cleared" else later)
    await _the_add_lands(stage, row, claims)
    assert await stage.row(row) == (*ACTIVE, stage.n1)


async def test_a_save_s_join_still_takes_the_row_that_owes_a_removal_there(stage):
    """With no row id the flip compares no direction: a re-add is recorded on the row its
    allocation's owed removal is on."""
    await stage.seed()
    row = await stage.seed_row(P1, status="FAILED", intended="RELEASED")
    await _the_add_lands(stage, None, None)
    assert await stage.row(row) == (*ACTIVE, stage.n1)


async def test_a_retry_s_join_resolved_afresh_takes_another_row_that_owes_a_removal(stage):
    """The retry's own row names a released allocation, and its add was resolved on N0,
    where another row of the port owes a removal: that row was not parked under this add,
    and it is the one row the join on N0 can be recorded on."""
    n0_row, n1_row = await stage.two_rows(OWED, PENDING, "n0_first")
    await stage.release_allocation(stage.n1)
    claims = await _claimed(stage, n1_row)
    await _the_add_lands(stage, n1_row, claims, stage.n0)
    assert await stage.row(n0_row) == (*ACTIVE, stage.n0)
