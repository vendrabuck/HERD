"""A removal a membership row owes on an allocation survives every later write on the row
(WIRE-LEDGER-3, WIRE-LEDGER-4, WIRE-LEDGER-6, WIRE-LEDGER-8).

A port that joins again on the allocation its owed row names writes on that same row, so
after a failed re-add the row is a pending join (FAILED intended ACTIVE) and the only
record of the removal that was owed. When the reservation's next join of the port resolves
another allocation, no writer moves that row there while its own allocation is ACTIVE: a
join, a frozen park, or a build failure parks it as an owed removal where it is and
records its own row beside it, in one commit; a release failure leaves it as it is.

Sections: each writer alone, over each kind of pending join; what is still moved; a row
that changes between a writer's read and its write; a row under another pass's claim; and
the staged sequences of _moved_join_stage.py, which the live-Postgres suite runs too.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import Base
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services import l2_membership_service as l2
from app.services.l2_membership_service import (
    FROZEN_JOIN_PENDING_REMOVAL,
    JOIN_LOST_ALLOCATION_RELEASED,
    JOIN_MOVED_PENDING_REMOVAL,
    JOIN_UNDO_PENDING_REMOVAL,
    record_l2_failed,
    record_l2_membership_active,
)
from app.services.nats_consumer import WIRING_PACKAGE_UNLOADABLE_PREFIX, WIRING_UNRESOLVABLE_REASON
from app.services.wiring_claim import WiringRowClaims
from app.services.wiring_retry_service import is_retryable_failure
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._held_allocation_stage import P1
from tests._moved_join_stage import (
    ACTIVE,
    CHANGES,
    OWED,
    PENDING,
    SEQUENCES,
    MovedJoinStage,
    a_join_whose_pending_join_changed_records_its_own_row,
    after_the_join_reads_the_row,
    change_the_pending_join,
    pending_join_over_an_owed_removal,
)

test_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    echo=False,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

VLAN = 911
CAP = settings.wiring_retry_max_attempts
NIL = uuid.UUID(int=0)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def stage() -> MovedJoinStage:
    """A's two allocations, for the tests that write P1's row themselves."""
    st = MovedJoinStage(TestSessionLocal, VLAN)
    await st.seed()
    return st


@pytest.fixture
def unseeded() -> MovedJoinStage:
    """For the tests that run a sequence of _moved_join_stage.py, which seeds."""
    return MovedJoinStage(TestSessionLocal, VLAN)


# --- each writer alone ---


async def _join(s, st):
    await record_l2_membership_active(s, st.a, st.n0, st.s1, P1)


async def _join_failure(s, st, reason="add_to_vlan failed: boom"):
    await record_l2_failed(s, st.a, st.n0, st.s1, P1, 3, reason, intended="ACTIVE")


async def _pinned_join_failure(s, st):
    await _join_failure(s, st, f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError")


async def _removal_failure(s, st):
    await record_l2_failed(
        s, st.a, st.n0, st.s1, P1, 3, "remove_from_vlan failed: boom", intended="RELEASED"
    )


async def _lost_join(s, st, undone):
    """The join on N0 loses to N0's release, and its add is undone or not."""
    await st.release_allocation(st.n0)
    await record_l2_membership_active(
        s, st.a, st.n0, st.s1, P1, undo_lost_join=AsyncMock(return_value=undone)
    )


async def _undone_lost_join(s, st):
    await _lost_join(s, st, True)


async def _owing_lost_join(s, st):
    await _lost_join(s, st, False)


