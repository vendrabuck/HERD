"""An admin settles by hand one wiring row of an ended reservation (WIRE-RETRY-27 to
WIRE-RETRY-30, issues #2177 and #2191).

Some FAILED rows of an ended reservation are driven by no channel: a removal owed on a
switch inventory no longer has, a build with a pinned reason, a build another pass held a
claim on while the teardown ran. An admin checks the switch by hand and settles the row
RELEASED with a recorded reason. HERD drives no removal for the row, and the stored text
says so.

The write is one compare-and-swap: the row is FAILED, as the admin read it (`settle_token`),
under no live drive claim, and on a frozen reservation. It takes no claim of its own, since
it drives nothing for the row: a pass that claims first makes it refuse, and a pass that
comes after finds a row that is no longer FAILED.

On L2 the reservation-wide allocation check of WIRE-VLAN-4 follows, in its own transactions,
so an allocation only this row named is released and its VLAN deleted where HERD created it.
The row stays settled whatever the check does. A process that dies, a database error, or a
live claim on another row can leave the allocation ACTIVE, and only another settle, or
a retry pass that applies another row of the reservation, would look again; either may never
come. So the same call on a row settled here writes nothing and runs the check again.

A number a port may be in with no row naming it (section 13 of the wiring specification: a
join that landed and was never recorded) must not be freed unseen. `require_checked_vlans`
is the one place that asks the admin to confirm such numbers, and the check after the settle
releases only the row's own allocation and the confirmed ones.
"""

from __future__ import annotations

import hmac
import json
import logging
import uuid
from datetime import datetime, timezone

from herd_common.webhooks import sign_body
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.l1_assignment_service import get_wiring_state
from app.services.vlan_service import reservation_orphaned_allocations
from app.services.wiring.upstream import UpstreamReader, open_reader
from app.services.wiring_claim import claim_is_live, unclaimed
from app.services.wiring_due import reservation_frozen

logger = logging.getLogger(__name__)

SETTLE_MODELS = {
    "l1": L1ConnectionAssignment,
    "l2": L2PortAssignment,
    "l3": RouteAssignment,
}
# What identifies a row's wiring on each layer, beside the columns every layer has.
_LAYER_FACTS = {
    "l1": ("switch_device_id", "port_a", "port_b", "physical_connection_id"),
    "l2": ("switch_device_id", "port", "vlan_assignment_id"),
    "l3": ("device_id", "routes"),
}
_SHARED_FACTS = ("id", "reservation_id", "status", "intended", "attempts", "last_error")
# The first bytes of the message a settle token is the digest of. Nothing else HERD signs
# under the same key starts with them.
TOKEN_PURPOSE = "wiring-settle-token:"

# Every row settled here stores a `last_error` that starts with this, and no other writer
# writes it: it is how such a row is told from one whose removal HERD drove.
SETTLED_BY_HAND_PREFIX = "settled by an admin, HERD drove no removal"
# The longest text stored. The admin's part is bounded by the request, so only the row's
# earlier error is ever cut.
SETTLED_TEXT_MAX_LENGTH = 2000
CUT_MARK = " [cut]"
_WAS = {"ACTIVE": "a build that was not confirmed", "RELEASED": "a removal that was owed"}

SETTLED_ACTION = "wiring_row_settled_by_hand"
CHECK_FAILED_ACTION = "wiring_settle_allocation_check_failed"

NOT_ENDED = (
    "Reservation wiring is not frozen; a wiring row is settled by hand only after the "
    "reservation has ended"
)
NOT_FOUND = "Wiring row not found"
NOT_FAILED = "Wiring row is ACTIVE; only a FAILED row is settled by hand"
ALREADY_RELEASED = "Wiring row is already RELEASED"
CLAIMED = "Another pass is driving this wiring row; read its status again and retry later"
CHANGED = "Wiring row changed since it was read; read its status again"
VLANS_NOT_CHECKED = "vlan_numbers_not_checked"
VLANS_NOT_CHECKED_MESSAGE = (
    "A port of this reservation may still be in these VLANs with no wiring row naming them. "
    "Remove its ports from them on the switches, then send the numbers in checked_vlan_ids"
)


