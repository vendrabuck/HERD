"""Which VLAN number each join of a wiring pass is driven with, what is recorded on a join
that is assigned none (WIRE-VLAN-3), and how a retry's join leaves an allocation that no
longer reaches its switch (WIRE-RETRY-32)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError

from app.models.l2_port_assignment import L2PortAssignment
from app.services import l2_membership_service, vlan_service
from app.services.l1_assignment_service import hold_wiring_state
from app.services.l2_membership_service import (
    JOIN_MOVED_PENDING_REMOVAL,
    _log_moved_join_parked,
    _park_moved_join,
    _pending_join_elsewhere,
    membership_owes_undo,
)
from app.services.l2_port_drive import live_rows_of_port
from app.services.ledger_live_key import insert_live_row, lose_round_on_unique_refusal
from app.services.vlan_service import FabricResolver, hold_active_allocation
from app.services.wiring_claim import WiringRowClaims, settle_guard

logger = logging.getLogger(__name__)

# The fixed log actions for a join a pass could assign no VLAN number: a retry's (tick or
# manual) and a save's.
RETRY_ALLOCATION_REFUSED_ACTION = "wiring_retry_allocation_refused"
SAVE_ALLOCATION_REFUSED_ACTION = "wiring_save_allocation_refused"
# What a row that names no allocation holds in its allocation column.
NO_ALLOCATION = uuid.UUID(int=0)


@dataclass(frozen=True)
class JoinNumbers:
    """What a reservation's joins of one pass were assigned. Every switch asked for is in
    exactly one of the two."""

    # The allocation each switch's joins are driven on: (vlan_assignment_id, vlan_id).
    allocations: dict[str, tuple[uuid.UUID, int]]
    # The fixed reason recorded on the joins of a switch whose component assigns none.
    refused: dict[str, str]


async def resolve_add_allocations(
    reservation_id: str,
    add_switch_ports: set[tuple[str, str]],
    get_db_session,
    resolver: FabricResolver | None = None,
    *,
    recorded: tuple[type[Exception], ...],
) -> JoinNumbers:
    """Resolve the allocation of each switch gaining a member, one per component.

    Groups the switches that have at least one ADD by their CURRENT fabric id (the
    connected-component key cabling computes on the current graph) and resolves one
    allocation per group through find_or_assign_allocation, which reuses this
    reservation's allocation that reaches the component and otherwise allocates a
    number no other live allocation in reach holds (issue #1003). Allocation happens
    on a component's FIRST built membership (ADR 0009 Decision 4): only switches with
    an add are grouped, so a component with no add allocates nothing here. A NEW
    allocation is seeded with the add switches as its switch_device_ids; before the define
    pre-pass reads them, a save stamps the transit-inclusive definition scope over it
    (_refresh_allocation_scopes, issue #442) and a retry adds that scope's switches to it
    (vlan_service.widen_definition_scope).

    Fail closed (issue #1003): a fabric lookup that cannot be answered raises
    TransientUpstreamError, which NAKs the reconcile, leaves the retry tick's rows
    FAILED, and answers 503 on the manual retry. Nothing is allocated for that
    component; one resolved before it keeps the allocation it was answered.

    `recorded` names the refusals (of vlan_service.ALLOCATION_REFUSALS) this pass records
    on the joins that needed the number: each switch of such a component is then in
    `refused`, and the other components are still resolved. Any other refusal is raised.
    """
    resolver = resolver if resolver is not None else FabricResolver()
    components: dict[uuid.UUID, list[str]] = {}
    for sid in sorted({sid for sid, _port in add_switch_ports}):
        components.setdefault(await resolver.fabric_of(sid), []).append(sid)

    numbers = JoinNumbers({}, {})
    async with get_db_session() as db:
        for fid, sids in components.items():
            try:
                allocation = await vlan_service.find_or_assign_allocation(
                    db, reservation_id, fid, sids, resolver
                )
            except recorded as exc:
                numbers.refused.update(dict.fromkeys(sids, exc.row_reason))
            else:
                numbers.allocations.update(dict.fromkeys(sids, allocation))
    return numbers


def log_refused_join(reservation_id, switch_id, port: str, reason: str, *, action: str) -> None:
    """The one warning of a pass for a join it could assign no number; `action` is the pass's."""
    logger.warning(
        "No VLAN number for the join of reservation %s on switch %s port %s (%s); it is not "
        "driven this pass, the rest is",
        reservation_id,
        switch_id,
        port,
        reason,
        extra={
            "action": action,
            "reservation_id": str(reservation_id),
            "switch_id": str(switch_id),
        },
    )


async def record_refused_join(
    get_db_session,
    reservation_id: uuid.UUID | str,
    switch_id: uuid.UUID | str,
    port: str,
    reason: str,
    *,
    read: L2PortAssignment | None,
    claims: WiringRowClaims,
) -> bool:
    """Record that this pass could assign the port's join no VLAN number: the port has a row
    FAILED intended ACTIVE with the fixed `reason`, unclaimed, one attempt more. False, and
    nothing recorded, when the row read is no pending join any more: another pass joined the
    port, or, on an older fork, released the row or turned it to its removal.

    The one record of a refusal, of a save and of a retry (WIRE-VLAN-3, WIRE-RETRY-8).
    `read` is the port's pending join as the pass read it, None when it has none.

    Nothing is driven for the join, so nothing is recorded that says it was: a new
    row names no allocation, and an ended reservation gets no row and no write, since its
    teardown settles the rows it finds, and may be over. A pending join is written
    by row id, its allocation kept, and only while it is as read and no other pass holds it:
    a newer outcome stays, and of two passes refused at once one counts an attempt. One that
    names an ACTIVE allocation is parked there as an owed removal, beside a new row, as the
    start of a join parks it: that number is out of the component's reach, and the retry
    drives no join on a row that owes a removal. A port that still owes the removal of a lost
    join gets no row: that one becomes the pending join once the removal succeeded.
    """

    async def _record(db, *, row_id=None) -> None:
        await l2_membership_service.record_l2_failed(
            db,
            reservation_id,
            # The row written by id keeps its allocation.
            NO_ALLOCATION if row_id is None else None,
            switch_id,
            port,
            1,
            reason,
            intended="ACTIVE",
            row_id=row_id,
            claims=claims,
        )

    async with get_db_session() as db:
        if await hold_wiring_state(db, reservation_id):
            await db.rollback()
            return True
        if read is None:
            if await membership_owes_undo(db, reservation_id, switch_id, port):
                await db.rollback()
            else:
                await _record(db)
            return True
        async with settle_guard(db, read, claims) as writable:
            if writable:
                if await _pending_join_elsewhere(db, read.id, NO_ALLOCATION) is None:
                    await _record(db, row_id=read.id)
                else:
                    await _record(db)
                return True
            now = await db.get(L2PortAssignment, read.id, populate_existing=True)
            return now is not None and now.status == "FAILED" and now.intended == "ACTIVE"


async def move_pending_join(
    get_db_session, read: L2PortAssignment, va_id: uuid.UUID, *, claims: WiringRowClaims
) -> bool:
    """Move a pending join a retry read, whose ACTIVE allocation no longer reaches the switch,
    to `va_id`, the allocation it was assigned instead; whether the join may be started there.

    The row read goes to `va_id` as it is, with its attempts and its reason: nothing was driven
    yet. A row of the port in its place owes the removal from the allocation it left, as when a
    save's join leaves an ACTIVE one (WIRE-LEDGER-3); both are written in one commit. It is the
    join that keeps its row, so a save that read the row before finds the join on it, claimed,
    ACTIVE, or pending, as it does when a retry moves a join off a RELEASED allocation.

    When the port has a pending join on `va_id` already, that one stands for it and is driven
    as the row it is: the row read owes the removal. Nothing is written when the reservation has
    ended, when `va_id` was released since, when the row is not as it was read, and when the
    port is ACTIVE or has a row on `va_id` that owes a removal: a later pass reads what the
    rows then say."""
    left = read.vlan_assignment_id
    async with get_db_session() as db:
        if await hold_wiring_state(db, read.reservation_id) or not await hold_active_allocation(
            db, va_id
        ):
            await db.rollback()
            return False
        # All of the port's rows, in the one order every pass locks them in.
        rows = await live_rows_of_port(db, read.reservation_id, read.switch_device_id, read.port)
        async with settle_guard(db, read, claims) as writable:
            if not writable or any(row.status == "ACTIVE" for row in rows):
                return False
            there = next((row for row in rows if row.vlan_assignment_id == va_id), None)
            if there is not None:
                if (there.status, there.intended) == ("FAILED", "ACTIVE") and (
                    await _park_moved_join(db, read.id, left)
                ):
                    _log_moved_join_parked(there, left)
                return False
            own = next(row for row in rows if row.id == read.id)
            own.vlan_assignment_id = va_id
            try:
                # Before the insert below: a port has one live row on each allocation.
                await db.flush()
            except IntegrityError as exc:  # a row this pass did not wait for is on it now
                await lose_round_on_unique_refusal(db, exc)
                return False
            owed = L2PortAssignment(
                reservation_id=read.reservation_id,
                vlan_assignment_id=left,
                switch_device_id=read.switch_device_id,
                port=read.port,
                status="FAILED",
                intended="RELEASED",
                attempts=0,
                last_error=JOIN_MOVED_PENDING_REMOVAL,
            )
            if not await insert_live_row(
                db, owed, f"L2 owed removal of switch {own.switch_device_id}"
            ):
                return False
            _log_moved_join_parked(own, left)
            return True


async def drivable_joins(
    reservation_id: str,
    add_keys: set[tuple[str, str]],
    numbers: JoinNumbers,
    failed_rows: list[L2PortAssignment],
    get_db_session,
) -> list[dict]:
    """The joins a save drives, one op per (switch, port) that has a number. The refusal of
    each other one is recorded, on the port's oldest pending join in `failed_rows`, the
    FAILED rows the save read, oldest first."""
    pending: dict[tuple[str, str], L2PortAssignment] = {}
    for row in failed_rows:
        if row.intended == "ACTIVE":
            pending.setdefault((str(row.switch_device_id), row.port), row)

    adds: list[dict] = []
    for switch_id, port in add_keys:
        if (reason := numbers.refused.get(switch_id)) is not None:
            log_refused_join(
                reservation_id, switch_id, port, reason, action=SAVE_ALLOCATION_REFUSED_ACTION
            )
            row = pending.get((switch_id, port))
            args = (get_db_session, reservation_id, switch_id, port, reason)
            if not await record_refused_join(*args, read=row, claims=WiringRowClaims()):
                # The port is wanted and the version is stamped: the retry finds it by its row.
                await record_refused_join(*args, read=None, claims=WiringRowClaims())
            continue
        va_id, vlan_id = numbers.allocations[switch_id]
        adds.append(
            {
                "switch_device_id": switch_id,
                "port": port,
                "vlan_assignment_id": va_id,
                "vlan_id": vlan_id,
            }
        )
    return adds