# writer: (frozen, the row it records on N0 with its attempts and reason, what the pending
# join on N1 is afterwards).
WRITERS = {
    "join": (_join, False, (*ACTIVE, 0, None), OWED),
    "frozen_join": (_join, True, (*OWED, 0, FROZEN_JOIN_PENDING_REMOVAL), OWED),
    "join_failure": (_join_failure, False, (*PENDING, 3, "add_to_vlan failed: boom"), OWED),
    "frozen_join_failure": (
        _join_failure,
        True,
        (*OWED, 0, "add_to_vlan failed: boom"),
        OWED,
    ),
    "pinned_join_failure": (
        _pinned_join_failure,
        False,
        (*PENDING, 3, f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError"),
        OWED,
    ),
    "undone_lost_join": (
        _undone_lost_join,
        False,
        (*PENDING, 1, JOIN_LOST_ALLOCATION_RELEASED),
        OWED,
    ),
    "owing_lost_join": (_owing_lost_join, False, (*OWED, 1, JOIN_UNDO_PENDING_REMOVAL), PENDING),
    "removal_failure": (
        _removal_failure,
        False,
        (*OWED, 3, "remove_from_vlan failed: boom"),
        PENDING,
    ),
}

PENDING_JOINS = {
    "retryable": {"attempts": 6, "last_error": "add_to_vlan failed: boom"},
    "no_reason": {"attempts": 0, "last_error": None},
    "at_the_cap": {"attempts": CAP, "last_error": "add_to_vlan failed: boom"},
    "pinned": {
        "attempts": 3,
        "last_error": f"{WIRING_PACKAGE_UNLOADABLE_PREFIX}DriverPackageError",
    },
    "claimed": {
        "attempts": 3,
        "last_error": "add_to_vlan failed: boom",
        "claimed_until": timedelta(hours=1),  # from the time the test runs
    },
}


def _parked_lines(caplog) -> list:
    return [r for r in caplog.records if getattr(r, "action", None) == "l2_moved_join_parked"]


@pytest.mark.parametrize("kind", list(PENDING_JOINS))
@pytest.mark.parametrize("writer", list(WRITERS))
async def test_no_writer_moves_a_pending_join_off_an_active_allocation(stage, writer, kind, caplog):
    """Each writer that names N0 for a port whose row is a pending join on N1 records its
    own row on N0 with its own attempts. The row on N1 keeps N1: a join-direction writer
    parks it as an owed removal the tick drives (retryable reason, no attempts, no claim),
    a release failure changes nothing on it. Under a live claim the row is a join another
    pass has started (WIRE-L2-9): no writer changes it, a build failure of the port is not
    recorded beside it, and a join that landed on N0 or a removal owed there is."""
    write, frozen, on_n0, on_n1 = WRITERS[writer]
    if kind == "claimed":
        on_n1 = PENDING
        if writer.endswith("join_failure") or writer == "undone_lost_join":
            on_n0 = None
    values = dict(PENDING_JOINS[kind])
    if "claimed_until" in values:
        values["claimed_until"] += datetime.now(timezone.utc)
    p1 = await stage.seed_row(P1, status="FAILED", intended="ACTIVE", **values)
    before = (await stage.rows_of())[stage.n1]
    if frozen:
        await stage.freeze()
    with caplog.at_level(logging.WARNING, logger=l2.__name__):
        async with TestSessionLocal() as s:
            await write(s, stage)
    rows = await stage.rows_of()
    n0, n1 = rows.get(stage.n0), rows[stage.n1]
    if on_n0 is None:
        assert set(rows) == {stage.n1}
    else:
        assert set(rows) == {stage.n0, stage.n1}
        assert (n0.status, n0.intended, n0.attempts, n0.last_error) == on_n0
    assert n1.id == p1
    assert (n1.status, n1.intended) == on_n1
    parked = _parked_lines(caplog)
    if on_n1 == OWED:
        assert (n1.attempts, n1.last_error, n1.claimed_until) == (
            0,
            JOIN_MOVED_PENDING_REMOVAL,
            None,
        )
        assert [r.vlan_assignment_id for r in parked] == [str(stage.n1)]
    else:
        assert (n1.attempts, n1.last_error, n1.claimed_until) == (
            before.attempts,
            before.last_error,
            before.claimed_until,
        )
        assert parked == []


def test_the_park_s_reason_is_one_the_tick_drives():
    assert is_retryable_failure(JOIN_MOVED_PENDING_REMOVAL)


async def test_a_failure_that_names_no_allocation_keeps_the_pending_join_s(stage):
    """The reconcile's unresolved fabric: the failure is written on the pending join, which
    goes on naming N1."""
    p1 = await stage.seed_row(P1, status="FAILED", intended="ACTIVE", attempts=3)
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s, stage.a, None, stage.s1, P1, 0, WIRING_UNRESOLVABLE_REASON, intended="ACTIVE"
        )
    assert await stage.row(p1) == (*PENDING, stage.n1)
    assert await stage.state() == {stage.n1: PENDING}