class SettleRefused(Exception):
    """The settle is refused and nothing was written: the answer's status and detail."""

    def __init__(self, status_code: int, detail: str | dict) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def settle_token(layer: str, row) -> str:
    """The keyed SHA-256 of the row as it is read, under the key every service holds
    (AUTH_SECRET_KEY): every column whose change makes the admin's check stale. The status
    answer sends it and the settle compares it. 64 hex digits: `sign_body`'s without the
    scheme a webhook's header names."""
    facts = {name: getattr(row, name) for name in _SHARED_FACTS + _LAYER_FACTS[layer]}
    canonical = json.dumps({"layer": layer, **facts}, sort_keys=True, default=str)
    signed = sign_body(f"{TOKEN_PURPOSE}{canonical}".encode(), settings.secret_key)
    return signed.removeprefix("sha256=")


def is_settled_by_hand(row) -> bool:
    """True for a row this module settled, never for one whose removal HERD drove."""
    return row.status == "RELEASED" and (row.last_error or "").startswith(SETTLED_BY_HAND_PREFIX)


def settled_text(reason: str, actor_id: uuid.UUID, intended: str, last_error: str | None) -> str:
    """The text stored on the row: the fixed prefix, the admin's user id and reason, what the
    row was, and its earlier error, which alone is cut to fit, ending in CUT_MARK."""
    text = f"{SETTLED_BY_HAND_PREFIX}; user {actor_id}; reason: {reason}; it was {_WAS[intended]}"
    if not last_error:
        return text
    text += "; last error: "
    room = SETTLED_TEXT_MAX_LENGTH - len(text)
    if len(last_error) > room:
        last_error = last_error[: room - len(CUT_MARK)] + CUT_MARK
    return text + last_error


async def _active_allocations(db: AsyncSession, reservation_id) -> dict[uuid.UUID, int]:
    rows = await db.execute(
        select(VlanAssignment.id, VlanAssignment.vlan_id).where(
            VlanAssignment.reservation_id == reservation_id, VlanAssignment.status == "ACTIVE"
        )
    )
    return {va_id: vlan_id for va_id, vlan_id in rows}


async def require_checked_vlans(db: AsyncSession, row, checked: set[int]) -> set[uuid.UUID]:
    """The ACTIVE allocations the check may release beside the row's own, or SettleRefused
    naming the VLAN numbers the admin has not confirmed.

    A retry drives a join on another allocation than the one its row names when that one is
    not ACTIVE (WIRE-RETRY-8). So a number needs confirming when:

    - no ACTIVE and no FAILED row names its allocation, which the check would release;
    - the row being settled is such a join: any number of the reservation may hold its port;
    - another such join is still FAILED: its port may be in the settled row's own number.
    """
    active = await _active_allocations(db, row.reservation_id)
    own = row.vlan_assignment_id
    ask = set(await reservation_orphaned_allocations(db, row.reservation_id)) - {own}
    if row.intended == "ACTIVE" and own not in active:
        ask |= set(active)
    elsewhere = await db.scalar(
        select(L2PortAssignment.id)
        .where(
            L2PortAssignment.reservation_id == row.reservation_id,
            L2PortAssignment.id != row.id,
            L2PortAssignment.status == "FAILED",
            L2PortAssignment.intended == "ACTIVE",
            L2PortAssignment.vlan_assignment_id.not_in(list(active)),
        )
        .limit(1)
    )
    if elsewhere is not None and own in active:
        ask.add(own)
    missing = sorted({active[va_id] for va_id in ask & set(active)} - checked)
    if missing:
        raise SettleRefused(
            409,
            {
                "error": VLANS_NOT_CHECKED,
                "message": VLANS_NOT_CHECKED_MESSAGE,
                "vlan_ids": missing,
            },
        )
    return {va_id for va_id, vlan_id in active.items() if vlan_id in checked}


def _judge(layer: str, row, token: str) -> bool:
    """True when the row may be settled, False when this route settled it before; raises
    SettleRefused otherwise."""
    if row is None:
        raise SettleRefused(404, NOT_FOUND)
    if is_settled_by_hand(row):
        return False
    if row.status == "RELEASED":
        raise SettleRefused(409, ALREADY_RELEASED)
    if row.status != "FAILED":
        raise SettleRefused(409, NOT_FAILED)
    if claim_is_live(row.claimed_until):
        raise SettleRefused(409, CLAIMED)
    # As bytes: compare_digest raises on a str that is not ASCII.
    if not hmac.compare_digest(settle_token(layer, row).encode(), token.encode()):
        raise SettleRefused(409, CHANGED)
    return True


