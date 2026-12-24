"""L2 VLAN port-membership applied-state projection (ADR 0009 Decision 2, issue #416).

The L2 analogue of l1_assignment_service. Phase 4 makes VLAN membership
connection-driven: a reservation.wiring_changed reconcile derives the intended
per-port memberships from the fork's recorded hops (option C, layer-agnostic) and
drives add_to_vlan / remove_from_vlan against this ledger, exactly as the L1 path
drives connect_ports / disconnect_ports against l1_connection_assignments.

Membership is split from allocation (Decision 2): vlan_assignments stays the
per-fabric VLAN-NUMBER allocation (find_or_assign, written before any driver call
since allocation is a database decision, not a hardware outcome); this ledger
records DRIVER-CONFIRMED per-port membership in that allocation. `status` reflects
driver outcomes only and is never written ACTIVE before the hardware confirms,
closing the gap where a vlan_assignments row alone claimed a VLAN the hardware
never took.

`intended` mirrors l1_connection_assignments.intended (issue #369): the direction
(ACTIVE for join, RELEASED for leave) the row's last write was attempting, so the
retry channels reattempt each FAILED row in its own direction.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l2_port_assignment import L2PortAssignment
from app.services._uuid_utils import as_uuid as _as_uuid
from app.services.l1_assignment_service import get_wiring_state, hold_wiring_state
from app.services.ledger_live_key import (
    LIVE_ROW_ROUNDS,
    LiveRowWriteRefused,
    insert_live_row,
    lose_round_on_unique_refusal,
)
from app.services.wiring_claim import (
    ParkHolds,
    WiringRowClaims,
    claim_budget,
    claim_is_live,
    claim_write_clauses,
    direction_guarded_values,
    park_hold_stamp,
    unclaimed,
)
from app.services.wiring_due import frozen_build_failure_values, tick_would_drive

logger = logging.getLogger(__name__)

# The nil-UUID allocation placeholder of a join that never resolved an allocation.
_NIL = uuid.UUID(int=0)

# Reason the terminal teardown parks a FAILED intended-ACTIVE membership under (issue
# #1501), the route_service.TEARDOWN_PENDING_REMOVAL mirror: a join that did not
# confirm may still have landed (a timed-out driver call), so at teardown the row flips
# to intended RELEASED and is removed from its allocation's VLAN, and, should that
# fail, the release-direction retry channels finish it. Outside the non-retryable
# prefixes.
TEARDOWN_PENDING_VLAN_REMOVAL = "reservation ended; pending VLAN removal"

# The L2 analogue of l1_assignment_service.FROZEN_BUILD_PENDING_RELEASE (issue #461):
# a successful add_to_vlan whose reservation froze mid-flight is parked FAILED
# intended RELEASED under this reason so the release-direction retry channels drive
# the remove_from_vlan. Deliberately outside the non-retryable prefixes.
FROZEN_JOIN_PENDING_REMOVAL = "join landed after wiring freeze; pending removal"

# Issue #479: a FROZEN reservation's stale ACTIVE membership discovered at record time
# is parked under this reason. Unlike L1's record-time supersession (issue #461), the
# row is NOT flipped straight to RELEASED: a successful add_to_vlan proves nothing
# about whether the stale membership left the hardware (memberships can coexist on a
# port), so the release-direction retry channels own the settlement, usually via the
# supersede_l2_release_if_reclaimed no-driver path once the superseding reservation's
# ACTIVE row exists; the retry pass then releases the settled rows' orphaned
# allocations. Deliberately outside the non-retryable prefixes.
STALE_JOIN_SUPERSEDED_PENDING_REMOVAL = (
    "superseded at record time by another reservation's membership; pending removal"
)

# Issue #1413: a join whose allocation is no longer ACTIVE when its membership would be
# recorded, and whose add was then undone (or needed no undo), is failed under this
# reason, intended ACTIVE, still pointing at the released allocation; the build retry
# resolves a fresh allocation on a later pass (wiring_retry_service._reattempt_l2_rows).
# A row that owed such an undo is turned back into this state once its removal
# succeeds (settle_undone_join). The define pre-pass parks the joins of a switch whose
# definition lost to a release under it too. Deliberately outside the non-retryable
# prefixes.
JOIN_LOST_ALLOCATION_RELEASED = (
    "VLAN allocation released before the join was recorded; pending re-allocation"
)

# The log action of a join failed under JOIN_LOST_ALLOCATION_RELEASED.
JOIN_LOST_ACTION = "l2_join_lost_to_allocation_release"

# Issue #1413: a lost join whose add_to_vlan may be on the port and whose undo (a
# remove_from_vlan of that port from the released allocation's number) did not
# succeed is recorded FAILED intended RELEASED under this reason, still pointing at the
# released allocation, so that number stays tracked until a removal succeeds. The
# release-direction retry channels drive that removal; its success turns the row back
# into a pending join (settle_undone_join) instead of releasing it, unless the
# reservation is frozen. A later release-direction failure write keeps this reason, so
# the fact is not lost to a driver error. Outside the non-retryable prefixes.
JOIN_UNDO_PENDING_REMOVAL = (
    "VLAN allocation released after the join was driven; pending removal from its number"
)

# A pending join whose port joins on another allocation of the reservation is parked
# FAILED intended RELEASED under this reason, on the allocation it names, and the join
# gets a row of its own (`_pending_join_elsewhere`): the pending join may be the only
# record of a removal its port owed before a failed re-add wrote on the row. The
# release-direction retry channels drive the removal. Outside the non-retryable prefixes.
JOIN_MOVED_PENDING_REMOVAL = (
    "the port joins on another VLAN allocation; pending removal from this one"
)

# Issue #2176: a row that owes the removal of a join that landed on its own number, or may
# have, of a port the reservation is joined on through another allocation: a retry's add
# that landed after its row was parked (`record_l2_membership_active`), and a pending join
# settled beside an ACTIVE row of its port (`settle_pending_join_beside_an_active_row`, or
# the save that drops the port). Judged by its own number alone, as a row of a landed add
# is (`_own_number_pending_removal`), and driven by the terminal teardown too. Outside the
# non-retryable prefixes. A removal that fails with a pinned non-retryable reason is
# recorded as that reason followed by "; " and this one (`_landed_join_failure`), so the
# row keeps both: no tick selects it, and every rule of this reason still applies to it.
# `owes_a_landed_join` and `_owes_landed_join` recognise either form.
LANDED_JOIN_PENDING_REMOVAL = (
    "the port's join on this VLAN allocation landed or may have landed; "
    "pending removal from its number"
)
PINNED_LANDED_JOIN_ENDING = f"; {LANDED_JOIN_PENDING_REMOVAL}"


# Issue #2009, the route_service.KEY_PIN_ORDER shape for L2: the one order the live rows
# of one port (reservation, switch, port) are ranked in wherever a reader or a key-based
# writer takes one of them. Since issue #2029 `uq_l2_live_per_res_switch_port_vlan` holds
# each (reservation, switch, port, allocation) key to one live row, and migration 0030
# settled the keys that held more; rows of one port on two allocations stay legal (the
# owner's decision on #2029), and the writers keep one row per port as before, so a pick
# meets more than one row only when two writers racing on one port named two
# allocations. This order decides which one is meant: the ACTIVE row, then a FAILED row,
# then a row in any other status, by an explicit rank rather than the string order of the
# status names; rows of one rank oldest first by `created_at`, then by `id`, which is
# unique, so the same row is taken on every run. A writer that names an allocation puts
# the port's row on it first (`_allocation_first`).
ROW_STATUS_RANK = case({"ACTIVE": 0, "FAILED": 1}, value=L2PortAssignment.status, else_=2)
KEY_ROW_ORDER = (ROW_STATUS_RANK, L2PortAssignment.created_at.asc(), L2PortAssignment.id.asc())

# What one round of an L2 key writer answers when it lost to a concurrent writer of the
# key (issue #2029): a unique index refused its insert, or its move of a row onto an
# allocation. The session is rolled back and the writer goes round again.
_ROUND_LOST = object()


def _allocation_first(vlan_uuid: uuid.UUID | None) -> tuple:
    """ORDER BY terms that put the port's row on allocation `vlan_uuid` before its rows
    on other allocations (issue #2029); nothing when no allocation is given. The L2 key
    of the one-live-row index includes the allocation, so a writer that names one
    writes on that key's row when the port has one, and never moves another row of the
    port onto it, which the index would refuse. With one live row per port, the order
    is `KEY_ROW_ORDER` unchanged."""
    if vlan_uuid is None:
        return ()
    return (L2PortAssignment.vlan_assignment_id != vlan_uuid,)


def _owes_undo(model=L2PortAssignment):
    """SQL: the row owes the removal of a lost join's add (JOIN_UNDO_PENDING_REMOVAL)."""
    return (
        (model.status == "FAILED")
        & (model.intended == "RELEASED")
        # coalesce keeps the predicate two-valued for a NULL reason, so its negation holds.
        & (func.coalesce(model.last_error, "") == JOIN_UNDO_PENDING_REMOVAL)
    )


def _owes_removal(model=L2PortAssignment):
    """SQL: the row owes the removal of its port from its own allocation's number: it is
    FAILED and intended RELEASED, whatever its reason (a failed leave, a parked stale or
    teardown build, a frozen join, a lost join's owed undo). Issue #2132: such a row is
    the only record that the removal is still owed, so it keeps its allocation until the
    removal succeeds or is settled; no writer moves it onto another allocation or turns
    it into a join there (`_may_serve_allocation`)."""
    return (model.status == "FAILED") & (model.intended == "RELEASED")


def _may_serve_allocation(vlan_uuid: uuid.UUID | None, *, release: bool = False):
    """SQL: a live row of a port that a writer naming allocation `vlan_uuid` may write on
    (issue #2132): the port's row on that allocation, or a row on another allocation that
    does not owe a removal (`_owes_removal`), which is an ACTIVE row or a pending join.
    With no allocation named (a build that never resolved one), only a row that does not
    owe a removal. A writer that finds no such row inserts its own row on `vlan_uuid`, so
    the port then holds the owed removal on its allocation beside this write's row on
    another one (the one-live-row key includes the allocation, WIRE-LEDGER-3). A pending
    join on another allocation that is still ACTIVE is offered here but never moved: the
    writer asks `_pending_join_elsewhere` and leaves it on its allocation.

    `release` True is a release-direction failure written by key that names
    `vlan_uuid`: on another allocation it may take only a pending join (FAILED intended
    ACTIVE), never an ACTIVE row, since that row records the port's membership in its
    own allocation's number, and moving it onto `vlan_uuid` as an owed removal would leave
    that membership with no row. The failure is then recorded on a row of its own on
    `vlan_uuid`, beside the ACTIVE row. With no allocation named, `release` changes
    nothing (such a write keeps the row's allocation)."""
    if vlan_uuid is None:
        return ~_owes_removal()
    on_allocation = L2PortAssignment.vlan_assignment_id == vlan_uuid
    if release:
        return on_allocation | (
            (L2PortAssignment.status == "FAILED") & (L2PortAssignment.intended == "ACTIVE")
        )
    return on_allocation | ~_owes_removal()


def _names_an_active_allocation():
    """SQL: the row's own allocation exists and is ACTIVE."""
    from app.models.vlan_assignment import VlanAssignment

    return (
        select(VlanAssignment.id)
        .where(
            VlanAssignment.id == L2PortAssignment.vlan_assignment_id,
            VlanAssignment.status == "ACTIVE",
        )
        .correlate(L2PortAssignment)
        .exists()
    )


def _is_pending_join_elsewhere(vlan_uuid: uuid.UUID):
    """SQL: the row is a pending join (FAILED intended ACTIVE) on an ACTIVE allocation
    other than `vlan_uuid`, the row `_pending_join_elsewhere` describes."""
    return (
        (L2PortAssignment.status == "FAILED")
        & (L2PortAssignment.intended == "ACTIVE")
        & (L2PortAssignment.vlan_assignment_id != vlan_uuid)
        & _names_an_active_allocation()
    )


async def _pending_join_elsewhere(
    db: AsyncSession, row_id: uuid.UUID, vlan_uuid: uuid.UUID
) -> uuid.UUID | None:
    """The allocation this row names when it is a pending join (FAILED intended ACTIVE)
    on an ACTIVE allocation other than `vlan_uuid`; None for every other row.

    A writer that names `vlan_uuid` never moves such a row (WIRE-LEDGER-3). A port that
    joins again on the allocation its owed row names writes on that same row, so after a
    failed re-add the pending join is the only record of the removal that was owed, and
    the row does not say whether it carries one. A join-direction writer parks it as an
    owed removal (`_park_moved_join`) and records its own row on `vlan_uuid`; a release
    failure leaves it as it is and records its own row.

    A pending join on a RELEASED allocation carries none, so it is moved as before: an
    allocation is not released while a FAILED row names it (WIRE-VLAN-4), and a lost
    join whose undo succeeded is exactly such a row. (For one an earlier release left, the
    row does not record whether it owed a removal.) Nor does one on the nil placeholder
    or on an allocation that no longer exists, which name no number.

    One statement on the ledger as it stands, never on the session's loaded copy. The
    failure writer asks it of a row whose lock it holds (nothing on SQLite), so the row
    does not change before the write. The two join paths hold no lock on the row, so
    `_find_reusable_failed` answers it in the statement that reads the row: a second read
    could find the row already joined or released, and the join would then be recorded on
    no row."""
    result = await db.execute(
        select(L2PortAssignment.vlan_assignment_id).where(
            L2PortAssignment.id == row_id, _is_pending_join_elsewhere(vlan_uuid)
        )
    )
    return result.scalar_one_or_none()


async def _park_moved_join(
    db: AsyncSession,
    row_id: uuid.UUID,
    allocation_id: uuid.UUID,
    *,
    reason: str = JOIN_MOVED_PENDING_REMOVAL,
) -> bool:
    """Park a pending join as an owed removal, in the caller's transaction (no commit);
    True when the row was still that pending join: the one `_pending_join_elsewhere` found,
    or one beside an ACTIVE row of its port (`settle_pending_join_beside_an_active_row`,
    whose allocation may be RELEASED).

    One compare-and-swap UPDATE: FAILED intended RELEASED on the allocation it names,
    attempts 0 (the release direction has not failed yet), `reason` in place of any reason
    (a pinned one was a join's failure, not a removal's), its claim cleared as every park of
    a build row clears it (WIRE-CLAIM-2). A writer of a join commits it with the insert of
    the join's own row, so no commit holds one without the other.

    The retry drives the removal, so after a join that landed; by decision the save does not
    drive it before the join, and relies on the driver contract for that order
    (docs/DRIVERS.md, "A removal touches only the VLAN it names", issue #2202). A retry's
    add that was in flight on this allocation when the claim was cleared, and that then
    succeeds, leaves the row owing the removal its landed add needs, under
    LANDED_JOIN_PENDING_REMOVAL (`record_l2_membership_active` compares the direction of
    the retry's own row)."""
    result = await db.execute(
        update(L2PortAssignment)
        .where(
            L2PortAssignment.id == row_id,
            L2PortAssignment.status == "FAILED",
            L2PortAssignment.intended == "ACTIVE",
            L2PortAssignment.vlan_assignment_id == allocation_id,
        )
        .values(
            intended="RELEASED",
            attempts=0,
            last_error=reason,
            claimed_until=None,
        )
        .execution_options(synchronize_session=False)
    )
    return (result.rowcount or 0) == 1


def _log_moved_join_parked(row: L2PortAssignment, parked_on: uuid.UUID) -> None:
    """One WARNING line after the commit that parked a pending join on `parked_on` beside
    `row`, the port's row on the allocation its join names now."""
    logger.warning(
        "Port %s of reservation %s on switch %s joins on allocation %s; its pending join "
        "on allocation %s is parked FAILED intended RELEASED for the release retry channel",
        row.port,
        row.reservation_id,
        row.switch_device_id,
        row.vlan_assignment_id,
        parked_on,
        extra={
            "action": "l2_moved_join_parked",
            "reservation_id": str(row.reservation_id),
            "vlan_assignment_id": str(parked_on),
        },
    )


# The reasons of a row parked for an add known to have landed on its own number, after it
# could no longer be recorded ACTIVE. No build failure is written over such a row.
_LANDED_ADD_REASONS = (FROZEN_JOIN_PENDING_REMOVAL, JOIN_UNDO_PENDING_REMOVAL)

# LANDED_JOIN_PENDING_REMOVAL is not one of them: on a live reservation a failed re-add on
# the row's allocation is still recorded over it, as over an ordinary owed row, and the port
# then has a pending join there, which the retry drives.


def _landed_add_pending_removal(model=L2PortAssignment):
    """SQL: a release-direction row parked for an add known to have landed on the row's
    own number, after it could no longer be recorded ACTIVE: a join recorded on a
    frozen reservation (FROZEN_JOIN_PENDING_REMOVAL) or a lost join whose undo did not
    succeed (JOIN_UNDO_PENDING_REMOVAL). The frozen park leaves such a row as it is
    (issue #1413)."""
    return _owes_removal(model) & func.coalesce(model.last_error, "").in_(_LANDED_ADD_REASONS)


def owes_a_landed_join(last_error: str | None) -> bool:
    """True when an owed row's reason is LANDED_JOIN_PENDING_REMOVAL, alone or after the
    pinned reason of a removal that failed (issue #2176)."""
    return (last_error or "").endswith(LANDED_JOIN_PENDING_REMOVAL)


def _owes_landed_join(model=L2PortAssignment):
    """SQL: a release-direction row whose reason `owes_a_landed_join` recognises. The last
    characters are compared with `substr` and `=`, never LIKE, which ignores case on SQLite
    (wiring_due); of a reason shorter than the constant this takes at most the whole text."""
    reason = func.coalesce(model.last_error, "")
    ending = func.substr(reason, func.length(reason) - len(LANDED_JOIN_PENDING_REMOVAL) + 1)
    return _owes_removal(model) & (ending == LANDED_JOIN_PENDING_REMOVAL)


def _landed_join_failure(last_error: str) -> str:
    """The reason a row that owes a landed join's removal carries after a removal of it
    failed with `last_error`: LANDED_JOIN_PENDING_REMOVAL alone when the failure is
    retryable, so the tick selects the row, and otherwise the pinned reason followed by it."""
    from app.services.wiring_retry_service import is_retryable_failure

    if is_retryable_failure(last_error):
        return LANDED_JOIN_PENDING_REMOVAL
    return f"{last_error}{PINNED_LANDED_JOIN_ENDING}"


def _own_number_pending_removal(model=L2PortAssignment):
    """SQL: a release-direction row that supersede_l2_release_if_reclaimed judges by its own
    number only: one parked for a landed add (issue #1413), or one that owes a landed join's
    removal (issue #2176)."""
    return _landed_add_pending_removal(model) | _owes_landed_join(model)


async def membership_owes_undo(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
) -> bool:
    """True when this reservation's row for the port owes the removal of a lost join's
    add (issue #1413). The apply does not drive a new add_to_vlan for such a port: the
    row cannot take a new allocation until the old number is removed, the same
    predicate record_l2_membership_active's FAILED flip refuses on."""
    result = await db.execute(
        select(L2PortAssignment.id).where(
            L2PortAssignment.reservation_id == _as_uuid(reservation_id),
            L2PortAssignment.switch_device_id == _as_uuid(switch_device_id),
            L2PortAssignment.port == port,
            _owes_undo(),
        )
    )
    return result.first() is not None


async def port_holds_number_live(
    db: AsyncSession, switch_device_id: uuid.UUID | str, port: str, vlan_id: int
) -> bool:
    """True when an ACTIVE membership on this (switch, port), of any reservation, sits on
    an ACTIVE allocation holding `vlan_id` (issue #1413): the port is then a member of
    that number legitimately, and a lost join's undo must not remove it."""
    from app.models.vlan_assignment import VlanAssignment

    result = await db.execute(
        select(L2PortAssignment.id)
        .join(VlanAssignment, VlanAssignment.id == L2PortAssignment.vlan_assignment_id)
        .where(
            L2PortAssignment.switch_device_id == _as_uuid(switch_device_id),
            L2PortAssignment.port == port,
            L2PortAssignment.status == "ACTIVE",
            VlanAssignment.status == "ACTIVE",
            VlanAssignment.vlan_id == vlan_id,
        )
    )
    return result.first() is not None


async def settle_undone_join(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
    *,
    vlan_assignment_id: uuid.UUID | str,
) -> bool:
    """After a successful remove_from_vlan, turn a row that owed a lost join's undo back
    into a pending join; True when it did (issue #1413).

    One UPDATE matching this reservation's row for the port while it owes the undo, on
    the allocation the removal drove (`vlan_assignment_id`), and the reservation is not
    frozen (read in the same statement): it becomes FAILED intended ACTIVE, attempts 0,
    JOIN_LOST_ALLOCATION_RELEASED, its claim cleared, still on the released allocation,
    so the build retry re-resolves a fresh one on a later pass. False (nothing written,
    the session rolled back) for any other row, which the caller hands to
    release_l2_membership with the same allocation, and for a frozen reservation,
    whose join is not redone. A row that owes the undo on ANOTHER allocation (another
    writer moved it after the caller planned its removal) is not taken: the removal
    the caller drove was not the one that row owes.

    Issue #2132: nor is a row whose port already holds another live row of the
    reservation in the join direction (an ACTIVE row, or a FAILED intended-ACTIVE
    pending join): the port's join is tracked by that row already, so this row is
    released by the caller instead of becoming a second join of one port.
    """
    from sqlalchemy.orm import aliased

    from app.services.wiring_due import reservation_frozen

    sibling = aliased(L2PortAssignment)
    join_tracked = (
        select(sibling.id)
        .where(
            sibling.reservation_id == L2PortAssignment.reservation_id,
            sibling.switch_device_id == L2PortAssignment.switch_device_id,
            sibling.port == L2PortAssignment.port,
            sibling.id != L2PortAssignment.id,
            (sibling.status == "ACTIVE")
            | ((sibling.status == "FAILED") & (sibling.intended == "ACTIVE")),
        )
        .exists()
    )
    result = await db.execute(
        update(L2PortAssignment)
        .where(
            L2PortAssignment.reservation_id == _as_uuid(reservation_id),
            L2PortAssignment.switch_device_id == _as_uuid(switch_device_id),
            L2PortAssignment.port == port,
            L2PortAssignment.vlan_assignment_id == _as_uuid(vlan_assignment_id),
            _owes_undo(),
            ~reservation_frozen(L2PortAssignment),
            ~join_tracked,
        )
        .values(
            intended="ACTIVE",
            attempts=0,
            last_error=JOIN_LOST_ALLOCATION_RELEASED,
            claimed_until=None,
        )
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) != 1:
        await db.rollback()
        return False
    await db.commit()
    logger.info(
        "Removed the port of a lost join from its released VLAN number for switch %s "
        "port %s, reservation %s; pending re-allocation",
        switch_device_id,
        port,
        reservation_id,
    )
    return True


async def _find_active(
    db: AsyncSession, switch_uuid: uuid.UUID, port: str, vlan_assignment_id: uuid.UUID
) -> L2PortAssignment | None:
    result = await db.execute(
        select(L2PortAssignment).where(
            L2PortAssignment.switch_device_id == switch_uuid,
            L2PortAssignment.port == port,
            L2PortAssignment.vlan_assignment_id == vlan_assignment_id,
            L2PortAssignment.status == "ACTIVE",
        )
    )
    return result.scalar_one_or_none()


async def _find_reusable_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    switch_uuid: uuid.UUID,
    port: str,
    prefer_allocation: uuid.UUID,
) -> tuple[L2PortAssignment | None, uuid.UUID | None]:
    """This reservation's non-RELEASED (FAILED) membership row for a port, if any, and the
    allocation it names when it is a pending join the caller must park instead of moving
    (`_pending_join_elsewhere`), else None. Both come from one statement, so a row that
    another pass joins, releases, or moves after it is no longer the one judged, and the
    caller's park or flip, which compares the values read here, matches nothing.

    The candidate a successful (re)join flips ACTIVE in place. RELEASED rows are
    excluded so a torn-down membership is never resurrected. Keyed on (reservation,
    switch, port), NOT vlan_assignment_id: a re-save can reallocate the fabric's VLAN
    number, so the failed row's stored allocation may differ from the current one; the
    membership identity a reservation owns is the physical (switch, port). Of two
    FAILED rows the first in `KEY_ROW_ORDER`, the oldest (issue #2009). Issue #2029:
    a FAILED row on `prefer_allocation` comes first (`_allocation_first`), so the flip
    or park that names it writes that row in place instead of moving another row of the
    port onto it. Issue #2132: a row on another allocation that owes a removal from its
    own (`_owes_removal`) is never offered (`_may_serve_allocation`): the flip or park
    then writes a row of its own, and the owed removal keeps its row. A pending join on
    another ACTIVE allocation is offered, and the writer parks it instead of moving it.
    """
    # Refreshed, not the copy an earlier step of the switch walk left in the session: the
    # writers compare the allocation read here.
    result = await db.execute(
        select(L2PortAssignment, _is_pending_join_elsewhere(prefer_allocation))
        .where(
            L2PortAssignment.reservation_id == reservation_id,
            L2PortAssignment.switch_device_id == switch_uuid,
            L2PortAssignment.port == port,
            L2PortAssignment.status == "FAILED",
            _may_serve_allocation(prefer_allocation),
        )
        .order_by(*_allocation_first(prefer_allocation), *KEY_ROW_ORDER)
        .execution_options(populate_existing=True)
    )
    found = result.first()
    if found is None:
        return None, None
    row, joins_elsewhere = found
    return row, row.vlan_assignment_id if joins_elsewhere else None


