"""An owed create_vlan is tried again without a save, and shown until it succeeds (WIRE-VLAN-15).

`owed_defines` is the one answer to "which switches still lack the VLAN", for the retry tick, the
manual retry, and the wiring status. A create is owed while the allocation is `ACTIVE` and has a
port that is joined or is to be joined, its reservation's wiring is not frozen, and the switch is
in its scope and not defined. A switch on which a port of the reservation waits to join
on the allocation is left out: the retry of that row creates the VLAN first (WIRE-VLAN-9), and the
row is what the Wiring tab shows.

Both retry channels go by the rules of a `FAILED` row: the tick takes what is under the attempts
cap, has no pinned reason, and is under no live claim, and the manual retry takes what the cap
leaves out too. They run in the reservation's wiring pass slot, so a save that is creating its own
VLANs is left to do so, and one that arrives meanwhile waits and reads what came of it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby

from sqlalchemy import Text, cast, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.l2_port_assignment import L2PortAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.vlan_define import DefineRecord, owed_switches
from app.services.wiring.upstream import TransientUpstreamError, UpstreamReader, open_reader
from app.services.wiring_claim import claim_is_live
from app.services.wiring_due import STARTED_REASONS, reservation_frozen, retryable_reason

logger = logging.getLogger(__name__)

# One manual retry at a time in a replica holds a pass slot here, which is a database connection
# outside the pool (docs/OPERATIONS.md, "Scaling and sizing"). The tick's turn comes before the lag
# sweep and never beside it, so the two share the one counted for the sweep.
_ONE_MANUAL_TURN = asyncio.Lock()


@dataclass(frozen=True)
class OwedDefine:
    """One switch an allocation names and its VLAN is not on, as one read found it."""

    row: VlanAssignment
    switch_id: str
    record: DefineRecord

    @property
    def id(self) -> uuid.UUID:
        """The same for one allocation and switch in every answer."""
        return uuid.uuid5(self.row.id, self.switch_id)

    @property
    def retryable(self) -> bool:
        from app.services.wiring_retry_service import is_retryable_failure

        return is_retryable_failure(self.record.last_error)

    @property
    def in_progress(self) -> bool:
        """A pass is asking the switch, or the create has not failed: none has asked yet."""
        return claim_is_live(self.record.claimed_until) or self.record == DefineRecord()

    def is_due(self, max_attempts: int) -> bool:
        """`wiring_due.due_again` and the two selection rules of a row, for a record."""
        again = self.record.attempts < max_attempts or self.record.last_error in STARTED_REASONS
        return again and self.retryable and not claim_is_live(self.record.claimed_until)


def _has_a_port():
    """SQL: a port is joined on the allocation, or is to be. One whose rows only owe removals
    crosses no switch any more."""
    row = L2PortAssignment
    return (
        select(row.id)
        .where(
            row.vlan_assignment_id == VlanAssignment.id,
            or_(row.status == "ACTIVE", (row.status == "FAILED") & (row.intended == "ACTIVE")),
        )
        .exists()
    )


async def owed_defines(
    db: AsyncSession, reservation_id: uuid.UUID | None = None
) -> list[OwedDefine]:
    """What is owed, of every reservation or of one, oldest allocation first. One read when nothing
    is: the lists are compared as the text they are stored as, which differs wherever a switch is
    owed, and the few allocations it lets through with nothing owed are sorted out here."""
    wanted = (
        select(VlanAssignment)
        .where(
            VlanAssignment.status == "ACTIVE",
            cast(VlanAssignment.switch_device_ids, Text)
            != cast(VlanAssignment.defined_switch_ids, Text),
            _has_a_port(),
            not_(reservation_frozen(VlanAssignment)),
        )
        .order_by(VlanAssignment.created_at, VlanAssignment.id)
    )
    if reservation_id is not None:
        wanted = wanted.where(VlanAssignment.reservation_id == reservation_id)
    owed = [(row, s) for row in await db.scalars(wanted) for s in owed_switches(row)]
    if not owed:
        return []
    joins = await db.execute(
        select(L2PortAssignment.vlan_assignment_id, L2PortAssignment.switch_device_id).where(
            L2PortAssignment.vlan_assignment_id.in_({row.id for row, _ in owed}),
            L2PortAssignment.status == "FAILED",
            L2PortAssignment.intended == "ACTIVE",
            retryable_reason(L2PortAssignment),
        )
    )
    waited_for = {(va_id, str(switch)) for va_id, switch in joins}
    return [
        OwedDefine(row, s, DefineRecord.of(row, s))
        for row, s in owed
        if (row.id, s) not in waited_for
    ]


async def _drive(owed: Iterable[OwedDefine], reservation_id: uuid.UUID, get_db_session, ctx):
    """Ask the switches of one reservation's `owed` creates, in its pass slot, which the caller
    holds: those the fork still wires, as a pending join is asked again (WIRE-RETRY-6). When the
    fork cannot be read nothing is driven (WIRE-RETRY-7)."""
    from app.services.nats_consumer import (
        _define_pending_for_allocations,
        _derive_l2_definition_scope,
    )

    try:
        wires = await ctx.read_fork_intent(str(reservation_id))
        scope = await _derive_l2_definition_scope(wires, ctx)
    except TransientUpstreamError as exc:
        logger.warning(
            "wiring retry: cannot verify which switches reservation %s still uses (%s); no VLAN "
            "is created for it in this pass",
            reservation_id,
            type(exc).__name__,
            extra={
                "action": "wiring_retry_define_intent_unread",
                "reservation_id": str(reservation_id),
                "error_class": type(exc).__name__,
            },
        )
        return
    chosen: dict[uuid.UUID, dict[str, DefineRecord]] = {}
    for one in owed:
        if one.switch_id in scope:
            chosen.setdefault(one.row.id, {})[one.switch_id] = one.record
    await _define_pending_for_allocations(set(chosen), ctx, get_db_session, retried=chosen)


async def drive_owed_defines(
    owed: list[OwedDefine], get_db_session, reader: UpstreamReader | None
) -> set[uuid.UUID]:
    """Try each of one reservation's `owed` creates once more; the ids of those left to a wiring
    pass of the reservation that is running. Raises what the apply raises."""
    from app.services.nats_consumer import wiring_pass_slot

    reservation_id = owed[0].row.reservation_id
    async with wiring_pass_slot(get_db_session, reservation_id, wait=False) as slot:
        if not slot.held:
            return {one.id for one in owed}
        async with open_reader(reader) as ctx:
            await _drive(owed, reservation_id, get_db_session, ctx)
    return set()


async def outcomes_of(
    owed: list[OwedDefine], busy: set[uuid.UUID], get_db_session
) -> list[tuple[str, OwedDefine]]:
    """What became of each of `owed`, in the words of a retried row: the VLAN is on the switch
    (`reconnected`), the allocation or its scope has let go of it (`released`), another pass has it
    (`in_progress`), or it is still owed (`still_failed`)."""
    if not owed:
        return []
    async with get_db_session() as db:
        ids = {one.row.id for one in owed}
        found = await db.scalars(select(VlanAssignment).where(VlanAssignment.id.in_(ids)))
        now = {row.id: row for row in found}
    outcomes = []
    for one in owed:
        row = now.get(one.row.id, one.row)
        after = OwedDefine(row, one.switch_id, DefineRecord.of(row, one.switch_id))
        if one.switch_id in map(str, row.defined_switch_ids or []):
            outcome = "reconnected"
        elif row.status != "ACTIVE" or one.switch_id not in owed_switches(row):
            outcome = "released"
        elif one.id in busy or claim_is_live(after.record.claimed_until):
            outcome = "in_progress"
        else:
            outcome = "still_failed"
        outcomes.append((outcome, after))
    return outcomes


def _by_reservation(owed: list[OwedDefine]) -> list[list[OwedDefine]]:
    def _reservation(one: OwedDefine) -> uuid.UUID:
        return one.row.reservation_id

    return [list(own) for _, own in groupby(sorted(owed, key=_reservation), key=_reservation)]


async def due_defines(get_db_session) -> list[OwedDefine]:
    """What one tick tries: at most `WIRING_RETRY_BATCH_SIZE` owed creates that are due. Read
    before the tick drives anything, so a create that a retried join makes or fails meanwhile is
    not asked a second time in the tick (`DefineClaim.read`). A read that fails is logged by class
    name and keeps no row from its turn."""
    try:
        async with get_db_session() as db:
            owed = await owed_defines(db)
    except Exception as exc:
        _log_failed("could not read which VLANs are still to be created", None, exc)
        return []
    due = [one for one in owed if one.is_due(settings.wiring_retry_max_attempts)]
    return due[: max(1, settings.wiring_retry_batch_size)]


async def retry_due_defines(
    due: list[OwedDefine], get_db_session, reader: UpstreamReader | None
) -> dict[str, int]:
    """The tick's turn of owed creates: each reservation's alone, so what one raises keeps no
    other from its turn. A failed upstream read counts no attempt (WIRE-RETRY-13)."""
    busy: set[uuid.UUID] = set()
    made = 0
    try:
        for own in _by_reservation(due):
            try:
                busy |= await drive_owed_defines(own, get_db_session, reader)
            except Exception as exc:
                _log_failed("could not create its VLANs", own[0].row.reservation_id, exc)
        outcomes = await outcomes_of(due, busy, get_db_session)
        made = sum(outcome == "reconnected" for outcome, _ in outcomes)
    except Exception as exc:
        _log_failed("could not read what became of its VLANs", None, exc)
    return {"defines_due": len(due), "defines_made": made}


def _log_failed(what: str, reservation_id: uuid.UUID | None, exc: Exception) -> None:
    """One line, by class name only."""
    reservation = str(reservation_id) if reservation_id else None
    logger.warning(
        "wiring retry tick: %s (reservation %s, %s)",
        what,
        reservation,
        type(exc).__name__,
        extra={
            "action": "wiring_retry_define_failed",
            "reservation_id": reservation,
            "error_class": type(exc).__name__,
        },
    )


async def retry_owed_defines_of(
    owed: list[OwedDefine], get_db_session, reader: UpstreamReader | None
) -> list[dict]:
    """The manual retry's turn of one reservation's owed creates, whatever their attempts; one
    outcome for each. What the apply raises propagates, as from a row's (WIRE-RETRY-12)."""
    told = []
    drivable = []
    for one in owed:
        if claim_is_live(one.record.claimed_until):
            told.append(("in_progress", one))
        elif not one.retryable:
            told.append(("not_retryable", one))
        else:
            drivable.append(one)
    busy: set[uuid.UUID] = set()
    if drivable:
        async with _ONE_MANUAL_TURN:
            busy = await drive_owed_defines(drivable, get_db_session, reader)
    told += await outcomes_of(drivable, busy, get_db_session)
    statuses = {"reconnected": "ACTIVE", "released": "RELEASED"}
    return [
        {
            "id": str(one.id),
            "switch_device_id": one.switch_id,
            "port": None,
            "vlan_assignment_id": str(one.row.id),
            "outcome": outcome,
            "status": statuses.get(outcome, "FAILED"),
            "attempts": one.record.attempts,
            "last_error": one.record.last_error,
            "layer": "l2",
            "vlan": one.row.vlan_id,
        }
        for outcome, one in told
    ]