async def _write_settled(db: AsyncSession, model, row, text: str) -> None:
    """The one write, a compare-and-swap on the row as it was just judged. The row is locked
    on PostgreSQL; the WHERE is the whole guard on SQLite, where the lock renders nothing."""
    now = datetime.now(timezone.utc)
    guards = [
        model.id == row.id,
        model.status == "FAILED",
        model.intended == row.intended,
        model.attempts == row.attempts,
        model.last_error.is_not_distinct_from(row.last_error),
        unclaimed(model, now),
        reservation_frozen(model),
    ]
    if model is L2PortAssignment:
        guards.append(model.vlan_assignment_id == row.vlan_assignment_id)
    result = await db.execute(
        update(model)
        .where(*guards)
        .values(
            status="RELEASED",
            intended="RELEASED",
            last_error=text,
            released_at=now,
            claimed_until=None,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise SettleRefused(409, CHANGED)
    await db.commit()


async def _settle_row(
    db: AsyncSession, reservation_id, layer: str, row_id, actor_id, body
) -> tuple[str, set[uuid.UUID]]:
    """Judge and write the row: the outcome, and on L2 the allocations the check may release
    (the row's own and the confirmed ones)."""
    model = SETTLE_MODELS[layer]
    state = await get_wiring_state(db, reservation_id)
    if state is None or not state.frozen:
        raise SettleRefused(409, NOT_ENDED)
    row = (
        await db.execute(
            select(model)
            .where(model.id == row_id, model.reservation_id == reservation_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    settle = _judge(layer, row, body.settle_token)
    allocations: set[uuid.UUID] = set()
    if layer == "l2":
        allocations = await require_checked_vlans(db, row, set(body.checked_vlan_ids))
        allocations.add(row.vlan_assignment_id)
    if not settle:
        await db.rollback()
        return "already_settled", allocations
    text = settled_text(body.reason, actor_id, row.intended, row.last_error)
    await _write_settled(db, model, row, text)
    return "settled", allocations


async def _check_allocations(
    reservation_id, allocations: set[uuid.UUID], get_db_session, reader: UpstreamReader | None
) -> list[dict]:
    """The reservation-wide check, over `allocations` only; what became of each of them."""
    from app.services.nats_consumer import _release_reservation_orphaned_allocations

    async with open_reader(reader) as ctx:
        await _release_reservation_orphaned_allocations(
            str(reservation_id), ctx, get_db_session, only=allocations
        )
    async with get_db_session() as db:
        rows = await db.scalars(
            select(VlanAssignment)
            .where(VlanAssignment.id.in_(allocations))
            .order_by(VlanAssignment.vlan_id, VlanAssignment.id)
        )
        return [
            {
                "id": va.id,
                "vlan_id": va.vlan_id,
                "released": va.status == "RELEASED",
                "defined_on": [str(s) for s in va.defined_switch_ids or []],
            }
            for va in rows
        ]


async def settle_wiring_row(
    reservation_id: uuid.UUID,
    layer: str,
    row_id: uuid.UUID,
    actor_id: uuid.UUID,
    body,
    get_db_session,
    *,
    reader: UpstreamReader | None = None,
) -> dict:
    """Settle one FAILED row by hand and, on L2, run the allocation check; the answer.

    Raises SettleRefused with nothing written. Once the row is settled nothing undoes it: an
    Exception from the check is logged by class name and answered as `failed`. A
    cancellation propagates, with the row settled, and the same call again finishes the check.
    """
    async with get_db_session() as db:
        outcome, allocations = await _settle_row(db, reservation_id, layer, row_id, actor_id, body)
    logger.info(
        "Wiring row %s (%s) of reservation %s by user %s: %s by hand, no removal driven",
        row_id,
        layer,
        reservation_id,
        actor_id,
        outcome,
        extra={
            "action": SETTLED_ACTION,
            "reservation_id": str(reservation_id),
            "layer": layer,
            "row_id": str(row_id),
            "actor_id": str(actor_id),
            "outcome": outcome,
        },
    )
    check, checked = "not_applicable", []
    if layer == "l2":
        try:
            checked = await _check_allocations(reservation_id, allocations, get_db_session, reader)
            check = "done"
        except Exception as exc:  # noqa: BLE001 - the row is settled; the call can be repeated
            check = "failed"
            logger.error(
                "The allocation check after the settle of wiring row %s of reservation %s "
                "raised %s; the row stays settled, and the same call runs the check again",
                row_id,
                reservation_id,
                type(exc).__name__,
                extra={
                    "action": CHECK_FAILED_ACTION,
                    "reservation_id": str(reservation_id),
                    "row_id": str(row_id),
                    "error_class": type(exc).__name__,
                },
            )
    return {
        "reservation_id": reservation_id,
        "layer": layer,
        "id": row_id,
        "status": "RELEASED",
        "outcome": outcome,
        "allocation_check": check,
        "allocations": checked,
    }