def _log_frozen_join_undo_failed(
    res_uuid: uuid.UUID,
    switch_uuid: uuid.UUID,
    port: str,
    vlan_uuid: uuid.UUID,
    error_class: str | None,
) -> None:
    """One ERROR line for a frozen join's undo that did not remove its add (issue
    #1413): it answered False (`error_class` None) or ended by an exception, named by
    its class only."""
    logger.error(
        "Undo of the frozen join of reservation %s on switch %s port %s failed%s; "
        "the port stays in allocation %s's number with no row naming it",
        res_uuid,
        switch_uuid,
        port,
        f" ({error_class})" if error_class else "",
        vlan_uuid,
        extra={
            "action": "l2_frozen_join_undo_failed",
            "error_class": error_class,
            "reservation_id": str(res_uuid),
            "vlan_assignment_id": str(vlan_uuid),
        },
    )


async def record_l2_membership_active(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    vlan_assignment_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
    *,
    row_id: uuid.UUID | None = None,
    claims: WiringRowClaims | None = None,
    undo_lost_join: Callable[[], Awaitable[bool]] | None = None,
) -> L2PortAssignment | None:
    """Insert an ACTIVE membership after a successful add_to_vlan.

    Idempotent under redelivery: an existing ACTIVE row for the same (switch, port,
    allocation) short-circuits, and a concurrent join that claims the port first trips
    the active-unique index, whereupon we roll back and return the winner's row. A prior
    FAILED row for this reservation's (switch, port) is flipped ACTIVE in place rather
    than duplicated. Mirrors record_l1_connect, including its record-time freeze
    re-check (issue #461, the #412 discipline): a join whose reservation froze while
    the driver call was in flight must not be recorded ACTIVE (the terminal teardown
    has already snapshotted the ledger), so it is parked FAILED intended RELEASED
    (FROZEN_JOIN_PENDING_REMOVAL) for the release-direction retry channels, which run
    while frozen and drive the remove_from_vlan.

    Issue #1413: before the ACTIVE write (the FAILED flip or the insert) the allocation
    row is locked FOR SHARE while it is ACTIVE (vlan_service.hold_active_allocation),
    and the lock is held to this call's commit, so a release of the allocation either
    waits for that commit and then sees the membership, or committed first and this
    join loses. A join that loses, its allocation RELEASED or absent, is rolled back
    (the other reservations' rows parked above are not written), one line is logged
    with the action JOIN_LOST_ACTION, and then `undo_lost_join` is awaited, when given:
    the caller's removal of the port from the number its add_to_vlan used, answering
    True when the port is known not to be left in that number (removed, or held there
    by a live membership) and False otherwise. The row is then failed through
    record_l2_failed, the allocation it used kept on the row, one attempt: with no undo
    or an undo that answered True, intended ACTIVE under JOIN_LOST_ALLOCATION_RELEASED
    (the build retry re-allocates it); with an undo that answered False or raised
    (an Exception or asyncio.CancelledError, the session rolled back first), intended
    RELEASED under JOIN_UNDO_PENDING_REMOVAL (the removal is still owed), and the
    exception from the undo is raised again after that write; if that write itself
    raises an Exception, one line is logged with the action
    `l2_join_undo_owed_write_failed` and the class name, and the undo's exception is
    the one raised. GeneratorExit, KeyboardInterrupt, and SystemExit from the undo are
    not caught and write nothing. The owed write runs after the undo, not before it, so
    a process that dies inside the undo writes nothing. `row_id` and `claims` are the
    retry channel's, used for that failure write (the row-identity
    compare-and-swap of WIRE-LEDGER-8) and, `row_id` alone, for the FAILED flip's
    direction, below; the reconcile passes neither and the write is
    the key-based upsert. The returned row is that failure write's. The existing-ACTIVE
    short-circuit and the frozen park above take no allocation lock: neither writes an
    ACTIVE row. The frozen-holder park of issue #479 reads the other reservations'
    ACTIVE rows on the port FOR UPDATE, in id order, before any allocation lock.

    Issue #2132: the FAILED flip and the frozen park never take a row on another
    allocation that owes a removal from its own (FAILED intended RELEASED, whatever its
    reason, `_may_serve_allocation`): moving it to this join's allocation would leave its
    number untracked. Such a row is not offered to either (`_find_reusable_failed`), and
    with no other FAILED row of the port this join records a row of its own (the ACTIVE
    insert, or the frozen park's insert), beside the owed removal. A row that became one
    after it was read is refused by the flip's UPDATE, and the call goes round (a lost
    round) to record the join on a row of its own.

    Neither moves a pending join off another ACTIVE allocation (`_pending_join_elsewhere`):
    a failed re-add may have written it over an owed removal. It is parked there as an
    owed removal (`_park_moved_join`), in the one transaction that inserts this join's own
    row. The statement that reads the row also judges it (`_find_reusable_failed`), so a
    row that is no longer that pending join at the park (joined, released, parked, or
    moved since) is a lost round, and so is a row still FAILED that names another
    allocation at the flip than the one read. A flip that finds its row ACTIVE or RELEASED
    answers that row as it stands (WIRE-LEDGER-2).

    Given a retry's `row_id`, the FAILED flip takes that row only while it is still
    intended ACTIVE, compared in the flip's own UPDATE. The pass claimed it as a pending
    join, so intended RELEASED means another writer parked it while the add was on the
    wire: a save that joined the port on another allocation (`_park_moved_join`) or that
    dropped it (`park_stale_l2_build`). The add landed, so the removal the row owes is the
    one now needed: the row goes on owing it, under LANDED_JOIN_PENDING_REMOVAL in place of
    the park's reason or a failed removal's (one UPDATE that matches the row only while it
    owes a removal on this allocation; JOIN_UNDO_PENDING_REMOVAL and
    FROZEN_JOIN_PENDING_REMOVAL are kept), so it is not settled without that removal unless
    the port holds its number live, and one line is logged with the action
    `l2_join_left_parked_row`. Only the direction is compared, not the claim: a success
    whose claim was cleared or taken over is still recorded on a row that intends the join
    (WIRE-CLAIM-8). Any other row, and every row of a save (no `row_id`), is flipped
    whatever its direction, since joining a port again on the allocation its owed row names
    is what makes that row the join.

    The FAILED flip never takes a row that owes a lost join's undo
    (JOIN_UNDO_PENDING_REMOVAL): moving it to this join's allocation would leave the old
    number untracked. A flip refused on such a row of this same allocation returns the
    row as it is; the apply does not drive an add for such a port at all
    (membership_owes_undo). The frozen park leaves such a row as it is too, and also a
    row an earlier frozen join parked (FROZEN_JOIN_PENDING_REMOVAL): its one UPDATE
    matches the row only while it is FAILED and is not parked for an add known to have
    landed on its own number. On a miss the key's first live row in `KEY_ROW_ORDER`
    (issue #2009) is read again, refreshed: gone
    (released since it was read), a fresh FROZEN_JOIN_PENDING_REMOVAL row records this
    join; still there (parked for a landed add, or recorded ACTIVE by another pass), it
    is left as it is, one line is logged (`l2_frozen_join_left_owed_row` or
    `l2_frozen_join_left_live_row`), and, after the commit, `undo_lost_join` removes
    this join's add at once, its live-holder check first. An undo that answers False,
    or ends by any exception (a BaseException, the class name only), logs
    `l2_frozen_join_undo_failed`; the exception goes on, and the row is unchanged.

    Issue #2029: the key of the one-live-row index (`uq_l2_live_per_res_switch_port_vlan`,
    WIRE-LEDGER-3) is (reservation, switch, port, allocation). The FAILED row the flip and
    the frozen park take is this allocation's when the port has one (`_allocation_first`),
    so neither moves another row of the port onto an allocation that already has one. A
    write of this call that a unique index refuses (the ACTIVE insert, the frozen park's
    insert, the flip, or the frozen park's move onto this allocation, refused because
    another writer committed a live row of the key since this call's reads) rolls the
    session back, the other reservations' rows parked above with it, and the call goes
    round again, a lost round, against the key as it now stands: an ACTIVE winner is
    returned by the existing-ACTIVE short-circuit, a FAILED winner is flipped ACTIVE by
    the compare-and-swap, and on a frozen reservation it is parked. At most
    `LIVE_ROW_ROUNDS` rounds; then `LiveRowWriteRefused` is raised, nothing written. A
    round that reaches the undo of a lost join, or of a frozen join left beside a parked
    row, ends the call, so no undo runs twice. Before #2029 a refused ACTIVE insert
    answered the pair's ACTIVE row, None when the winner was a FAILED row of the key, and
    the join was then recorded nowhere.
    """
    res_uuid = _as_uuid(reservation_id)
    vlan_uuid = _as_uuid(vlan_assignment_id)
    switch_uuid = _as_uuid(switch_device_id)
    for _round in range(LIVE_ROW_ROUNDS):
        row = await _record_l2_membership_active_once(
            db,
            res_uuid,
            vlan_uuid,
            switch_uuid,
            port,
            row_id=row_id,
            claims=claims,
            undo_lost_join=undo_lost_join,
        )
        if row is not _ROUND_LOST:
            return row
    raise LiveRowWriteRefused("L2 join write lost to a concurrent writer on every round")


