"""Which VLAN number each join of a wiring pass is driven with, and what is recorded on a
join that is assigned none (WIRE-VLAN-3)."""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select

from app.models.l2_port_assignment import L2PortAssignment
from app.services import l2_membership_service, vlan_service
from app.services.vlan_service import ALLOCATION_REFUSALS, FabricResolver
from app.services.wiring_claim import WiringRowClaims, write_guard

logger = logging.getLogger(__name__)

# The fixed log action for a pending L2 join the retry could assign no VLAN number (#2190).
ALLOCATION_REFUSED_ACTION = "wiring_retry_allocation_refused"


async def resolve_add_allocations(
    reservation_id: str,
    add_switch_ports: set[tuple[str, str]],
    get_db_session,
    resolver=None,
    *,
    refused: dict[str, str] | None = None,
) -> dict[str, tuple[uuid.UUID, int]]:
    """Resolve (vlan_assignment_id, vlan_id) per switch for the components gaining a member.

    Groups the switches that have at least one ADD by their CURRENT fabric id (the
    connected-component key cabling computes on the current graph) and resolves one
    allocation per group through find_or_assign_allocation, which reuses this
    reservation's allocation that reaches the component and otherwise allocates a
    number no other live allocation in reach holds (issue #1003). Allocation happens
    on a component's FIRST built membership (ADR 0009 Decision 4): only switches with
    an add are grouped, so a component with no add allocates nothing here. A NEW
    allocation is seeded with the add switches as its switch_device_ids; the reconcile
    then stamps the transit-inclusive definition scope over it via
    _refresh_allocation_scopes before the define pre-pass reads it (issue #442). The
    retry channel resolves through here with no wires in hand, so its allocations keep
    the add-switch seed until the next fork-driven reconcile widens them.

    Fail closed (issue #1003): a fabric lookup that cannot be answered raises
    TransientUpstreamError, which NAKs the reconcile, leaves the retry tick's rows
    FAILED, and answers 503 on the manual retry. Nothing is allocated.

    A component that is assigned no number (vlan_service.ALLOCATION_REFUSALS) raises too
    when `refused` is None, the reconcile: its event is dead-lettered (WIRE-VLAN-3) or
    redelivered. The retry passes a dict (issue #2190): each switch of such a component
    is added to it with the refusal's fixed row reason and is absent from the answer, and
    the reservation's other components are still resolved.
    """
    resolver = resolver if resolver is not None else FabricResolver()
    switch_ids = sorted({sid for sid, _port in add_switch_ports})
    switch_fabric: dict[str, uuid.UUID] = {}
    for sid in switch_ids:
        switch_fabric[sid] = await resolver.fabric_of(sid)

    fabric_switches: dict[uuid.UUID, list[str]] = {}
    for sid, fid in switch_fabric.items():
        fabric_switches.setdefault(fid, []).append(sid)

    fabric_alloc: dict[uuid.UUID, tuple[uuid.UUID, int]] = {}
    async with get_db_session() as db:
        for fid, sids in fabric_switches.items():
            try:
                fabric_alloc[fid] = await vlan_service.find_or_assign_allocation(
                    db, reservation_id, fid, sids, resolver
                )
            except ALLOCATION_REFUSALS as exc:
                if refused is None:
                    raise
                refused.update(dict.fromkeys(sids, exc.row_reason))

    return {sid: fabric_alloc[fid] for sid, fid in switch_fabric.items() if fid in fabric_alloc}


async def record_refused_join(
    row: L2PortAssignment,
    reason: str,
    as_read: tuple[str, int, str | None],
    claims: WiringRowClaims,
    get_db_session,
) -> None:
    """Record on one pending join that this pass could assign it no VLAN number (#2190).

    One failure with the fixed `reason` and one attempt, by row id, its allocation kept.
    The row was never claimed (nothing is driven for it), so the write runs under
    write_guard: a row another pass holds is not written and joins claims.lost. Under
    that lock the row must also still be the one this pass read (`as_read`, its
    _row_snapshot entry, and its allocation). A row another writer recorded on
    meanwhile is left as it stands: a second replica's tick that was refused for the same
    read counts no second attempt, and a save's newer outcome is not replaced.
    """
    logger.warning(
        "wiring retry: no VLAN number for the pending join of reservation %s on switch %s "
        "port %s (%s); the join is not driven this pass, the other rows are",
        row.reservation_id,
        row.switch_device_id,
        row.port,
        reason,
        extra={
            "action": ALLOCATION_REFUSED_ACTION,
            "reservation_id": str(row.reservation_id),
            "switch_id": str(row.switch_device_id),
        },
    )
    async with (
        get_db_session() as db,
        write_guard(db, L2PortAssignment, row.id, claims) as writable,
    ):
        if not writable:
            return
        now = (
            await db.execute(
                select(
                    L2PortAssignment.attempts,
                    L2PortAssignment.last_error,
                    L2PortAssignment.vlan_assignment_id,
                ).where(L2PortAssignment.id == row.id)
            )
        ).first()
        if now is None or tuple(now) != (*as_read[1:], row.vlan_assignment_id):
            return
        await l2_membership_service.record_l2_failed(
            db,
            row.reservation_id,
            None,
            row.switch_device_id,
            row.port,
            1,
            reason,
            intended="ACTIVE",
            row_id=row.id,
            claims=claims,
        )
