"""The rows of one port of a reservation, and which of them another pass is driving now."""

from __future__ import annotations

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l2_port_assignment import L2PortAssignment
from app.services.wiring_claim import claim_is_live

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


def is_started_join(row: L2PortAssignment) -> bool:
    """True for a join another pass is driving: FAILED, intended ACTIVE, under a live claim
    (`l2_join_start`, WIRE-L2-9). No pass but its holder writes, parks, or releases it; the
    terminal teardown alone turns its direction."""
    return (row.status, row.intended) == ("FAILED", "ACTIVE") and claim_is_live(row.claimed_until)


async def live_rows_of_port(db: AsyncSession, res, switch, port: str) -> list[L2PortAssignment]:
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


def membership_key(row: L2PortAssignment) -> tuple[str, str, str]:
    """A membership row as a pass keys its work on it: switch id, port, allocation id."""
    return str(row.switch_device_id), row.port, str(row.vlan_assignment_id)
