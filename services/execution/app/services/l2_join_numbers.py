"""Which VLAN number each join of a wiring pass is driven with, and what is recorded on a
join that is assigned none (WIRE-VLAN-3)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.models.l2_port_assignment import L2PortAssignment
from app.services import l2_membership_service, vlan_service
from app.services.vlan_service import FabricResolver
from app.services.wiring_claim import WiringRowClaims, write_guard

logger = logging.getLogger(__name__)

# The fixed log action for a pending L2 join the retry could assign no VLAN number (#2190).
ALLOCATION_REFUSED_ACTION = "wiring_retry_allocation_refused"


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
    allocation is seeded with the add switches as its switch_device_ids; the reconcile
    then stamps the transit-inclusive definition scope over it via
    _refresh_allocation_scopes before the define pre-pass reads it (issue #442). The
    retry channel resolves through here with no wires in hand, so its allocations keep
    the add-switch seed until the next fork-driven reconcile widens them.

    Fail closed (issue #1003): a fabric lookup that cannot be answered raises
    TransientUpstreamError, which NAKs the reconcile, leaves the retry tick's rows
    FAILED, and answers 503 on the manual retry. Nothing is allocated.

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