@pytest.mark.parametrize("landed", [True, False], ids=["join", "join_failure"])
@pytest.mark.parametrize("on", ["released", "nil", "unknown"])
async def test_a_pending_join_that_names_no_active_allocation_is_still_moved(stage, on, landed):
    """A pending join on a RELEASED allocation (a lost join whose undo succeeded), on the
    nil placeholder, or on an allocation that no longer exists carries no owed removal:
    the writer takes the row onto N0, one row for the port."""
    va = {"nil": NIL, "unknown": uuid.uuid4()}.get(on)
    if va is None:
        va = await stage.allocation(VLAN + 5, stage.fabric, [stage.s1], status="RELEASED")
    p1 = await stage.seed_row(
        P1, status="FAILED", intended="ACTIVE", attempts=1, vlan_assignment_id=va
    )
    async with TestSessionLocal() as s:
        await (_join if landed else _join_failure)(s, stage)
    assert await stage.row(p1) == (*(ACTIVE if landed else PENDING), stage.n0)
    assert set(await stage.rows_of()) == {stage.n0}


@pytest.mark.parametrize("landed", [True, False], ids=["join", "join_failure"])
async def test_a_writer_with_a_row_of_its_own_leaves_a_pending_join_beside_it(stage, landed):
    """Not a move: the port already has a row on N0, which the writer takes first, and the
    pending join on N1 keeps its values (the layout tracked as #2176)."""
    on_n1 = await stage.seed_row(P1, status="FAILED", intended="ACTIVE", attempts=4)
    await stage.seed_row(
        P1, status="FAILED", intended="ACTIVE", attempts=1, vlan_assignment_id=stage.n0
    )
    async with TestSessionLocal() as s:
        await (_join if landed else _join_failure)(s, stage)
    assert await stage.state() == {stage.n1: PENDING, stage.n0: ACTIVE if landed else PENDING}
    assert (await stage.rows_of())[stage.n1].id == on_n1
    assert (await stage.rows_of())[stage.n1].attempts == 4


# --- a retry's failure write by row id ---


@pytest.mark.parametrize("moved", [False, True], ids=["as_read", "moved_since"])
async def test_a_retry_failure_moves_a_row_only_off_an_allocation_that_is_not_active(stage, moved):
    """The retry re-allocates a row it read on a RELEASED allocation and fails before it
    claims the row, naming N0. As read, the row moves to N0. Moved meanwhile onto N1, which
    is ACTIVE, by another pass's failed join, it keeps N1 and takes the failure."""
    old = await stage.allocation(VLAN + 5, stage.fabric, [stage.s1], status="RELEASED")
    p1 = await stage.seed_row(
        P1, status="FAILED", intended="ACTIVE", attempts=1, vlan_assignment_id=old
    )
    if moved:
        await stage.set_row(p1, vlan_assignment_id=stage.n1)
    async with TestSessionLocal() as s:
        await record_l2_failed(
            s,
            stage.a,
            stage.n0,
            stage.s1,
            P1,
            3,
            "driver login failed: boom",
            intended="ACTIVE",
            row_id=p1,
            claims=WiringRowClaims(),
        )
    assert await stage.row(p1) == (*PENDING, stage.n1 if moved else stage.n0)
    assert (await stage.last_error(p1)) == "driver login failed: boom"


# --- a row that changes between a writer's read and its write ---


