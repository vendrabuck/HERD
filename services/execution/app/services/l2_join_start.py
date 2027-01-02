"""The write that comes before a port's add_to_vlan (WIRE-L2-9).

A join is recorded before it is driven: `start_l2_join` commits a row of the port that names
the resolved allocation, FAILED intended ACTIVE, under the pass's drive claim, and only then
is the switch asked. From that commit until the row is RELEASED the ledger says which number
the port may hold, whatever becomes of the pass, and the allocation stays assigned
(`vlan_service.named_by_an_unreleased_membership`).

This is the start of a step (`wiring_step`, WIRE-STEP-1) that also picks its allocation: the
row, its claim, and who may act on it are as that module says.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l2_port_assignment import L2PortAssignment
from app.services._uuid_utils import as_uuid
from app.services.l1_assignment_service import hold_wiring_state
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    _log_moved_join_parked,
    _park_moved_join,
    _pending_join_elsewhere,
    record_l2_failed,
)
from app.services.l2_port_drive import another_pass_drives, live_rows_of_port
from app.services.ledger_live_key import (
    LIVE_ROW_ROUNDS,
    LiveRowWriteRefused,
)
from app.services.vlan_service import hold_active_allocation
from app.services.wiring_claim import (
    ROW_DRIVER_ACTIONS,
    ParkHolds,
    WiringRowClaims,
    claim_budget,
)
from app.services.wiring_due import JOIN_STARTED
from app.services.wiring_step import StartedStep, commit_start

logger = logging.getLogger(__name__)

_ROUND_LOST = object()

# What a join's claim is sized for: one more driver action than a row's own, for the undo a
# lost join may drive (issue #1413). 7 minutes at the defaults. A call's wait for a free worker
# thread is not in it.
JOIN_DRIVER_ACTIONS = ROW_DRIVER_ACTIONS + 1


async def _may_start(
    db: AsyncSession,
    rows: list[L2PortAssignment],
    va: uuid.UUID,
    row_id: uuid.UUID | None,
    claims: WiringRowClaims,
    holds: ParkHolds | None,
) -> bool:
    """Whether this pass may start the join of the port whose rows these are: not when the
    port is ACTIVE, nor while another pass drives it (`another_pass_drives`)."""
    if any(r.status == "ACTIVE" for r in rows):
        return False
    driven = await another_pass_drives(db, rows, toward="ACTIVE", allocation_id=va, holds=holds)
    if driven is not None and row_id is not None:
        claims.lost.add(row_id)
    return driven is None


async def _retried_row(
    db: AsyncSession,
    rows: list[L2PortAssignment],
    va: uuid.UUID,
    row_id: uuid.UUID,
    claims: WiringRowClaims,
) -> L2PortAssignment | None:
    """The retry's own row, when the join may still be started on it. Not when it is gone or
    owes a removal now, and not when it would have to leave another ACTIVE allocation or
    meet the port's other row on this one (WIRE-LEDGER-3): a later pass reads what the rows
    then say."""
    own = next((r for r in rows if r.id == row_id), None)
    if own is None:
        claims.lost.add(row_id)
        return None
    if own.status == "FAILED" and own.intended != "ACTIVE":
        claims.refuse_wrong_direction(L2PortAssignment, row_id, "ACTIVE")
        return None
    if own.vlan_assignment_id != va and (
        any(r.vlan_assignment_id == va for r in rows)
        or await _pending_join_elsewhere(db, row_id, va) is not None
    ):
        return None
    return own


async def _start_once(
    db: AsyncSession, res, va, switch, port: str, row_id, claims: WiringRowClaims, holds
) -> StartedStep | None | object:
    """One round of `start_l2_join`: its answer, or `_ROUND_LOST` when a unique index refused
    the write. The caller holds the wiring state and the allocation; every path ends the
    transaction."""
    rows = await live_rows_of_port(db, res, switch, port)
    if row_id is not None:
        row = await _retried_row(db, rows, va, row_id, claims)
        if row is None:
            await db.rollback()
            return None
    else:
        pending = (r for r in rows if r.status == "FAILED" and r.intended == "ACTIVE")
        row = next((r for r in rows if r.vlan_assignment_id == va), None) or next(pending, None)
    if not await _may_start(db, rows, va, row_id, claims, holds):
        await db.rollback()
        return None

    # A pending join on another ACTIVE allocation keeps that allocation as an owed removal,
    # and this join gets a row of its own, both in one commit.
    parked_on = await _pending_join_elsewhere(db, row.id, va) if row is not None else None
    if parked_on is not None:
        if not await _park_moved_join(db, row.id, parked_on):
            await db.rollback()
            return _ROUND_LOST
        row = None
    fresh = L2PortAssignment(reservation_id=res, switch_device_id=switch, port=port, attempts=0)
    step = await commit_start(
        db,
        row,
        fresh,
        {"vlan_assignment_id": va, "last_error": JOIN_STARTED},
        intended="ACTIVE",
        budget=claim_budget(JOIN_DRIVER_ACTIONS),
        claims=claims,
        holds=holds,
        device_id=switch,
        ports=frozenset({port}),
    )
    if step is None:
        return _ROUND_LOST
    if parked_on is not None:
        _log_moved_join_parked(fresh, parked_on)
    return step


async def start_l2_join(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    vlan_assignment_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
    *,
    claims: WiringRowClaims,
    row_id: uuid.UUID | None = None,
    holds: ParkHolds | None = None,
) -> StartedStep | None:
    """Record the join of `port` on the allocation and claim its row, in one commit, before
    add_to_vlan is driven. The started step, or None when the add must not be driven; a database
    error is raised, and then it must not be driven either.

    The transaction holds the reservation's wiring state (an ended reservation starts no
    join, and a teardown that froze it afterwards reads this row) and the allocation, share
    locked while ACTIVE (a release waits for this commit and then finds the row). An
    allocation released since the pass resolved it starts no join either: the failure is
    recorded under JOIN_LOST_ALLOCATION_RELEASED, and the retry resolves another.

    The row written is the port's row on this allocation, which a re-add turns back from an
    owed removal; else its pending join, moved off an allocation it can hold nothing on
    (RELEASED, unknown, or nil) or parked as an owed removal on an ACTIVE one, beside a new
    row; else a new row. The reason it had is replaced, a pinned one too: from here on the
    port may be in the number, which the terminal teardown must see to. With `row_id`, a
    retry's row, that row alone is written.

    The claim is for `JOIN_DRIVER_ACTIONS` and is held in `claims`, so the outcome
    is recorded by row id under it. `holds` is the
    ledger of a save, told of another pass's drive of this port that is not this join
    (`l2_port_drive.another_pass_drives`)."""
    res, va, switch = map(as_uuid, (reservation_id, vlan_assignment_id, switch_device_id))
    for _round in range(LIVE_ROW_ROUNDS):
        if await hold_wiring_state(db, res):
            await db.rollback()
            return None
        if not await hold_active_allocation(db, va):
            await db.rollback()
            await record_l2_failed(
                db,
                res,
                va,
                switch,
                port,
                1,
                JOIN_LOST_ALLOCATION_RELEASED,
                intended="ACTIVE",
                row_id=row_id,
                claims=claims,
                holds=holds,
            )
            return None
        answer = await _start_once(db, res, va, switch, port, row_id, claims, holds)
        if answer is not _ROUND_LOST:
            return answer
    raise LiveRowWriteRefused("L2 join start lost to a concurrent writer on every round")