async def _record_l2_membership_active_once(
    db: AsyncSession,
    res_uuid: uuid.UUID,
    vlan_uuid: uuid.UUID,
    switch_uuid: uuid.UUID,
    port: str,
    *,
    row_id: uuid.UUID | None,
    claims: WiringRowClaims | None,
    undo_lost_join: Callable[[], Awaitable[bool]] | None,
) -> L2PortAssignment | None | object:
    """One round of `record_l2_membership_active` (see its docstring): the row it
    answers, or `_ROUND_LOST` when a write lost to a concurrent writer of the key and the
    session was rolled back (issue #2029)."""
    # Held to this round's commit or rollback, before any ledger read (WIRE-LEDGER-4).
    frozen = await hold_wiring_state(db, res_uuid)
    existing = await _find_active(db, switch_uuid, port, vlan_uuid)
    if existing is not None:
        # Nothing is written: end the transaction so the wiring state is not held.
        await db.commit()
        return existing

    # Issue #479: another reservation's ACTIVE membership on this (switch, port)
    # whose reservation's wiring is FROZEN is provably stale: the freeze lands and
    # commits before any teardown driver call (issue #461), so a frozen row is by
    # definition condemned wiring an interrupted teardown left behind. It is parked
    # FAILED intended RELEASED for the release-direction channels rather than
    # flipped RELEASED (the L1 record-time rule, whose physics does not transfer:
    # connect_ports displaces the old cross-connect, add_to_vlan displaces
    # nothing, so the membership may still exist on the hardware). Without this
    # the stale row is invisible to every convergence mechanism (retry selects
    # FAILED rows only) and misreports wiring status for its dead reservation.
    #
    # The frozen gate is load-bearing, not an optimization: an UNFROZEN
    # cross-reservation ACTIVE row can belong to the port's rightful LIVE holder
    # (this join may itself be a stale-intent build reattempt, see the issue #491
    # flaw), and port-claim exclusivity in cabling proves nothing about which
    # ledger writer is current. Those rows are left alone (the pre-#479
    # release-side FAILED-row guard covers what it covered before; an unfrozen
    # stale row left ACTIVE remains invisible, the pre-#479 status quo, traded
    # deliberately for soundness).
    # Own-reservation rows are also out of scope: the owning reconcile's remove
    # pass converges those.
    #
    # Issue #1413: read under the row lock (nothing on SQLite), so a holder's row that a
    # release holds is re-read as committed once that release commits, and a row
    # released meanwhile is not loaded and rewritten by the ORM park below. The lock is
    # taken before the allocation's share lock (hold_active_allocation), and is released
    # by this call's commit or by the rollback before a lost join's undo, never held
    # across a driver call. The rows are locked in id order (Postgres locks above the
    # sort), so two joins on one port lock its foreign rows in the same order whatever
    # plan each connection runs, and cannot deadlock on them.
    stale_result = await db.execute(
        select(L2PortAssignment)
        .where(
            L2PortAssignment.switch_device_id == switch_uuid,
            L2PortAssignment.port == port,
            L2PortAssignment.reservation_id != res_uuid,
            L2PortAssignment.status == "ACTIVE",
        )
        .order_by(L2PortAssignment.id)
        .with_for_update()
    )
    for stale in stale_result.scalars().all():
        stale_state = await get_wiring_state(db, stale.reservation_id)
        if stale_state is None or not stale_state.frozen:
            logger.warning(
                "Cross-reservation ACTIVE L2 membership of reservation %s on "
                "switch %s port %s is not frozen; leaving it untouched while "
                "reservation %s records a join on the same port",
                stale.reservation_id,
                switch_uuid,
                port,
                res_uuid,
            )
            continue
        stale.status = "FAILED"
        stale.intended = "RELEASED"
        # Fresh budget: prior attempts counted the build direction, and the usual
        # settlement (the #424 supersession) needs one tick, not a driver call.
        stale.attempts = 0
        stale.last_error = STALE_JOIN_SUPERSEDED_PENDING_REMOVAL
        # Parked for the release channel; it holds no drive claim (issue #817).
        stale.claimed_until = None
        logger.warning(
            "Parking stale ACTIVE L2 membership of frozen reservation %s on "
            "switch %s port %s FAILED intended RELEASED: reservation %s "
            "recorded a successful join on the port",
            stale.reservation_id,
            switch_uuid,
            port,
            res_uuid,
        )
    # Unlike record_l1_connect there is no flush-before-insert concern: parked rows
    # always differ from the new row in vlan_assignment_id (allocations are
    # per-reservation), so the partial-unique index cannot collide.

    if frozen:
        # Issue #1413: why this join's allocation is not recorded, when it is not.
        left_action = None
        row, parked_on = await _find_reusable_failed(
            db, res_uuid, switch_uuid, port, prefer_allocation=vlan_uuid
        )
        if parked_on is not None:
            # The pending join keeps its allocation as an owed removal; the fresh row
            # below records this join, and both commit together.
            if not await _park_moved_join(db, row.id, parked_on):
                await db.rollback()
                return _ROUND_LOST
            row = None
        if row is not None:
            read_allocation = row.vlan_assignment_id
            # Overwrite the allocation with the one the successful join actually used,
            # so the pending remove drives the real fabric VLAN. Issue #1413: one UPDATE
            # matching the row only while it is FAILED and is not parked for an add
            # known to have landed on its own number (a lost join's owed removal, or an
            # earlier frozen join): that number has no other row to clean the port out
            # of it, so that row is left as it is.
            try:
                result = await db.execute(
                    update(L2PortAssignment)
                    .where(
                        L2PortAssignment.id == row.id,
                        L2PortAssignment.status == "FAILED",
                        ~_landed_add_pending_removal(),
                        # Issue #2132: never a row that owes a removal from another
                        # allocation, which keeps its row.
                        _may_serve_allocation(vlan_uuid),
                        # Nor a row moved since it was read above.
                        L2PortAssignment.vlan_assignment_id.in_((vlan_uuid, read_allocation)),
                    )
                    .values(
                        intended="RELEASED",
                        vlan_assignment_id=vlan_uuid,
                        last_error=FROZEN_JOIN_PENDING_REMOVAL,
                        # This write finalizes the row for the release channel (#817).
                        claimed_until=None,
                    )
                    .execution_options(synchronize_session=False)
                )
            except IntegrityError as exc:
                # Issue #2029: the move onto this allocation lost to a live row of that
                # key committed since the read; the next round parks that row.
                await lose_round_on_unique_refusal(db, exc)
                return _ROUND_LOST
            if (result.rowcount or 0) == 0:
                # The row is parked for a landed add, or moved since it was read:
                # re-read this reservation's row for the port (no write follows on
                # it), refreshing the copy the session already holds. None left
                # (released meanwhile): a fresh row records this join below. Otherwise
                # it is parked for a landed add, or another pass recorded it ACTIVE: it
                # is left as it is, never a second live row for the key, and this
                # join's add is undone after the commit. Issue #2132: a row that owes a
                # removal from another allocation is not this join's row; with only such
                # rows left, a fresh row records this join below.
                row = (
                    (
                        await db.execute(
                            select(L2PortAssignment)
                            .where(
                                L2PortAssignment.reservation_id == res_uuid,
                                L2PortAssignment.switch_device_id == switch_uuid,
                                L2PortAssignment.port == port,
                                L2PortAssignment.status != "RELEASED",
                                _may_serve_allocation(vlan_uuid),
                            )
                            .order_by(*_allocation_first(vlan_uuid), *KEY_ROW_ORDER)
                            .execution_options(populate_existing=True)
                        )
                    )
                    .scalars()
                    .first()
                )
                if row is not None and row.status == "FAILED" and row.intended == "ACTIVE":
                    # A pending join again, moved since it was read: judge it afresh.
                    await db.rollback()
                    return _ROUND_LOST
                if row is not None:
                    owes = (
                        row.status == "FAILED"
                        and row.intended == "RELEASED"
                        and row.last_error in _LANDED_ADD_REASONS
                    )
                    left_action = (
                        "l2_frozen_join_left_owed_row" if owes else "l2_frozen_join_left_live_row"
                    )
        if row is None:
            row = L2PortAssignment(
                reservation_id=res_uuid,
                vlan_assignment_id=vlan_uuid,
                switch_device_id=switch_uuid,
                port=port,
                status="FAILED",
                intended="RELEASED",
                attempts=0,
                last_error=FROZEN_JOIN_PENDING_REMOVAL,
            )
            # Issue #2029: refused when another writer committed a live row of the key
            # since the reads above; the next round parks that row.
            if not await insert_live_row(db, row, f"L2 frozen park row of switch {switch_uuid}"):
                return _ROUND_LOST
            if parked_on is not None:
                _log_moved_join_parked(row, parked_on)
        else:
            await db.commit()
        await db.refresh(row)
        if left_action is None:
            logger.warning(
                "Join for frozen reservation %s landed on switch %s port %s; "
                "parked FAILED intended RELEASED for the release retry channel",
                res_uuid,
                switch_uuid,
                port,
            )
            return row
        logger.warning(
            "Join for frozen reservation %s landed on switch %s port %s, whose row is "
            "already parked for a removal or recorded ACTIVE; the row is left as it is "
            "and this join's allocation %s is undone, not recorded",
            res_uuid,
            switch_uuid,
            port,
            vlan_uuid,
            extra={
                "action": left_action,
                "reservation_id": str(res_uuid),
                "vlan_assignment_id": str(vlan_uuid),
            },
        )
        # Issue #1413: no row can name this join's number, so its add is undone now,
        # in the caller's switch session with no lock held (the same check for a live
        # holder of the number on the port comes first, inside the undo). An undo that
        # answers False, or ends by any exception, is logged with the action
        # l2_frozen_join_undo_failed (the class name only); the exception goes on and
        # the row stays as it is.
        if undo_lost_join is None:
            return row
        try:
            undone = await undo_lost_join()
        except BaseException as exc:
            _log_frozen_join_undo_failed(res_uuid, switch_uuid, port, vlan_uuid, type(exc).__name__)
            raise
        if not undone:
            _log_frozen_join_undo_failed(res_uuid, switch_uuid, port, vlan_uuid, None)
        return row

    from app.services.vlan_service import hold_active_allocation

    if not await hold_active_allocation(db, vlan_uuid):
        await db.rollback()
        logger.warning(
            "Join for reservation %s on switch %s port %s lost to the release of VLAN "
            "allocation %s; the row is failed after the undo of its add",
            res_uuid,
            switch_uuid,
            port,
            vlan_uuid,
            extra={
                "action": JOIN_LOST_ACTION,
                "reservation_id": str(res_uuid),
                "vlan_assignment_id": str(vlan_uuid),
            },
        )

        async def _fail(undone: bool) -> L2PortAssignment | None:
            return await record_l2_failed(
                db,
                res_uuid,
                vlan_uuid,
                switch_uuid,
                port,
                1,
                JOIN_LOST_ALLOCATION_RELEASED if undone else JOIN_UNDO_PENDING_REMOVAL,
                intended="ACTIVE" if undone else "RELEASED",
                row_id=row_id,
                claims=claims,
            )

        if undo_lost_join is None:
            return await _fail(True)
        try:
            undone = await undo_lost_join()
        except (Exception, asyncio.CancelledError):
            # Issue #1413: an exception or a cancellation ending the undo may leave the
            # add on the port, so the session is rolled back (the undo may have failed
            # inside a flush or commit) and the removal is recorded as owed before the
            # exception goes on. A failure of that write is logged by class name and
            # does not replace the exception being raised. GeneratorExit,
            # KeyboardInterrupt, and SystemExit are not caught: the coroutine is being
            # closed or the process is ending, nothing may be awaited, and nothing is
            # written, as when the process dies inside the undo.
            try:
                await db.rollback()
                await _fail(False)
            except Exception as write_exc:
                logger.error(
                    "Could not record the owed removal of the lost join of reservation "
                    "%s on switch %s port %s after its undo was interrupted (%s)",
                    res_uuid,
                    switch_uuid,
                    port,
                    type(write_exc).__name__,
                    extra={
                        "action": "l2_join_undo_owed_write_failed",
                        "error_class": type(write_exc).__name__,
                        "reservation_id": str(res_uuid),
                        "vlan_assignment_id": str(vlan_uuid),
                    },
                )
            raise
        return await _fail(undone)

    reusable, parked_on = await _find_reusable_failed(
        db, res_uuid, switch_uuid, port, prefer_allocation=vlan_uuid
    )
    if parked_on is not None:
        # The pending join keeps its allocation as an owed removal; the insert below
        # records this join on a row of its own, and both commit together.
        if not await _park_moved_join(db, reusable.id, parked_on):
            await db.rollback()
            return _ROUND_LOST
        reusable = None
    if reusable is not None:
        reusable_id, read_allocation = reusable.id, reusable.vlan_assignment_id
        # A retry's own row was a pending join when the pass claimed it: intended RELEASED
        # now, another writer parked it while the add was on the wire, and the removal it
        # owes is what the landed add needs. Any other row, and every row of a save, is
        # flipped in either direction: joining the port again on the allocation its owed
        # row names is what a re-add is (one live row per key).
        still_a_join = [L2PortAssignment.intended == "ACTIVE"] if reusable_id == row_id else []
        try:
            result = await db.execute(
                update(L2PortAssignment)
                .where(
                    L2PortAssignment.id == reusable_id,
                    L2PortAssignment.status == "FAILED",
                    # Issue #1413: never move a row off the number it still owes a
                    # removal from.
                    ~_owes_undo(),
                    # Issue #2132: nor any row that owes a removal from another
                    # allocation (read again here: it may have become one since).
                    _may_serve_allocation(vlan_uuid),
                    # Nor a row moved since it was read above.
                    L2PortAssignment.vlan_assignment_id.in_((vlan_uuid, read_allocation)),
                    *still_a_join,
                )
                .values(
                    status="ACTIVE",
                    intended="ACTIVE",
                    vlan_assignment_id=vlan_uuid,
                    last_error=None,
                    released_at=None,
                    # The row is settled ACTIVE, so it holds no drive claim (issue #817).
                    claimed_until=None,
                )
            )
        except IntegrityError as exc:
            # Issue #2029: the flip lost to a live row of this key (or to another
            # reservation's ACTIVE row on the allocation) committed since the reads
            # above; the next round returns or flips that row.
            await lose_round_on_unique_refusal(db, exc)
            return _ROUND_LOST
        if result.rowcount == 0:
            # A concurrent writer (the consumer apply and either retry channel all
            # reach this function) flipped or released the row between our SELECT and
            # this UPDATE: never overwrite the winner, re-read and return its row
            # as-is. The same SQL compare-and-swap record_route_active uses, aligned
            # here by issue #817 so all three layers share one flip discipline.
            await db.rollback()
            winner = (
                await db.execute(select(L2PortAssignment).where(L2PortAssignment.id == reusable_id))
            ).scalar_one_or_none()
            if (
                winner is not None
                and winner.status == "FAILED"
                and winner.vlan_assignment_id != vlan_uuid
            ):
                # Issue #2132: the row now owes a removal from its own allocation, or was
                # moved since it was read, so it is not this join's row; the next round
                # records the join on a row of its own (or flips another row that may
                # serve it). This rollback ends the re-read's transaction, so the round is
                # lost with the session rolled back, as on every other lost round.
                await db.rollback()
                return _ROUND_LOST
            if still_a_join and winner is not None and winner.status == "FAILED":
                await db.execute(
                    update(L2PortAssignment)
                    .where(
                        L2PortAssignment.id == reusable_id,
                        L2PortAssignment.vlan_assignment_id == vlan_uuid,
                        _owes_removal(),
                        ~_landed_add_pending_removal(),
                    )
                    .values(last_error=LANDED_JOIN_PENDING_REMOVAL)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
                await db.refresh(winner)
                logger.warning(
                    "Join of reservation %s on switch %s port %s landed on allocation %s "
                    "after its row was parked; the row goes on owing the removal",
                    res_uuid,
                    switch_uuid,
                    port,
                    vlan_uuid,
                    extra={
                        "action": "l2_join_left_parked_row",
                        "reservation_id": str(res_uuid),
                        "vlan_assignment_id": str(vlan_uuid),
                    },
                )
                return winner
            logger.info(
                "stale reattempt writer skipped for switch %s port %s, reservation %s: "
                "row already flipped by a concurrent writer",
                switch_uuid,
                port,
                res_uuid,
            )
            return winner
        await db.commit()
        await db.refresh(reusable)
        logger.info(
            "Reattempt flipped FAILED to ACTIVE for switch %s port %s, reservation %s",
            switch_uuid,
            port,
            res_uuid,
        )
        return reusable

    row = L2PortAssignment(
        reservation_id=res_uuid,
        vlan_assignment_id=vlan_uuid,
        switch_device_id=switch_uuid,
        port=port,
        status="ACTIVE",
        intended="ACTIVE",
    )
    # Refused when a concurrent join recorded this allocation's membership first, or
    # when another writer committed a live row of this key since the reads above (issue
    # #2029); the next round returns an ACTIVE winner and flips a FAILED one.
    if not await insert_live_row(db, row, f"L2 join row of switch {switch_uuid}"):
        return _ROUND_LOST
    await db.refresh(row)
    if parked_on is not None:
        _log_moved_join_parked(row, parked_on)
    logger.info(
        "Recorded ACTIVE L2 membership for switch %s port %s, reservation %s",
        switch_uuid,
        port,
        res_uuid,
    )
    return row


async def release_l2_membership(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
    *,
    expected_vlan_assignment_id: uuid.UUID | str | None = None,
    removal_driven: bool = True,
    row_id: uuid.UUID | None = None,
) -> L2PortAssignment | None:
    """Flip this reservation's ACTIVE (or retried-FAILED) membership for a port to RELEASED.

    Returns the released row, or None if no matching row (already released, or never
    recorded). Keyed on (reservation, switch, port) so a teardown only releases what this
    reservation holds. Matches status ACTIVE or FAILED (excludes RELEASED): a FAILED row
    here is a disconnect attempt that did not confirm success (intended RELEASED),
    reattempted through the retry channel; a successful reattempt flips it RELEASED in
    place. The release-side mirror of record_l2_membership_active's reusable-FAILED flip.

    Issue #1413: the row is read `FOR UPDATE` (nothing on SQLite), so the write lands on
    the row as it stands to the commit and never on one released meanwhile, and a keyed
    writer that also reads under the lock waits for this commit.

    `expected_vlan_assignment_id` (issue #1413) is the allocation the caller acted on:
    the one whose number a successful remove_from_vlan drove (`removal_driven` True),
    or, for a settlement with no driver call (`removal_driven` False), the allocation
    of the row the caller read, the nil placeholder included. None means not given, and
    nothing is compared. Given, a row on any other allocation, FAILED or ACTIVE, is not
    released (None comes back and nothing is written): another writer moved the row
    after the caller planned, so a FAILED row's own removal or join is still pending (a
    removal is idempotent), and an ACTIVE row records a membership in another number,
    which on a device that keeps one membership per number the removal did not touch.

    `removal_driven` False (a settlement with no driver call) also requires the row to
    be FAILED: nothing was removed, so a row another pass recorded ACTIVE since is a
    live membership and is not released. After a removal (`removal_driven` True) an
    ACTIVE row on the expected allocation is released, the ordinary leave.

    Issue #2009: of the rows those filters admit, the first in `KEY_ROW_ORDER` (the ACTIVE
    row, then the oldest), and only that row is locked (`LIMIT 1`).

    `row_id` (issue #2092) is the row the caller checked: given, only that row of the port
    is admitted, so on a port holding two live rows (since #2029 only on two allocations)
    the write never lands on the other one, which the caller did not check and another
    pass may hold a claim on. None means not given, and the key's order picks the row as
    above.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)

    stmt = select(L2PortAssignment).where(
        L2PortAssignment.reservation_id == res_uuid,
        L2PortAssignment.switch_device_id == switch_uuid,
        L2PortAssignment.port == port,
        L2PortAssignment.status != "RELEASED",
    )
    if expected_vlan_assignment_id is not None:
        stmt = stmt.where(
            L2PortAssignment.vlan_assignment_id == _as_uuid(expected_vlan_assignment_id)
        )
    if not removal_driven:
        stmt = stmt.where(L2PortAssignment.status == "FAILED")
    if row_id is not None:
        stmt = stmt.where(L2PortAssignment.id == row_id)
    # Issue #2009: the key's first matching row in KEY_ROW_ORDER, and only that row locked.
    result = await db.execute(stmt.order_by(*KEY_ROW_ORDER).limit(1).with_for_update())
    row = result.scalars().first()
    if row is None:
        return None
    row.status = "RELEASED"
    row.intended = "RELEASED"
    row.last_error = None
    row.released_at = datetime.now(timezone.utc)
    # A settled row holds no drive claim (issue #817).
    row.claimed_until = None
    await db.commit()
    logger.info(
        "Released L2 membership for switch %s port %s, reservation %s",
        switch_uuid,
        port,
        res_uuid,
    )
    return row


async def _record_l2_failed_for_row(
    db: AsyncSession,
    row_id: uuid.UUID,
    expected_status: str,
    *,
    res_uuid: uuid.UUID,
    switch_uuid: uuid.UUID,
    port: str,
    attempts: int,
    last_error: str,
    vlan_uuid: uuid.UUID | None,
    intended: str,
    claims: WiringRowClaims | None,
) -> L2PortAssignment | None:
    """The row-identity compare-and-swap behind record_l2_failed's `row_id` path.

    See record_l2_failed's docstring for why the retry channels write by row id
    (issue #814). One atomic `UPDATE ... WHERE id AND status`, plus the claim clause
    of wiring_claim.claim_write_clauses (issue #1479), no insert branch:
    rowcount zero means a concurrent writer moved the row or another pass holds its
    drive claim, so this failure is not written and the row joins `claims.lost`.

    Issue #1496: on a row this pass does not hold (`claims` None, or the row not in
    `claims.held`), every value is written only where
    `wiring_claim.direction_admits(model, intended)` holds, in the same UPDATE: the
    row still intends the direction this failure records, or the failure is a release
    and the reservation is frozen. Such a write runs before any per-row claim (a
    switch read, template read, driver load, or login failure, an L2 create_vlan or
    re-allocation failure, or an L3 drive-gate refusal), so the row may have been
    parked since the pass planned it. The value CASE (`direction_guarded_values`) and
    `RETURNING intended` tell an admitted write from a refused one; a refused write is
    rolled back, which is what leaves every value as it was, returns None, and adds the
    row to `claims.wrong_direction`. A row this pass holds takes no compare: its claim
    compared the direction already. Its build failure is recorded as the key-based path
    records one (WIRE-LEDGER-17): on a frozen reservation as a pending release, read under
    the wiring state (`hold_wiring_state`). Known gap: with `claims` None a refused write is
    recorded nowhere and logs nothing (no retry caller passes `row_id` without
    `claims` today).
    """
    values: dict = {
        "status": "FAILED",
        "intended": intended,
        "attempts": func.coalesce(L2PortAssignment.attempts, 0) + attempts,
        "last_error": last_error,
        # The drive this failure records is over, so release the claim (issue #817).
        "claimed_until": None,
    }
    from app.services.wiring_retry_service import is_retryable_failure

    if intended == "RELEASED":
        # Issue #2176: a row that owes a landed join's removal goes on owing it whatever the
        # failure; a pinned one is recorded before that reason (`_landed_join_failure`).
        kept = [(_owes_landed_join(), literal(_landed_join_failure(last_error)))]
        if is_retryable_failure(last_error):
            # Issue #1413: a failed removal of a row parked for a landed add keeps its
            # reason (JOIN_UNDO_PENDING_REMOVAL, FROZEN_JOIN_PENDING_REMOVAL), so the
            # own-number supersession rule and the owed undo's settle still apply to it.
            # A pinned non-retryable failure is recorded instead, as on any row, so the
            # tick stops selecting a row it cannot drive.
            kept.append((_landed_add_pending_removal(), L2PortAssignment.last_error))
        values["last_error"] = case(*kept, else_=literal(last_error))
    if vlan_uuid is not None:
        # A row that names an ACTIVE allocation keeps it (WIRE-LEDGER-8): a retry moves a
        # row only off the released, unknown, or nil allocation it read it on, so such a
        # row was moved there since, and its removal from that number may be owed.
        values["vlan_assignment_id"] = case(
            (_names_an_active_allocation(), L2PortAssignment.vlan_assignment_id),
            else_=literal(vlan_uuid, type_=L2PortAssignment.vlan_assignment_id.type),
        )
    held = claims is not None and row_id in claims.held
    if not held:
        values = direction_guarded_values(L2PortAssignment, values, intended)
    elif intended == "ACTIVE" and is_retryable_failure(last_error):
        # Held to this write's commit, so the frozen fact its statement reads stands.
        await hold_wiring_state(db, res_uuid)
        # A write that names no allocation keeps the row's own, as the key-based path does.
        own = await db.scalar(
            select(L2PortAssignment.vlan_assignment_id).where(L2PortAssignment.id == row_id)
        )
        if (vlan_uuid or own) not in (None, _NIL):
            values |= frozen_build_failure_values(L2PortAssignment, values["attempts"])
    try:
        result = await db.execute(
            update(L2PortAssignment)
            .where(
                L2PortAssignment.id == row_id,
                L2PortAssignment.status == expected_status,
                *claim_write_clauses(L2PortAssignment, row_id, claims),
            )
            .values(**values)
            .returning(L2PortAssignment.intended)
        )
    except IntegrityError as exc:
        # Issue #2029: the move onto `vlan_uuid` is refused because the port already has
        # a live row of this reservation on that allocation (the one-live-row index).
        # The failure is written on this row as it stands, its allocation kept: a later
        # pass re-resolves the allocation, and the row is never merged into the other.
        await lose_round_on_unique_refusal(db, exc)
        logger.warning(
            "L2 failure of switch %s port %s, reservation %s written on row %s without "
            "moving it onto allocation %s, which another live row of the port holds",
            switch_uuid,
            port,
            res_uuid,
            row_id,
            vlan_uuid,
            extra={"action": "l2_failure_kept_allocation"},
        )
        return await _record_l2_failed_for_row(
            db,
            row_id,
            expected_status,
            res_uuid=res_uuid,
            switch_uuid=switch_uuid,
            port=port,
            attempts=attempts,
            last_error=last_error,
            vlan_uuid=None,
            intended=intended,
            claims=claims,
        )
    found = result.first()
    if not held and found is not None and found[0] != intended:
        # The direction is not admitted (issue #1496): every value was written back
        # as it was.
        await db.rollback()
        if claims is not None:
            claims.refuse_wrong_direction(L2PortAssignment, row_id, intended)
        return None
    if found is None:
        await db.rollback()
        if claims is not None:
            claims.lost.add(row_id)
        logger.warning(
            "Ignoring stale L2 %s failure for switch %s port %s, reservation %s: "
            "row %s is no longer %s or another pass holds its drive claim "
            "(a concurrent writer won)",
            "build" if intended == "ACTIVE" else "release",
            switch_uuid,
            port,
            res_uuid,
            row_id,
            expected_status,
        )
        return None
    await db.commit()
    written = (
        await db.execute(select(L2PortAssignment).where(L2PortAssignment.id == row_id))
    ).scalar_one_or_none()
    if intended == "RELEASED" and written is not None:
        _log_landed_add_reason_kept(written, last_error)
    return written


def _log_landed_add_reason_kept(row: L2PortAssignment, last_error: str) -> None:
    """One WARNING line when a failed removal kept a landed join's reason on the row
    (issues #1413 and #2176), alone or after a pinned one: this line says a removal of
    its number failed. The failure's own text is not logged here."""
    kept = row.last_error in _LANDED_ADD_REASONS or owes_a_landed_join(row.last_error)
    if not kept or row.last_error == last_error:
        return
    logger.warning(
        "Removal of the port of reservation %s on switch %s port %s from allocation %s "
        "failed; the row keeps its pending-removal reason",
        row.reservation_id,
        row.switch_device_id,
        row.port,
        row.vlan_assignment_id,
        extra={
            "action": "l2_landed_add_removal_failed",
            "reservation_id": str(row.reservation_id),
            "vlan_assignment_id": str(row.vlan_assignment_id),
        },
    )


async def record_l2_failed(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    vlan_assignment_id: uuid.UUID | str | None,
    switch_device_id: uuid.UUID | str,
    port: str,
    attempts: int,
    last_error: str,
    *,
    intended: str,
    row_id: uuid.UUID | None = None,
    expected_status: str = "FAILED",
    claims: WiringRowClaims | None = None,
) -> L2PortAssignment | None:
    """Write (or update) a FAILED membership row for a port op that could not be applied.

    `intended` (issue #369) is the direction THIS write was attempting: "ACTIVE" for a
    failed add_to_vlan/join, "RELEASED" for a failed remove_from_vlan/leave. Every caller
    passes it explicitly so a build failure and a release failure are never conflated;
    the retry channels split FAILED rows on it. Upserts on (reservation, switch, port) for
    any non-RELEASED row so a redelivery before the version is stamped, or a reattempt,
    updates the existing row rather than duplicating; `attempts` ACCUMULATES.

    The #412 invariant (ADR 0009 "What does not change") extends here: an ACTIVE row is
    immutable to a stale BUILD-direction failure writer. A racing writer that proved this
    membership joined AFTER our failed build began must never be downgraded; attempts and
    intended stay untouched by the refused write. This does NOT extend to a
    RELEASE-direction failure: an ACTIVE row there is the normal starting state of a leave
    that failed (the port is still genuinely a member), and recording it FAILED is the
    point of issue #369. `vlan_assignment_id` may be None only when a build never resolved
    an allocation; the row keeps its prior allocation in that case.

    `row_id` (issue #814) switches the write from the key-based upsert to a
    ROW-IDENTITY compare-and-swap, and is what both retry channels pass: a retry
    records its outcome against the very row it loaded, never against whatever row
    the key resolves to now. The write is one `UPDATE ... WHERE id = :id AND status
    = :expected_status`; a `rowcount` of zero means the row was flipped (ACTIVE by a
    racing reattempt, RELEASED by a save-driven teardown) or deleted while the driver
    call was in flight, so nothing is written, nothing is INSERTED, and None comes
    back with the same "a concurrent writer won" warning the #412 guard logs. The key
    match above deliberately excludes RELEASED rows, so without this a stale retry
    failure for a released membership found nothing and took the INSERT branch,
    resurrecting a dead membership as a fresh FAILED intended-ACTIVE zombie row. The
    fresh-build path passes no `row_id` and keeps the upsert: a build after a release
    is a legitimate re-add.

    `claims` (issue #1479) is the calling retry pass's claim ledger, the
    record_l1_failed shape: on the `row_id` path the compare-and-swap also requires a
    row this pass still holds (its stamp unchanged) or one nobody holds; a refused
    write changes nothing, returns None, and adds the row to `claims.lost`. The
    key-based upsert ignores `claims`.

    Issue #1501, the record_l1_failed rule, on the key-based path: a BUILD failure
    with a hardware-retryable reason whose row ends with a real (not nil) allocation,
    landing on a reservation whose wiring is frozen, is recorded intended RELEASED
    with attempts 0, the state the terminal teardown parks such a row in
    (`TEARDOWN_PENDING_VLAN_REMOVAL`), so the release-direction retry channels remove
    whatever the join may have landed. The frozen fact is read inside the UPDATE or
    INSERT itself (`wiring_due.frozen_build_failure_values`), under the reservation's
    wiring state (`hold_wiring_state`), as on L1. A row with a nil
    allocation, a pinned-reason failure, a release failure, and every write on a
    reservation that is not frozen are unchanged. The row-id path records the same on a row
    the calling pass holds, also when its move onto another allocation is refused and the
    row keeps its own; on a row it does not hold nothing was driven, and the write is
    unchanged.

    Issue #1413: a row parked for the removal of an add known to have landed on its
    number (JOIN_UNDO_PENDING_REMOVAL, FROZEN_JOIN_PENDING_REMOVAL) keeps naming that
    number. A key-based BUILD failure leaves such a row as it is (it is returned
    unchanged), and a RELEASE failure, by key or by row id, keeps that reason instead
    of `last_error` when `last_error` is retryable; a pinned non-retryable failure
    (NON_RETRYABLE_REASON_PREFIXES) replaces it, as on any row, so the tick stops
    selecting the row. The key path reads the row FOR UPDATE, and its two returns that
    write nothing (an ACTIVE row under a build failure, and the parked row above)
    commit, so the lock is not held past this call. Issue #2176: a RELEASE failure keeps
    LANDED_JOIN_PENDING_REMOVAL whatever its own reason: a pinned one is recorded followed
    by it (`_landed_join_failure`), so the tick stops selecting the row and the rules of
    that reason still apply; a later retryable one leaves it alone again. A BUILD failure by
    key on that row's own allocation is written on it, as on an ordinary owed row, so a
    failed re-add leaves a pending join; on a frozen reservation, where the row goes on
    owing its removal, a retryable one leaves that reason alone on the row.

    Issue #2009: the key path takes the key's first live row in `KEY_ROW_ORDER` (the
    ACTIVE row, then the oldest), and only that row is locked (`LIMIT 1`). Issue #2008:
    its write is one `UPDATE` matching the row's id and the status it read, with the
    attempts added in the statement; under the lock it matches, and where no row lock is
    taken (SQLite) a row that moved since the read is not written, the stale writer is
    logged, and the row is answered as it stands.

    Issue #2029: the key of the one-live-row index (`uq_l2_live_per_res_switch_port_vlan`,
    WIRE-LEDGER-3) is (reservation, switch, port, allocation). The key path takes the
    port's row on this failure's allocation first when the port has one
    (`_allocation_first`), so it never moves another row of the port onto an allocation
    that already has one. Its insert, or its move onto the allocation, is refused when
    another writer committed a live row of that key after the read (two failure writes
    that waited on a row released meanwhile both read no row); the session is rolled
    back and the write runs again from the read, a lost round, which writes the failure
    on the winner. At most `LIVE_ROW_ROUNDS` rounds; then `LiveRowWriteRefused` is
    raised, nothing written. On the `row_id` path a move the index refuses (the port
    already holds a live row of this reservation on `vlan_assignment_id`) is not retried:
    the failure is written on the row with its own allocation kept, and one WARNING line
    with the action `l2_failure_kept_allocation` says so.

    Issue #2132: the key path never takes a row that owes a removal from another
    allocation (FAILED intended RELEASED, `_may_serve_allocation`), in either direction:
    such a row is left as it is, and when the port has no other row this write may take,
    the failure is recorded on a fresh row of its own allocation (the nil placeholder
    when it names none), beside it. So the owed removal keeps naming its allocation for
    the retry, the terminal teardown, and the admin re-drive. A RELEASE failure that
    names an allocation never takes an ACTIVE row of the port on another allocation
    either (`_may_serve_allocation` with `release`): on another allocation it may take
    only a pending join, and with none the failure is recorded on a fresh row of its
    own allocation beside the ACTIVE row, which keeps naming its membership. An ordinary
    failed leave names its own row's allocation, so the row it writes is unchanged.

    Nor does the key path move a pending join off another ACTIVE allocation
    (`_pending_join_elsewhere`): a failed re-add may have written it over an owed removal.
    A BUILD failure parks it there as an owed removal (`_park_moved_join`) and a RELEASE
    failure leaves it as it is; either is recorded on a fresh row of its own allocation,
    in one commit with the park. A pending join on a RELEASED, nil, or unknown allocation
    is still moved. The `row_id` path moves a row under the same rule: a row that names an
    ACTIVE allocation keeps it.
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    vlan_uuid = _as_uuid(vlan_assignment_id) if vlan_assignment_id else None

    if row_id is not None:
        return await _record_l2_failed_for_row(
            db,
            row_id,
            expected_status,
            res_uuid=res_uuid,
            switch_uuid=switch_uuid,
            port=port,
            attempts=attempts,
            last_error=last_error,
            vlan_uuid=vlan_uuid,
            intended=intended,
            claims=claims,
        )

    from app.services.wiring_retry_service import is_retryable_failure

    # Issue #1501: a build failure written on a frozen reservation is recorded as the
    # terminal teardown parks such a row (intended RELEASED, attempts 0), for exactly
    # the rows the teardown parks: a hardware-retryable reason and a real allocation
    # (a nil allocation has no VLAN number a removal could drive, checked per branch).
    build_parks = intended == "ACTIVE" and is_retryable_failure(last_error)

    # Issue #2029: at most LIVE_ROW_ROUNDS rounds; a round whose write a unique index
    # refuses reads the key again and writes on the winner.
    for _round in range(LIVE_ROW_ROUNDS):
        if intended == "ACTIVE":
            # Held to this write's commit, so the frozen fact its statement reads stands.
            await hold_wiring_state(db, res_uuid)
        result = await db.execute(
            select(L2PortAssignment)
            .where(
                L2PortAssignment.reservation_id == res_uuid,
                L2PortAssignment.switch_device_id == switch_uuid,
                L2PortAssignment.port == port,
                L2PortAssignment.status != "RELEASED",
                # Issue #2132: never a row that owes a removal from another allocation.
                # It keeps its row, and with no other row to write on this failure is
                # recorded on a fresh row of its own allocation (the INSERT below). A
                # release failure that names an allocation never takes an ACTIVE row of
                # another allocation either: that row keeps its membership.
                _may_serve_allocation(vlan_uuid, release=intended == "RELEASED"),
            )
            # Issue #1413: read under the row lock (nothing on SQLite). A writer holding it
            # (a release) commits first; under READ COMMITTED this read then re-checks
            # `status != RELEASED` on the row as committed, so a row released meanwhile is
            # not loaded and rewritten by the ORM update below: the INSERT branch records
            # this failure on a fresh row instead. Issue #2009: the key's first live row in
            # KEY_ROW_ORDER, and only that row locked. Issue #2029: the row on this
            # failure's allocation first, when the port has one (`_allocation_first`).
            .order_by(*_allocation_first(vlan_uuid), *KEY_ROW_ORDER)
            .limit(1)
            .with_for_update()
        )
        row = result.scalars().first()
        parked_on = None
        if row is not None and vlan_uuid is not None:
            parked_on = await _pending_join_elsewhere(db, row.id, vlan_uuid)
        if parked_on is not None:
            # A pending join of another ACTIVE allocation is not moved: a build failure
            # parks it there as an owed removal, a release failure leaves it as it is, and
            # either is recorded on a fresh row below, in one commit with the park.
            if intended == "ACTIVE" and not await _park_moved_join(db, row.id, parked_on):
                await db.rollback()
                continue
            row = None
        if row is not None:
            if row.status == "ACTIVE" and intended == "ACTIVE":
                logger.warning(
                    "Ignoring stale L2 build failure for switch %s port %s, reservation %s: "
                    "row is ACTIVE (a concurrent writer won)",
                    switch_uuid,
                    port,
                    res_uuid,
                )
                # Nothing is written: end the transaction so the row lock is not held.
                await db.commit()
                return row
            # Issue #1413: judged on the row as read, before the writes below.
            owed = row.status == "FAILED" and row.intended == "RELEASED"
            landed_add = owed and row.last_error in _LANDED_ADD_REASONS
            landed_join = owed and owes_a_landed_join(row.last_error)
            if intended == "ACTIVE" and landed_add:
                # Issue #1413: a build failure never moves a row off the number an add is
                # known to have landed on (a lost join's owed removal, or a frozen join);
                # the row is left as it is.
                logger.warning(
                    "Ignoring L2 build failure for switch %s port %s, reservation %s: the "
                    "row is parked for the removal of an add that landed on its number",
                    switch_uuid,
                    port,
                    res_uuid,
                )
                await db.commit()
                return row
            # A failed removal of such a row keeps its reason, so the own-number rules still
            # apply to it, unless the failure is a pinned non-retryable one (a deleted
            # switch, a broken driver package): that reason is recorded, so the tick stops
            # selecting a row it cannot drive. Issue #2176: on a row that owes a landed
            # join's removal it is recorded before that row's reason, which stays.
            release = intended == "RELEASED"
            keeps_reason = release and landed_add and is_retryable_failure(last_error)
            frozen_parks = build_parks and (vlan_uuid or row.vlan_assignment_id) not in (None, _NIL)
            values: dict = {
                "status": "FAILED",
                "intended": intended,
                "attempts": func.coalesce(L2PortAssignment.attempts, 0) + attempts,
                # The drive this failure records is over, so release the claim (issue #817).
                "claimed_until": None,
            }
            if frozen_parks:
                # Issue #1501: decided in this UPDATE's own statement. Issue #2176: so is the
                # reason of a landed join, which the row goes on owing the removal of.
                values |= frozen_build_failure_values(
                    L2PortAssignment,
                    values["attempts"],
                    last_error=last_error,
                    frozen_last_error=LANDED_JOIN_PENDING_REMOVAL if landed_join else None,
                )
            # Issues #1413 and #2176: the comment on keeps_reason above.
            if release and landed_join:
                values["last_error"] = _landed_join_failure(last_error)
            elif not keeps_reason:
                values.setdefault("last_error", last_error)
            if vlan_uuid is not None:
                values["vlan_assignment_id"] = vlan_uuid
            # Issue #2008: one UPDATE matching the row's id and the status it was read in.
            # Under the row lock it matches; where no row lock is taken (SQLite) a row that
            # moved since the read is not written and is answered as it stands.
            row_id, status_read = row.id, row.status
            try:
                result = await db.execute(
                    update(L2PortAssignment)
                    .where(L2PortAssignment.id == row_id, L2PortAssignment.status == status_read)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
            except IntegrityError as exc:
                # Issue #2029: the move onto this failure's allocation lost to a live row of
                # that key committed since the read; the next round writes on that row.
                await lose_round_on_unique_refusal(db, exc)
                continue
            if (result.rowcount or 0) != 1:
                await db.rollback()
                logger.warning(
                    "Ignoring stale L2 %s failure for switch %s port %s, reservation %s: "
                    "row %s is no longer %s (a concurrent writer won)",
                    "build" if intended == "ACTIVE" else "release",
                    switch_uuid,
                    port,
                    res_uuid,
                    row_id,
                    status_read,
                )
                return (
                    await db.execute(select(L2PortAssignment).where(L2PortAssignment.id == row_id))
                ).scalar_one_or_none()
            await db.commit()
            await db.refresh(row)
            if release:
                _log_landed_add_reason_kept(row, last_error)
            return row

        row = L2PortAssignment(
            reservation_id=res_uuid,
            # A build that never resolved an allocation still needs a non-null column; the
            # nil UUID is a harmless placeholder for such a row (it is FAILED and drives no
            # allocation lifecycle). A resolved allocation always overwrites it.
            vlan_assignment_id=vlan_uuid if vlan_uuid is not None else uuid.UUID(int=0),
            switch_device_id=switch_uuid,
            port=port,
            status="FAILED",
            intended=intended,
            attempts=attempts,
            last_error=last_error,
        )
        if build_parks and vlan_uuid not in (None, _NIL):
            # Issue #1501: decided in this INSERT's own statement.
            frozen_values = frozen_build_failure_values(
                L2PortAssignment, attempts, reservation_id=res_uuid
            )
            row.intended = frozen_values["intended"]
            row.attempts = frozen_values["attempts"]
        # Issue #2029: refused when another writer committed a live row of the key since
        # the read above (two failure writes that waited on a row released meanwhile, or a
        # join's insert racing this one); the next round writes on that row.
        if await insert_live_row(db, row, f"L2 failure row of switch {switch_uuid}"):
            await db.refresh(row)
            if parked_on is not None and intended == "ACTIVE":
                _log_moved_join_parked(row, parked_on)
            return row
    raise LiveRowWriteRefused("L2 failure write lost to a concurrent writer on every round")


async def park_stale_l2_build(
    db: AsyncSession,
    assignment_id: uuid.UUID,
    reason: str,
    *,
    hold: ParkHolds | None = None,
    hold_budget: timedelta | None = None,
) -> L2PortAssignment | None:
    """Flip a FAILED intended-ACTIVE membership to intended RELEASED: its intent is gone.

    Issue #491, the park_stale_l1_build mirror: the (switch, port) this join was trying
    to establish is no longer in cabling's intended membership set, so the join must
    never be reattempted. The row stays FAILED, flips to intended RELEASED (which
    membership_needs_remove admits) and the release-direction channels drive the
    idempotent remove_from_vlan against the row's recorded allocation. attempts RESET to
    0 (the #479 rationale: the release direction has not failed yet). A row no longer
    FAILED is left untouched (ACTIVE: a concurrent writer won, the #412 discipline;
    RELEASED: already settled), and so (issue #1413) is a FAILED row no longer intended
    ACTIVE, already a release-direction row whose reason is kept. The row is read under
    its lock. Callers must NOT park a nil-allocation row through here:
    with no resolvable VLAN number there is nothing for the release channel to drive, so
    such rows are settled directly via release_l2_membership instead.

    `hold` (a `wiring_claim.ParkHolds`) is passed by the two passes that drive the
    row's remove_from_vlan themselves right after this park, with no claim: the
    terminal teardown (issue #1814) and the wiring_changed reconcile (issue #1823). A
    row no pass holds is then left held (`claimed_until` now plus `hold_budget`, or one
    remove's `claim_budget()` when none is given, `wiring_claim.park_hold_stamp`)
    instead of unclaimed, so neither the retry tick's due select nor a claim takes it
    while the pass drives it; a row still intended ACTIVE under a live claim (a retry
    pass's build claim) is parked with that claim cleared and no hold, as before #1814.
    Those passes also drive a FAILED row another writer moved into the release
    direction before this park, and the teardown a row that owes a lost join's removal
    (JOIN_UNDO_PENDING_REMOVAL) or a landed join's (LANDED_JOIN_PENDING_REMOVAL), so with
    `hold` such a row is held the same way, with its direction, attempts, and reason kept,
    but for the attempts of a row that owes a landed join's removal, which start at 0 as
    those of a pending join parked here do; under another pass's live claim it is
    left as it is and None is answered (issue #1823), since that pass is driving the
    same removal. A row no longer FAILED is answered as it is after a commit that
    releases its lock (every caller): the reconcile removes an ACTIVE one (a retry
    built it since the pass read it) through its ordinary remove gate, unheld, as
    before #1823, since no retry channel selects or claims an ACTIVE row. Each stamp is
    recorded in `hold` after the commit, with the row's key (switch id, port, and
    allocation id), which the teardown's renewals use (`ParkHolds.renew`). The pass's
    release or failure write clears the stamp, and so does `ParkHolds.clear` when the
    pass ends before either. Every other caller hands the row to the release channels
    and drops the claim (issue #817).
    """
    # Issue #1413: read under the row lock (nothing on SQLite), and park only a row that
    # is still a pending build: one another writer moved into the release direction
    # meanwhile (a lost join's owed removal, a frozen join's park) keeps its reason.
    result = await db.execute(
        select(L2PortAssignment).where(L2PortAssignment.id == assignment_id).with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None or row.status != "FAILED":
        # Release the row lock now (a commit keeps the returned row loaded; a rollback
        # would expire it): the caller may drive an ACTIVE row's removal next, for
        # minutes, in this session.
        await db.commit()
        return row
    budget = hold_budget if hold_budget is not None else claim_budget()
    stamp = park_hold_stamp(row.claimed_until, budget) if hold is not None else None
    key = (str(row.switch_device_id), row.port, str(row.vlan_assignment_id))
    if row.intended != "ACTIVE":
        if hold is not None and stamp is None:
            await db.rollback()
            return None
        if stamp is not None:
            row.claimed_until = stamp
            if owes_a_landed_join(row.last_error):
                row.attempts = 0
            await db.commit()
            hold.record(L2PortAssignment, row.id, stamp, key)
        return row
    row.intended = "RELEASED"
    row.attempts = 0
    row.last_error = reason
    row.claimed_until = stamp
    await db.commit()
    if hold is not None and stamp is not None:
        hold.record(L2PortAssignment, row.id, stamp, key)
    logger.warning(
        "Build intent gone for L2 membership %s (switch %s port %s, reservation %s); "
        "parked FAILED intended RELEASED for the release-direction channels",
        row.id,
        row.switch_device_id,
        row.port,
        row.reservation_id,
    )
    return row


async def is_membership_active(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
) -> bool:
    """True when this reservation already holds an ACTIVE membership for the port, on any
    allocation.

    The idempotency gate for a join: a build whose (switch, port) is already ACTIVE for
    this reservation is a convergent no-op, not a driver call. Mirrors is_pair_active. The
    apply settles a retried row it gates out this way while the port's ACTIVE row is on
    another allocation (`settle_pending_join_beside_an_active_row`, issue #2176).
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    result = await db.execute(
        select(L2PortAssignment.id).where(
            L2PortAssignment.reservation_id == res_uuid,
            L2PortAssignment.switch_device_id == switch_uuid,
            L2PortAssignment.port == port,
            L2PortAssignment.status == "ACTIVE",
        )
    )
    return result.first() is not None


def _is_pending_join_beside_an_active_row():
    """SQL: the row is a pending join (FAILED intended ACTIVE) of a port that this
    reservation is ACTIVE on through another allocation, so no pass drives its add (the
    join gate, `is_membership_active`). An ACTIVE row on the pending join's own allocation
    is the row itself, joined since it was read (one live row per key, WIRE-LEDGER-3)."""
    from sqlalchemy.orm import aliased

    active = aliased(L2PortAssignment)
    return (
        (L2PortAssignment.status == "FAILED")
        & (L2PortAssignment.intended == "ACTIVE")
        & (
            select(active.id)
            .where(
                active.reservation_id == L2PortAssignment.reservation_id,
                active.switch_device_id == L2PortAssignment.switch_device_id,
                active.port == L2PortAssignment.port,
                active.vlan_assignment_id != L2PortAssignment.vlan_assignment_id,
                active.status == "ACTIVE",
            )
            .correlate(L2PortAssignment)
            .exists()
        )
    )


async def pending_joins_beside_an_active_row(
    db: AsyncSession,
    *,
    reservation_id: uuid.UUID | str | None = None,
    row_ids: list[uuid.UUID] | None = None,
) -> list[uuid.UUID]:
    """The pending joins no pass will drive because their port is ACTIVE on another
    allocation of the reservation (issue #2176), oldest first: those of one reservation (a
    save), or those among the rows a retry pass loaded."""
    stmt = select(L2PortAssignment.id).where(_is_pending_join_beside_an_active_row())
    if reservation_id is not None:
        stmt = stmt.where(L2PortAssignment.reservation_id == _as_uuid(reservation_id))
    if row_ids is not None:
        stmt = stmt.where(L2PortAssignment.id.in_(row_ids))
    result = await db.execute(
        stmt.order_by(L2PortAssignment.created_at.asc(), L2PortAssignment.id.asc())
    )
    return list(result.scalars().all())


async def settle_pending_join_beside_an_active_row(
    db: AsyncSession, row_id: uuid.UUID
) -> uuid.UUID | None:
    """Settle a pending join whose port is ACTIVE on another allocation of the reservation
    (issue #2176, WIRE-L2-8), instead of leaving it for a drive that never comes. The
    caller holds the row's lock in `db` (`wiring_claim.write_guard`, which refuses a row
    another pass holds a live claim on). No driver call.

    The row is judged as it stands under that lock; one that is no longer such a pending
    join (joined, parked, or released since the caller read it, or whose port's ACTIVE row
    has left) is left as it is. Otherwise, in this order:

    - its allocation is the nil placeholder or no longer exists: there is no number to
      remove, and the row is released;
    - an ACTIVE membership on the port, of any reservation, holds its number
      (`settle_removal_if_number_held`, the port's own ACTIVE row on another allocation of
      the same number most often): the row is released with no removal;
    - else its add may have landed on its number (a call that timed out, WIRE-CLAIM-9), so
      it is parked as an owed removal on its own allocation (`_park_moved_join`), under
      LANDED_JOIN_PENDING_REMOVAL, which keeps that allocation until the release-direction
      retry or the terminal teardown has driven the removal.

    Answers the allocation the row was released from by the second case, which the caller's
    pass then checks for release (WIRE-VLAN-4), and None in every other case."""
    from app.models.vlan_assignment import VlanAssignment

    row = (
        await db.execute(
            select(L2PortAssignment)
            .where(L2PortAssignment.id == row_id, _is_pending_join_beside_an_active_row())
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    allocation_id = row.vlan_assignment_id
    number = (
        await db.execute(select(VlanAssignment.vlan_id).where(VlanAssignment.id == allocation_id))
    ).scalar_one_or_none()
    if number is None:
        await release_l2_membership(
            db,
            row.reservation_id,
            row.switch_device_id,
            row.port,
            expected_vlan_assignment_id=allocation_id,
            removal_driven=False,
            row_id=row_id,
        )
        return None
    if await settle_removal_if_number_held(db, row, number):
        return allocation_id
    if await _park_moved_join(db, row_id, allocation_id, reason=LANDED_JOIN_PENDING_REMOVAL):
        await db.commit()
        logger.warning(
            "Port %s of reservation %s on switch %s is ACTIVE on another allocation; its "
            "pending join on allocation %s is parked FAILED intended RELEASED for the release "
            "retry channel",
            row.port,
            row.reservation_id,
            row.switch_device_id,
            allocation_id,
            extra={
                "action": "l2_moved_join_parked",
                "reservation_id": str(row.reservation_id),
                "vlan_assignment_id": str(allocation_id),
            },
        )
    return None


async def membership_needs_remove(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
    switch_device_id: uuid.UUID | str,
    port: str,
    vlan_assignment_id: uuid.UUID | str | None = None,
) -> bool:
    """True when this membership is believed still live and a remove_from_vlan belongs.

    The idempotency gate for a leave (issue #369), the pair_needs_release analogue:
    true for an ACTIVE row, and also for a FAILED row whose intended is RELEASED (a
    leave attempt that never confirmed success, so the port may still be a member).
    A FAILED row whose intended is ACTIVE (a join that never applied) is excluded:
    there is nothing live to remove.

    The row judged is the key's first live row in `KEY_ROW_ORDER` (issue #2009), so a
    key holding an ACTIVE row answers true whatever FAILED row it also holds. Issue
    #2132: given the allocation the removal names (`vlan_assignment_id`), the port's
    row on that allocation is judged first (`_allocation_first`), so a row owing the
    removal from N1 beside a pending join of the port on N2 is judged itself, not the
    join; with no row on that allocation the key's first row is judged as before (a
    removal planned on a number the row has since moved off still drives).
    """
    res_uuid = _as_uuid(reservation_id)
    switch_uuid = _as_uuid(switch_device_id)
    vlan_uuid = _as_uuid(vlan_assignment_id) if vlan_assignment_id is not None else None
    result = await db.execute(
        select(L2PortAssignment.status, L2PortAssignment.intended)
        .where(
            L2PortAssignment.reservation_id == res_uuid,
            L2PortAssignment.switch_device_id == switch_uuid,
            L2PortAssignment.port == port,
            L2PortAssignment.status != "RELEASED",
        )
        .order_by(*_allocation_first(vlan_uuid), *KEY_ROW_ORDER)
    )
    row = result.first()
    if row is None:
        return False
    status, intended = row
    return status == "ACTIVE" or (status == "FAILED" and intended == "RELEASED")


async def supersede_l2_release_if_reclaimed(
    db: AsyncSession,
    row: L2PortAssignment,
) -> bool:
    """Settle a release-direction FAILED membership as RELEASED, no driver call, when a
    live membership already accounts for the port; True when it did, False when a
    driver remove is warranted. The L2 analogue of supersede_release_if_reclaimed.

    Two device models of a membership meet here, and HERD does not know which one a
    switch follows. On the SR Linux driver (drivers/srl_l2), the only real L2 driver in
    the repo, an add is a bridged subinterface per VLAN number, so a port can be a
    member of several numbers at once and a membership in one number leaves it in the
    others. On a device with one access VLAN per port (classic IOS), a newer add
    replaces the old number, and `no switchport access vlan <N>` resets the port's
    access VLAN to the default; whether such a device ignores or rejects a removal
    naming a number the port is not in is not verified here. What a driver must do then
    is in the driver contract (docs/DRIVERS.md, "A removal touches only the VLAN it
    names", issue #2202); HERD cannot tell a driver that ignores it, so the rule below
    does not assume it is kept. The seeded drivers in
    seedtools/drivers.py are record-only stubs that send IOS-like command strings
    (their add sends `switchport mode tagged`, not a real IOS mode), not a model of
    either device. So the rule depends on the row:

    - An ordinary release row (a failed leave, a parked stale or teardown build, or a
      pending join parked when its port joined on another allocation):
      another reservation's ACTIVE membership on the same (switch, port), in any
      number, supersedes it. On a one-access-VLAN device the holder's add already took
      the port out of this row's number, and re-firing remove_from_vlan could strip the
      holder if the driver ignores the contract. On a per-number device the port can
      stay in this row's number; that window predates issue #1413 and is listed under
      the spec's Open defects as an owner decision. Issue #2132: such a row is also
      settled when an ACTIVE membership on that (switch, port), of any reservation, this
      one included, sits on an ACTIVE allocation holding the row's own number
      (port_holds_number_live): since a failed leave keeps its row when the port joins
      again, the port's later join on another allocation of the same number (a
      re-allocation of the same reservation usually takes the same number, WIRE-VLAN-2)
      needs that number kept. This reservation's ACTIVE membership in another number
      does not settle it, and the removal is driven.
    - A row parked for an add known to have landed on the row's own number, after the
      add could no longer be recorded ACTIVE (FROZEN_JOIN_PENDING_REMOVAL, issue #461,
      and JOIN_UNDO_PENDING_REMOVAL, issue #1413), and a row that owes the removal of a
      join that landed or may have, of a port joined on another allocation
      (LANDED_JOIN_PENDING_REMOVAL, issue #2176): only an ACTIVE membership on that
      (switch, port), of any reservation, on an ACTIVE allocation holding the row's own
      number (port_holds_number_live) supersedes it. A holder in another number does
      not, and the removal of the row's number is driven; on a one-access-VLAN device
      whose driver ignores the contract that removal may strip the holder. The two
      failure writers keep these reasons on a failed removal, so the rule holds across
      retries; after a pinned non-retryable failure it holds for LANDED_JOIN_PENDING_REMOVAL
      alone, which stays behind that failure's own reason (`_landed_join_failure`).

    Which rule applies, and the row's number, are read from the row as it stands in
    `db` (the caller's write_guard holds its lock), not from `row`. A row of the second
    kind whose allocation no longer resolves to a number is never settled here. An
    ordinary row is released only if it is still FAILED and on the allocation the caller
    read (release_l2_membership with that allocation and no driver call); otherwise
    (moved onto another allocation, or recorded ACTIVE by another pass's join) nothing
    is written and False sends the caller on to its planned removal, which the claim
    then refuses for a row that is no longer FAILED.
    """
    from app.models.vlan_assignment import VlanAssignment

    own_number = (
        await db.execute(
            select(L2PortAssignment.vlan_assignment_id).where(
                L2PortAssignment.id == row.id, _own_number_pending_removal()
            )
        )
    ).first()
    if own_number is not None:
        number = (
            await db.execute(
                select(VlanAssignment.vlan_id).where(VlanAssignment.id == own_number[0])
            )
        ).scalar_one_or_none()
        if number is None or not await port_holds_number_live(
            db, row.switch_device_id, row.port, number
        ):
            return False
        # Issue #2132: this row only, on its own allocation, never another live row of
        # the port (an ACTIVE row of the port on another allocation comes first in
        # KEY_ROW_ORDER and would have been released instead).
        await release_l2_membership(
            db,
            row.reservation_id,
            row.switch_device_id,
            row.port,
            expected_vlan_assignment_id=own_number[0],
            row_id=row.id,
        )
        return True
    result = await db.execute(
        select(L2PortAssignment.id).where(
            L2PortAssignment.switch_device_id == row.switch_device_id,
            L2PortAssignment.port == row.port,
            L2PortAssignment.reservation_id != row.reservation_id,
            L2PortAssignment.status == "ACTIVE",
        )
    )
    if result.first() is None:
        # Issue #2132: the port holds this row's own number through a live membership
        # (this reservation's join on another allocation of the same number, most
        # often), so a removal of that number would take the live membership out.
        number = (
            await db.execute(
                select(VlanAssignment.vlan_id).where(VlanAssignment.id == row.vlan_assignment_id)
            )
        ).scalar_one_or_none()
        if number is None or not await port_holds_number_live(
            db, row.switch_device_id, row.port, number
        ):
            return False
    # Issue #1413: never a row moved onto another allocation since the caller read it;
    # such a row is not settled here, and False sends the caller to its removal. Issue
    # #2132: this row only (`row_id`), never another live row of the port.
    released = await release_l2_membership(
        db,
        row.reservation_id,
        row.switch_device_id,
        row.port,
        expected_vlan_assignment_id=row.vlan_assignment_id,
        removal_driven=False,
        row_id=row.id,
    )
    return released is not None


async def settle_removal_if_number_held(
    db: AsyncSession,
    row: L2PortAssignment,
    vlan_id: int | None,
) -> bool:
    """The own-number rule at a FAILED row's removal (issues #2081 and #2092): True when the
    pass must not drive the removal of `vlan_id` from this row's port, False when it may.

    Three callers, each holding the row's lock in `db` when it calls this. A retry pass
    (`nats_consumer._apply_one_vlan_action`) calls it for a release row it claimed, inside
    `write_guard` under that claim, before the removal's driver call. The terminal
    teardown (`_teardown_ledger_rows`) calls it inside the `write_guard` that locks the
    row, before the row's park, for each row it would park and remove: a row that owes
    a lost join's removal (JOIN_UNDO_PENDING_REMOVAL) or a landed join's
    (LANDED_JOIN_PENDING_REMOVAL), and a FAILED intended-ACTIVE row
    with a resolvable allocation. The wiring_changed reconcile calls it through
    `park_stale_l2_build_unless_number_held`, at the stale row's own step in the apply,
    for a row it locked that is FAILED and under no live claim. `row` is the copy the
    pass read, and `vlan_id` is the number its removal would name, that of the
    allocation the pass read the row on (None when the allocation does not resolve).

    True when an ACTIVE membership on the row's (switch, port), of any reservation,
    sits on an ACTIVE allocation holding `vlan_id` (port_holds_number_live, the check
    the lost join's undo and the retry's supersession of a landed add's removal make).
    The row is then released with no driver call if, read under its lock, it is still
    FAILED on the allocation the pass read (release_l2_membership with that allocation,
    the row's id, and no driver call, which also clears its claim); otherwise (moved
    onto another allocation, or no longer FAILED) nothing is written and the row is left
    as it stands. Either way the caller neither parks nor removes it. False, with
    nothing written, when `vlan_id` is None (a row with no resolvable number is never
    settled here) and when no such membership exists. A membership on the port in
    another number does not count: the ordinary rule of WIRE-LEDGER-16 is not applied
    here. The check and the removal the pass drives after a False are two
    steps, as in the undo.
    """
    if vlan_id is None:
        return False
    if not await port_holds_number_live(db, row.switch_device_id, row.port, vlan_id):
        return False
    released = await release_l2_membership(
        db,
        row.reservation_id,
        row.switch_device_id,
        row.port,
        expected_vlan_assignment_id=row.vlan_assignment_id,
        removal_driven=False,
        row_id=row.id,
    )
    logger.info(
        "Left VLAN %s on switch %s port %s: a live membership holds that number there; "
        "reservation %s's row %s with no driver call",
        vlan_id,
        row.switch_device_id,
        row.port,
        row.reservation_id,
        "released" if released is not None else "left as it stands",
        extra={"action": "l2_removal_skipped_for_live_holder"},
    )
    return True


async def park_stale_l2_build_unless_number_held(
    db: AsyncSession,
    assignment_id: uuid.UUID,
    reason: str,
    *,
    read_row: L2PortAssignment,
    vlan_id: int,
    hold: ParkHolds | None = None,
) -> L2PortAssignment | None:
    """The wiring_changed reconcile's park of a stale join (WIRE-STALE-2), with the
    own-number rule first (issue #2092). Answers what `park_stale_l2_build` answers, or
    None when the reconcile must neither park nor remove the row.

    `read_row` is the copy of the row the reconcile read, and `vlan_id` the number of
    the allocation it read the row on, the number the reconcile's removal names. The
    row is read `FOR UPDATE` in `db` (nothing on SQLite), at the row's own step in the
    apply, right before its removal gate. When it is FAILED:

    - under no live claim (`claimed_until` null or expired), `settle_removal_if_number_held`
      runs: when an ACTIVE membership of any reservation on the row's (switch, port)
      sits on an ACTIVE allocation holding `vlan_id`, the row is released with no
      driver call while it is still FAILED on the allocation the reconcile read (its
      claim cleared), or left as it stands when it moved since, and None is answered;
    - under another pass's live claim, the same check (`port_holds_number_live`) runs,
      and when it holds the row goes to `park_stale_l2_build` (in the same transaction,
      which still holds the lock) and None is answered whatever the park answers. A row
      still intended ACTIVE (a build retry's claim) is then parked FAILED intended
      RELEASED under `reason`, attempts 0, its claim cleared and no hold written,
      exactly as when no membership holds the number, but no removal is driven. The
      release-direction retry later settles the parked row by WIRE-LEDGER-16 (another
      reservation's ACTIVE row on the port: released with no driver call). The build
      in flight finds its failure write refused (the claim it wrote is gone). Its
      success finds the allocation it used released by the reservation-wide check that
      ends the reconcile, and its add is undone, its live-holder check first; or it comes
      before that check, or the check kept that allocation, and then the parked row is not
      flipped (`record_l2_membership_active`). An add on the row's own allocation leaves
      the row owing its removal; one on an allocation the retry resolved afresh records a
      row of its own there, ACTIVE with its intent gone (the #1481 limit). A row already
      intended RELEASED (a release retry's claim) is left as it is, nothing written.

    Otherwise, and for a row that is not FAILED, the row goes to `park_stale_l2_build`
    as before #2092 (in the same transaction, which still holds the lock). A None makes
    `RemovalParks.park` decline the key, so the apply drives and writes nothing for it.
    """
    locked = (
        await db.execute(
            select(L2PortAssignment)
            .where(L2PortAssignment.id == assignment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is not None and locked.status == "FAILED":
        if claim_is_live(locked.claimed_until):
            if await port_holds_number_live(db, locked.switch_device_id, locked.port, vlan_id):
                # Park a build as the path with no holder does (the claim cleared, no
                # hold), but drive no removal. The commit ends the transaction whatever
                # the park wrote, releasing the row lock before the switch walk goes on.
                build = locked.intended == "ACTIVE"
                await park_stale_l2_build(db, assignment_id, reason, hold=hold)
                await db.commit()
                logger.info(
                    "Left VLAN %s on switch %s port %s: a live membership holds that "
                    "number there; reservation %s's row %s, under another pass's claim, "
                    "is %s with no driver call",
                    vlan_id,
                    locked.switch_device_id,
                    locked.port,
                    locked.reservation_id,
                    locked.id,
                    "parked for the release retry" if build else "left as it stands",
                    extra={"action": "l2_removal_skipped_for_live_holder"},
                )
                return None
        elif await settle_removal_if_number_held(db, read_row, vlan_id):
            # The release committed, or (the row moved) nothing was written: either way
            # end the transaction so the row lock is not held through the switch walk.
            await db.commit()
            return None
    return await park_stale_l2_build(db, assignment_id, reason, hold=hold)


async def active_memberships_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L2PortAssignment]:
    """Return this reservation's ACTIVE membership rows (the applied L2 set), oldest first
    (`created_at`, then `id`): the order the passes that remove them drive the calls in,
    also for a port with a row on each of two allocations (issue #2203). A row
    the session loaded before is read anew: a retry's join may have moved it to another
    allocation since."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L2PortAssignment)
        .where(
            L2PortAssignment.reservation_id == res_uuid,
            L2PortAssignment.status == "ACTIVE",
        )
        .order_by(L2PortAssignment.created_at.asc(), L2PortAssignment.id.asc())
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def all_memberships_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L2PortAssignment]:
    """Return every membership row for a reservation (all statuses), oldest first."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L2PortAssignment)
        .where(L2PortAssignment.reservation_id == res_uuid)
        .order_by(L2PortAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def failed_memberships_for_reservation(
    db: AsyncSession,
    reservation_id: uuid.UUID | str,
) -> list[L2PortAssignment]:
    """Return this reservation's FAILED membership rows, oldest first (retry candidates)."""
    res_uuid = _as_uuid(reservation_id)
    result = await db.execute(
        select(L2PortAssignment)
        .where(
            L2PortAssignment.reservation_id == res_uuid,
            L2PortAssignment.status == "FAILED",
        )
        .order_by(L2PortAssignment.created_at.asc())
    )
    return list(result.scalars().all())


async def due_failed_l2_rows(
    db: AsyncSession,
    limit: int,
    max_attempts: int,
    now: datetime | None = None,
) -> list[L2PortAssignment]:
    """FAILED membership rows still under the attempts cap, oldest first, batch-capped.

    The background auto-retry channel's per-tick L2 candidate set, the due_failed_rows
    analogue. It carries the same drive rule, wiring_due.tick_would_drive (issue
    #1190): a row with a pinned non-retryable reason and a build-direction row of a
    frozen reservation are not candidates, so they cannot fill the batch; the caller
    keeps both checks for a reservation frozen after this select.

    RETRY-ONLY, so it also filters on the issue #817 drive claim and takes FOR UPDATE
    SKIP LOCKED on the ledger table, exactly like due_failed_rows: a row another
    channel is currently driving is not a candidate. The per-row compare-and-swap in
    wiring_claim.WiringRowClaims.claim is the real guard; the reconcile's stale-build
    widening reader deliberately carries none of these predicates (see wiring_claim's
    and wiring_due's module docstrings).
    """
    now = now or datetime.now(timezone.utc)
    result = await db.execute(
        select(L2PortAssignment)
        .where(
            L2PortAssignment.status == "FAILED",
            L2PortAssignment.attempts < max_attempts,
            unclaimed(L2PortAssignment, now),
            tick_would_drive(L2PortAssignment),
        )
        .order_by(L2PortAssignment.created_at.asc())
        .limit(limit)
        .with_for_update(skip_locked=True, of=L2PortAssignment.__table__)
    )
    return list(result.scalars().all())


async def count_active_memberships_for_vlan(
    db: AsyncSession,
    vlan_assignment_id: uuid.UUID | str,
) -> int:
    """Count ACTIVE membership rows referencing a vlan_assignment (allocation coupling).

    The allocation lifecycle hinge (ADR 0009 Decision 4): a fabric's VLAN-number
    allocation is released when its last ACTIVE membership leaves. The reconcile calls
    this after driving removes and adds; a zero count means the allocation is orphaned
    and the caller releases the vlan_assignments row.
    """
    vlan_uuid = _as_uuid(vlan_assignment_id)
    result = await db.execute(
        select(func.count())
        .select_from(L2PortAssignment)
        .where(
            L2PortAssignment.vlan_assignment_id == vlan_uuid,
            L2PortAssignment.status == "ACTIVE",
        )
    )
    return int(result.scalar_one())


def _row_get(row, name: str):
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def _strictly_after(a, b) -> bool:
    """True if timestamp a is strictly after b, treating None as oldest."""
    if a is None:
        return False
    if b is None:
        return True
    return a > b


def compute_backfill_l2_memberships(runs, vlan_assignments) -> list[dict]:
    """Reconstruct currently-live L2 memberships from execution_run rows (migration 0019).

    `runs` is any iterable exposing reservation_id, device_id (the switch), action,
    status, port_a (the port), created_at. `vlan_assignments` exposes id, reservation_id,
    switch_device_ids (list), status. Dicts or attribute objects both work.

    A membership is live when its latest SUCCESS add_to_vlan for a (reservation, switch,
    port) is not followed by a SUCCESS remove_from_vlan (the compute_backfill_assignments
    pattern, applied to VLAN ports). Each live membership is mapped to the reservation's
    ACTIVE vlan_assignment whose switch_device_ids contains the switch; a membership with
    no such allocation is skipped (nothing to key it to). Returns a list of dicts with
    reservation_id, vlan_assignment_id, switch_device_id, port. Rows with missing fields
    are skipped so a malformed historical payload cannot break the migration.

    Kept in sync with the frozen copy embedded in migration 0019: migrations must not
    import live application code, so the two copies are intentionally duplicated.
    """
    latest_add: dict[tuple, object] = {}
    latest_remove: dict[tuple, object] = {}

    for r in runs:
        if _row_get(r, "status") != "SUCCESS":
            continue
        action = _row_get(r, "action")
        if action not in ("add_to_vlan", "remove_from_vlan"):
            continue
        reservation_id = _row_get(r, "reservation_id")
        switch_id = _row_get(r, "device_id")
        port = _row_get(r, "port_a")
        if reservation_id is None or switch_id is None or port is None:
            continue
        key = (reservation_id, switch_id, str(port))
        created = _row_get(r, "created_at")
        target = latest_add if action == "add_to_vlan" else latest_remove
        prev = target.get(key)
        if prev is None or _strictly_after(created, prev):
            target[key] = created

    # Build a per-reservation lookup: switch_device_id -> vlan_assignment_id, from the
    # ACTIVE allocations. A switch listed in more than one ACTIVE allocation for the same
    # reservation is not reconstructable unambiguously, so the last one wins (a benign
    # tie: both are the same reservation's VLAN, and re-add on the first heal is harmless).
    alloc_by_res_switch: dict[tuple, object] = {}
    for va in vlan_assignments:
        if _row_get(va, "status") != "ACTIVE":
            continue
        res_id = _row_get(va, "reservation_id")
        va_id = _row_get(va, "id")
        sids = _row_get(va, "switch_device_ids") or []
        for sid in sids:
            alloc_by_res_switch[(res_id, str(sid))] = va_id

    result: list[dict] = []
    for key, add_created in latest_add.items():
        remove_created = latest_remove.get(key)
        if remove_created is not None and not _strictly_after(add_created, remove_created):
            # Removed at or after the latest add: the port is no longer a member.
            continue
        reservation_id, switch_id, port = key
        va_id = alloc_by_res_switch.get((reservation_id, str(switch_id)))
        if va_id is None:
            continue
        result.append(
            {
                "reservation_id": reservation_id,
                "vlan_assignment_id": va_id,
                "switch_device_id": switch_id,
                "port": port,
            }
        )
    return result