@pytest.mark.parametrize("frozen", [False, True], ids=["join", "frozen_join"])
@pytest.mark.parametrize("change", CHANGES)
async def test_a_join_whose_pending_join_changed_since_it_was_read_records_its_own_row(
    unseeded, change, frozen, caplog
):
    """Another pass records the pending join ACTIVE on N1, or releases it, right after the
    join read it. The join is recorded on N0 all the same, and no line says that a row
    was parked, since none was."""
    with caplog.at_level(logging.WARNING, logger=l2.__name__):
        await a_join_whose_pending_join_changed_records_its_own_row(unseeded, change, frozen=frozen)
    assert _parked_lines(caplog) == []


@pytest.mark.parametrize("change", CHANGES)
async def test_a_build_failure_whose_pending_join_changed_since_it_was_judged_goes_round(
    stage, change, caplog
):
    """The failure by key judges the row under its lock; SQLite takes none, so here the row
    changes before the park, which matches nothing. The next round finds an ACTIVE row of
    the port and writes nothing (WIRE-LEDGER-7), or no row and records its own on N0."""
    p1 = await stage.seed_row(P1, status="FAILED", intended="ACTIVE", attempts=3)
    real, judged = l2._pending_join_elsewhere, []

    async def judge_then_change(db, row_id, vlan_uuid):
        found = await real(db, row_id, vlan_uuid)
        if not judged:
            judged.append(found)
            await change_the_pending_join(stage, p1, change)
        return found

    with (
        patch.object(l2, "_pending_join_elsewhere", new=judge_then_change),
        caplog.at_level(logging.WARNING, logger=l2.__name__),
    ):
        async with TestSessionLocal() as s:
            await _join_failure(s, stage)
    assert judged == [stage.n1]
    assert await stage.state() == (
        {stage.n1: ACTIVE} if change == "joined" else {stage.n0: PENDING}
    )
    assert _parked_lines(caplog) == []


@pytest.mark.parametrize("frozen", [False, True], ids=["join", "frozen_join"])
async def test_a_row_moved_onto_an_active_allocation_after_it_was_read_is_not_taken(stage, frozen):
    """The row is read as movable, on a RELEASED allocation; before the write another pass's
    failed join moves it onto N1. The write matches nothing, and the next round parks the
    row on N1 and records the join on its own row."""
    old = await stage.allocation(VLAN + 5, stage.fabric, [stage.s1], status="RELEASED")
    p1 = await stage.seed_row(
        P1, status="FAILED", intended="ACTIVE", attempts=1, vlan_assignment_id=old
    )
    if frozen:
        await stage.freeze()
    patched, judged = after_the_join_reads_the_row(
        lambda: stage.set_row(p1, vlan_assignment_id=stage.n1)
    )
    with patched:
        async with TestSessionLocal() as s:
            await _join(s, stage)
    assert judged == [None]
    assert await stage.row(p1) == (*OWED, stage.n1)
    assert await stage.state() == {stage.n1: OWED, stage.n0: OWED if frozen else ACTIVE}


async def test_a_copy_the_session_loaded_earlier_costs_the_join_no_round(stage):
    """The join's session still holds the row as it was, on a RELEASED allocation, when the
    join reads it on N1. The read refreshes the copy, so the first round parks the row on
    N1: with one round allowed, the join is recorded."""
    old = await stage.allocation(VLAN + 5, stage.fabric, [stage.s1], status="RELEASED")
    p1 = await stage.seed_row(
        P1, status="FAILED", intended="ACTIVE", attempts=1, vlan_assignment_id=old
    )
    async with TestSessionLocal() as s:
        copy = await s.get(L2PortAssignment, p1)
        await stage.set_row(p1, vlan_assignment_id=stage.n1)
        assert copy.vlan_assignment_id == old
        with patch.object(l2, "LIVE_ROW_ROUNDS", 1):
            await _join(s, stage)
    assert await stage.state() == {stage.n1: OWED, stage.n0: ACTIVE}


