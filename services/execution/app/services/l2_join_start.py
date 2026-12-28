"""The write that comes before a port's add_to_vlan (WIRE-L2-9).

A join is recorded before it is driven: `start_l2_join` commits a row of the port that names
the resolved allocation, FAILED intended ACTIVE, under the pass's drive claim, and only then
is the switch asked. From that commit until the row is RELEASED the ledger says which number
the port may hold, whatever becomes of the pass, and the allocation stays assigned
(`vlan_service.named_by_an_unreleased_membership`).

A row in that state is a STARTED join (`l2_membership_service.is_started_join`). It is its
holder's until the holder records the outcome or the claim ends: no other pass writes,
parks, releases, or drives it. The terminal teardown alone changes it, and only its
direction (`owe_a_started_join`), so the retry removes the port once the claim has ended,
whether or not the holder lives to record anything.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l2_port_assignment import L2PortAssignment
from app.services._uuid_utils import as_uuid
from app.services.l1_assignment_service import hold_wiring_state
from app.services.l2_membership_service import (
    JOIN_LOST_ALLOCATION_RELEASED,
    KEY_ROW_ORDER,
    TEARDOWN_PENDING_VLAN_REMOVAL,
    _log_moved_join_parked,
    _park_moved_join,
    _pending_join_elsewhere,
    is_started_join,
    record_l2_failed,
)
from app.services.ledger_live_key import (
    LIVE_ROW_ROUNDS,
    LiveRowWriteRefused,
    insert_live_row,
    lose_round_on_unique_refusal,
)
from app.services.vlan_service import hold_active_allocation
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_is_live,
    join_claim_until,
)

logger = logging.getLogger(__name__)

# The reason of a started join. Outside the pinned prefixes, so once the claim has ended the
# retry drives the row, and the terminal teardown takes it up.
JOIN_STARTED = "join started; its result is not recorded yet"

_ROUND_LOST = object()


async def _live_rows_of_port(db: AsyncSession, res, switch, port: str) -> list[L2PortAssignment]:
    """The reservation's rows of the port that are not RELEASED, in `KEY_ROW_ORDER`, locked
    to the transaction's end (nothing on SQLite) and read as they stand."""
    rows = await db.execute(
        select(L2PortAssignment)
        .where(
            L2PortAssignment.reservation_id == res,
            L2PortAssignment.switch_device_id == switch,
            L2PortAssignment.port == port,
            L2PortAssignment.status != "RELEASED",
        )
        .order_by(*KEY_ROW_ORDER)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars().all())


def _may_start(
    rows: list[L2PortAssignment],
    row: L2PortAssignment | None,
    va: uuid.UUID,
    row_id: uuid.UUID | None,
    claims: WiringRowClaims,
    holds: ParkHolds | None,
) -> bool:
    """Whether this pass may start the join on `row`, the row it would write (None: a new
    one). Not when the port is ACTIVE, nor when another pass drives the port: it has started
    a join of it, or holds `row` for its removal. A join started on this allocation is the
    one this pass wants. Any other drive ends in something else than what a save wants, so
    the save is applied again (`ParkHolds.opposed`)."""
    if any(r.status == "ACTIVE" for r in rows):
        return False
    driven = next((r for r in rows if is_started_join(r)), None)
    if driven is None and row is not None and claim_is_live(row.claimed_until):
        driven = row
    if driven is None:
        return True
    if row_id is not None:
        claims.lost.add(row_id)
    wanted = driven.intended == "ACTIVE" and driven.vlan_assignment_id == va
    if holds is not None and not wanted:
        holds.opposed.add(
            (str(driven.switch_device_id), driven.port, str(driven.vlan_assignment_id))
        )
    return False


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
) -> uuid.UUID | None | object:
    """One round of `start_l2_join`: its answer, or `_ROUND_LOST` when a unique index refused
    the write. The caller holds the wiring state and the allocation; every path ends the
    transaction."""
    rows = await _live_rows_of_port(db, res, switch, port)
    if row_id is not None:
        row = await _retried_row(db, rows, va, row_id, claims)
        if row is None:
            await db.rollback()
            return None
    else:
        pending = (r for r in rows if r.status == "FAILED" and r.intended == "ACTIVE")
        row = next((r for r in rows if r.vlan_assignment_id == va), None) or next(pending, None)
    if not _may_start(rows, row, va, row_id, claims, holds):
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
    stamp = join_claim_until()
    started = {
        "vlan_assignment_id": va,
        "intended": "ACTIVE",
        "last_error": JOIN_STARTED,
        "claimed_until": stamp,
    }
    started_id = row.id if row is not None else uuid.uuid4()
    if row is None:
        row = L2PortAssignment(
            id=started_id,
            reservation_id=res,
            switch_device_id=switch,
            port=port,
            status="FAILED",
            attempts=0,
            **started,
        )
        if not await insert_live_row(db, row, f"L2 started join of switch {switch}"):
            return _ROUND_LOST
        if parked_on is not None:
            _log_moved_join_parked(row, parked_on)
    else:
        try:
            result = await db.execute(
                update(L2PortAssignment)
                .where(L2PortAssignment.id == started_id, L2PortAssignment.status == "FAILED")
                .values(**started)
            )
        except IntegrityError as exc:
            await lose_round_on_unique_refusal(db, exc)
            return _ROUND_LOST
        if result.rowcount != 1:  # no row lock on SQLite: it moved since it was read
            await db.rollback()
            return _ROUND_LOST
        await db.commit()
    claims.hold(started_id, stamp, "ACTIVE")
    return started_id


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
) -> uuid.UUID | None:
    """Record the join of `port` on the allocation and claim its row, in one commit, before
    add_to_vlan is driven. The row's id, or None when the add must not be driven; a database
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

    The claim ends at `wiring_claim.join_claim_until()` and is held in `claims`, so the outcome
    is recorded by row id under it. It outlives a cancellation of the pass on purpose, in no
    `ParkHolds`: the driver call may still be running on its worker thread. `holds` is the
    ledger of a save, told of another pass's drive of this port that is not this join."""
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
            )
            return None
        answer = await _start_once(db, res, va, switch, port, row_id, claims, holds)
        if answer is not _ROUND_LOST:
            return answer
    raise LiveRowWriteRefused("L2 join start lost to a concurrent writer on every round")


async def owe_a_started_join(db: AsyncSession, row_id: uuid.UUID) -> None:
    """The terminal teardown's word on a join another pass has started: the row owes the
    removal from now on, attempts 0, its claim kept. Its holder still records the outcome
    under that claim, and the retry removes the port once the claim has ended."""
    await db.execute(
        update(L2PortAssignment)
        .where(
            L2PortAssignment.id == row_id,
            L2PortAssignment.status == "FAILED",
            L2PortAssignment.intended == "ACTIVE",
        )
        .values(intended="RELEASED", attempts=0, last_error=TEARDOWN_PENDING_VLAN_REMOVAL)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
