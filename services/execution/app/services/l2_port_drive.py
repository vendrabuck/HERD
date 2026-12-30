"""Which pass drives a port of a reservation now (WIRE-L2-10).

A pass holds a live claim on a row of the port while it drives it: a join from its start
(`l2_join_start`), a retry's removal from its claim (`WiringRowClaims.claim`), a stale join a
save or a teardown removes from its park (`ParkHolds`). The one drive under no claim is the
removal of an ACTIVE row, and no join is started while the port has one.

Two rules follow, and this module holds both:

- `another_pass_drives` is asked, over the port's rows, before a port is driven into a VLAN
  number or out of it, and before a failure is written by key. While one pass drives the port
  one way, no other pass drives it the other way for the same number, whichever allocation
  each row names, and a save that meets such a drive is applied again (`ParkHolds.opposed`).
- `not_held_by_another` is the condition of a write by key: a row under a live claim is
  written by the pass that took the claim. A write by row id has the same condition in
  `wiring_claim.claim_write_clauses`.

Live means that the claim ends later than now, by the clock of the pass that asks. A start, a
park, and a failure ask and write under the rows' lock, so no claim is taken between the two; a
retry's removal commits its claim and then asks, so a start that came first is seen and a later
one finds the claim. A claim is not renewed, and a pass that died holds its port until its
claim ends.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.wiring_claim import ParkHolds, claim_is_live, unclaimed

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
_RANKED = {"ACTIVE": 0, "FAILED": 1}
ROW_STATUS_RANK = case(_RANKED, value=L2PortAssignment.status, else_=len(_RANKED))
KEY_ROW_ORDER = (ROW_STATUS_RANK, L2PortAssignment.created_at.asc(), L2PortAssignment.id.asc())


def is_started_join(row: L2PortAssignment) -> bool:
    """True for a join another pass is driving: FAILED, intended ACTIVE, under a live claim
    (`l2_join_start`, WIRE-L2-9). No pass but its holder writes, parks, or releases it; the
    terminal teardown alone turns its direction."""
    return (row.status, row.intended) == ("FAILED", "ACTIVE") and claim_is_live(row.claimed_until)


def not_held_by_another(own_claim: datetime | None = None):
    """SQL: no other pass holds the row: it is under no live claim, or under `own_claim`, the
    stamp the asking pass wrote on it."""
    free = unclaimed(L2PortAssignment, datetime.now(timezone.utc))
    return free if own_claim is None else or_(free, L2PortAssignment.claimed_until == own_claim)


async def live_rows_of_port(
    db: AsyncSession, res, switch, port: str, *, lock: bool = True
) -> list[L2PortAssignment]:
    """The reservation's rows of the port that are not RELEASED, in `KEY_ROW_ORDER`, read as
    they stand and, with `lock`, locked to the transaction's end (nothing on SQLite).

    They are locked in id order (PostgreSQL locks above the sort) and ranked after: a commit
    can change a row's rank while a pass waits, and two passes that lock one port's rows in
    different orders deadlock."""
    stmt = (
        select(L2PortAssignment)
        .where(
            L2PortAssignment.reservation_id == res,
            L2PortAssignment.switch_device_id == switch,
            L2PortAssignment.port == port,
            L2PortAssignment.status != "RELEASED",
        )
        .order_by(L2PortAssignment.id)
        .execution_options(populate_existing=True)
    )
    rows = (await db.execute(stmt.with_for_update() if lock else stmt)).scalars()
    return sorted(rows, key=lambda r: (_RANKED.get(r.status, len(_RANKED)), r.created_at, r.id))


def membership_key(row: L2PortAssignment) -> tuple[str, str, str]:
    """A membership row as a pass keys its work on it: switch id, port, allocation id."""
    return str(row.switch_device_id), row.port, str(row.vlan_assignment_id)


async def another_pass_drives(
    db: AsyncSession,
    rows: list[L2PortAssignment],
    *,
    toward: str,
    allocation_id: uuid.UUID | None,
    holds: ParkHolds | None = None,
) -> L2PortAssignment | None:
    """The row of a port under which another pass drives it now, so that the asking pass must
    not drive it `toward` ACTIVE (into the number of `allocation_id`) or RELEASED (out of it);
    None when it may. `rows` are the port's rows as the caller read them, without a row the
    caller holds itself.

    In the way of a join: any started join, since a port is joined once, and a removal from
    the same number. In the way of a removal: a started join in the same number. Rows on two
    allocations are compared by their VLAN numbers, read only when a row on another allocation
    is being driven the other way: a removal touches only the number it names
    (docs/DRIVERS.md), so one from another number is in nobody's way.

    `holds`, a save's ledger, is told of the drive (`ParkHolds.opposed`), so the save is not
    stamped and is applied again, unless it is the very join the save asks for: its holder
    records the outcome on a row in the join direction, which a retry finds."""
    driven = [r for r in rows if r.status == "FAILED" and claim_is_live(r.claimed_until)]
    if toward == "ACTIVE":
        found = next((r for r in driven if r.intended == "ACTIVE"), None)
    else:
        found = None
    if found is None:
        opposite = [r for r in driven if r.intended != toward]
        found = await _of_the_same_number(db, opposite, allocation_id)
    if found is None:
        return None
    asked_for = found.intended == toward and found.vlan_assignment_id == allocation_id
    if holds is not None and not asked_for:
        holds.opposed.add(membership_key(found))
    return found


async def _of_the_same_number(
    db: AsyncSession, rows: list[L2PortAssignment], allocation_id: uuid.UUID | None
) -> L2PortAssignment | None:
    """The first of `rows` on `allocation_id`, else on another allocation of its number. With
    no allocation named, the first row."""
    for row in rows:
        if allocation_id is None or row.vlan_assignment_id == allocation_id:
            return row
    if not rows:
        return None
    allocations = {allocation_id, *(row.vlan_assignment_id for row in rows)}
    found = await db.execute(
        select(VlanAssignment.id, VlanAssignment.vlan_id).where(VlanAssignment.id.in_(allocations))
    )
    numbers = {row.id: row.vlan_id for row in found}
    number = numbers.get(allocation_id)
    if number is None:
        return None
    return next((row for row in rows if numbers.get(row.vlan_assignment_id) == number), None)