@pytest.mark.parametrize("writer", ["join", "frozen_join", "join_failure"])
async def test_a_refused_insert_takes_the_park_back_with_it(stage, writer):
    """The park and the insert of the writer's own row are one commit: when the insert is
    refused on every round, the pending join is as it was."""
    write, frozen, _on_n0, _on_n1 = WRITERS[writer]
    p1 = await stage.seed_row(P1, status="FAILED", intended="ACTIVE", attempts=3)
    if frozen:
        await stage.freeze()

    async def refused(db, row, what):
        await db.rollback()
        return False

    with patch.object(l2, "insert_live_row", new=refused):
        async with TestSessionLocal() as s:
            with pytest.raises(l2.LiveRowWriteRefused):
                await write(s, stage)
    assert await stage.row(p1) == (*PENDING, stage.n1)
    assert (await stage.rows_of())[stage.n1].attempts == 3


# --- a row under another pass's live claim ---


@pytest.mark.parametrize("holder_joined", [False, True], ids=["holder_fails", "holder_joins"])
async def test_a_pending_join_whose_holder_s_claim_has_ended_is_parked_and_never_dropped(
    unseeded, holder_joined
):
    """A retry has started the pending join and is still driving its add on N1 after its claim
    has ended, when the save's join is recorded on N0. The park clears the claim. When the
    retry's add fails, its write is refused; when it lands, the row is not flipped, since it
    no longer intends the join (WIRE-LEDGER-2). Either way the row goes on owing the removal,
    which the tick drives, and P1 has one ACTIVE row, on N0."""
    stage = unseeded
    await pending_join_over_an_owed_removal(stage)
    row = (await stage.rows_of())[stage.n1]
    claims = WiringRowClaims()
    async with TestSessionLocal() as s:
        assert await claims.claim(s, L2PortAssignment, row.id, intended="ACTIVE")
    await stage.end_claims()
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    await stage.check_owed_beside(ACTIVE)
    async with TestSessionLocal() as s:
        if holder_joined:
            await record_l2_membership_active(
                s, stage.a, stage.n1, stage.s1, P1, row_id=row.id, claims=claims
            )
        else:
            written = await record_l2_failed(
                s,
                stage.a,
                stage.n1,
                stage.s1,
                P1,
                3,
                "boom",
                intended="ACTIVE",
                row_id=row.id,
                claims=claims,
            )
            assert written is None
            assert claims.lost == {row.id}
    await stage.check_owed_beside(ACTIVE)
    await stage.tick(P1, stage.far)
    assert stage.removals() == 1
    await stage.check(held=False)


async def test_an_owed_row_under_a_live_release_claim_is_left_to_its_holder(stage):
    """A retry holds the owed row itself, driving its removal, when the save's join is
    recorded on N0: the row is not a pending join, so its claim and values are kept."""
    until = datetime.now(timezone.utc) + timedelta(hours=1)
    p1 = await stage.seed_row(
        P1, status="FAILED", intended="RELEASED", attempts=2, claimed_until=until
    )
    async with TestSessionLocal() as s:
        await _join(s, stage)
    assert await stage.row(p1) == (*OWED, stage.n1)
    row = (await stage.rows_of())[stage.n1]
    assert (row.attempts, row.claimed_until.replace(tzinfo=timezone.utc)) == (2, until)


# --- the staged sequences ---


@pytest.mark.parametrize("sequence", list(SEQUENCES))
async def test_an_owed_removal_is_driven_or_stays_owed_when_the_join_moves(sequence):
    await SEQUENCES[sequence](MovedJoinStage(TestSessionLocal, VLAN))


async def test_a_pending_join_at_the_attempts_cap_is_parked_with_fresh_attempts(unseeded):
    """No tick drives the pending join at the cap. The save's join gives the owed removal
    its own attempts, so the tick drives it; a removal that reaches the cap itself stays
    owed, and only the manual retry then ends it."""
    stage = unseeded
    p1 = await pending_join_over_an_owed_removal(stage)
    await stage.set_row(p1, attempts=CAP)
    assert await stage.tick(P1, stage.far) == []
    stage.join_components()
    stage.refuse = {(stage.s1, "remove_from_vlan")}
    await stage.save(P1, stage.far)
    assert (await stage.rows_of())[stage.n1].attempts == 0
    await stage.tick(P1, stage.far)
    assert stage.removals() > 0
    await stage.set_row(p1, attempts=CAP)
    stage.refuse = set()
    assert await stage.tick(P1, stage.far) == []
    await stage.check_owed_beside(ACTIVE)
    await stage.manual_retry(P1, stage.far)
    await stage.check(held=False)


@pytest.mark.parametrize("landed", [True, False], ids=["join", "join_failure"])
async def test_a_frozen_reservation_owes_the_removal_from_both_allocations(unseeded, landed):
    """A ends while the save after the cable is driving P1's join on N0. Whether the join
    lands or fails, P1 owes a removal on each allocation, and the tick drives both."""
    stage = unseeded
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    await stage.freeze()
    async with TestSessionLocal() as s:
        await (_join if landed else _join_failure)(s, stage)
    await stage.check_owed_beside(OWED)
    stage.refuse = set()
    await stage.tick()
    assert stage.removals() == 1
    assert ("remove_from_vlan", stage.s1, P1, stage.older_vlan) in stage.drives
    assert await stage.state() == {}
    await stage.check(held=False)


async def test_an_ended_reservation_s_teardown_removes_a_pending_join_that_never_moved(unseeded):
    """A ends after the cable and before any save: the teardown parks the pending join on
    N1 and removes P1 from N1 itself (WIRE-TEARDOWN-6)."""
    stage = unseeded
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    await stage.freeze()
    await stage.teardown()
    assert stage.removals() == 1
    assert await stage.state() == {}
    await stage.check(held=False)


async def test_an_owed_removal_of_the_number_the_join_took_is_settled_with_no_driver_call():
    """N0 and N1 hold one number, assigned while they were in two components. P1 joined on
    N0 is a member of that number, so the tick settles the owed row (WIRE-LEDGER-16)."""
    stage = MovedJoinStage(TestSessionLocal, VLAN, older_vlan=VLAN)
    await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    assert await stage.state() == {stage.n1: OWED, stage.n0: ACTIVE}
    await stage.tick(P1, stage.far)
    assert stage.removals() == 0
    assert await stage.state() == {stage.n0: ACTIVE}
    assert await stage.n1_status() == "RELEASED"


async def test_a_parked_row_is_removed_from_its_number_beside_a_holder_in_another(unseeded):
    """WIRE-LEDGER-16 for the parked row: the ACTIVE row below, on an allocation of a third
    number, does not settle it. The removal from N1's number is driven, and N1 is released."""
    stage = unseeded
    p1 = await pending_join_over_an_owed_removal(stage)
    stage.join_components()
    stage.refuse = set()
    await stage.save(P1, stage.far)
    await stage.freeze()
    await stage.teardown()
    assert await stage.state() == {stage.n1: OWED}
    assert await stage.last_error(p1) == JOIN_MOVED_PENDING_REMOVAL
    newer = uuid.uuid4()
    async with TestSessionLocal() as s:
        va = VlanAssignment(
            reservation_id=newer,
            fabric_id=stage.older_fabric,
            vlan_id=VLAN + 7,
            switch_device_ids=[stage.s1],
            status="ACTIVE",
        )
        s.add(va)
        await s.flush()
        s.add(
            L2PortAssignment(
                reservation_id=newer,
                switch_device_id=uuid.UUID(stage.s1),
                port=P1,
                vlan_assignment_id=va.id,
                status="ACTIVE",
                intended="ACTIVE",
                attempts=0,
            )
        )
        await s.commit()
    await stage.tick()
    assert stage.removals() == 1
    assert (await stage.row(p1))[0] == "RELEASED"
    await stage.check(held=False)
