"""The switches an allocation names and its VLAN is not on yet (WIRE-VLAN-15).

The allocation itself says what is owed: `switch_device_ids`, the switches the reservation's
traffic crosses, less `defined_switch_ids`, those where `create_vlan` succeeded (`owed_switches`).
So a create that failed, one whose pass was cut off, and one that was never started are all
owed, whatever else is known of them, until the switch is defined, leaves the scope, or the
allocation is released.

What is known of an owed create is its `DefineRecord`, in the allocation's `define_records` under
the switch's id, in the words of a `FAILED` wiring row: the attempts counted, the last reason, and
the claim of the pass that is asking the switch now. Each write of it is under the allocation's
row lock, beside the lists it is about. `DefineClaim` is one pass's side of one record: every
create_vlan is started on it (`wiring_step.start_vlan_create`), so two passes never ask one switch
for one VLAN at once.

Who tries an owed create again: a save, a retried join of a port on one of the allocation's
switches, and, for what neither comes to, the retry channels (`vlan_define_retry`).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.vlan_assignment import VlanAssignment
from app.services.wiring_claim import claim_budget, claim_is_live, claim_until, same_instant
from app.services.wiring_due import CREATE_STARTED

logger = logging.getLogger(__name__)

# What of a failed driver call may stand in a record: that the login failed, the class of what
# was raised, and the sandbox's own word on a timeout. Nothing else the driver or switch said.
_LOGIN_FAILED = "driver login failed"
_SAFE_DETAIL = re.compile(r"driver raised [A-Za-z_]\w{0,99}|Execution timed out after [\d.]{1,12}s")


@dataclass(frozen=True)
class DefineRecord:
    """What is known of one owed create_vlan; the default is one that was never started."""

    attempts: int = 0
    last_error: str | None = None
    claimed_until: datetime | None = None

    @classmethod
    def of(cls, row: VlanAssignment, switch_id: str) -> DefineRecord:
        stored = (row.define_records or {}).get(switch_id)
        if stored is None:
            return cls()
        until = stored["claimed_until"]
        return cls(
            stored["attempts"],
            stored["last_error"],
            datetime.fromisoformat(until) if until else None,
        )

    def store(self, row: VlanAssignment, switch_id: str) -> None:
        """Write this record on `row`, which the caller read under its lock."""
        until = self.claimed_until.isoformat() if self.claimed_until else None
        stored = {
            "attempts": self.attempts,
            "last_error": self.last_error,
            "claimed_until": until,
        }
        row.define_records = {**(row.define_records or {}), switch_id: stored}


@dataclass
class DefineClaim:
    """One pass's claim on one owed create_vlan, as long as a wiring row's and on the same clock
    (`wiring_claim.claim_budget`).

    `ended_with` and `read` are a retry's: the reservation, for which nothing is started once its
    wiring is frozen, and the record the retry chose the create by. A record written since then is
    another pass's outcome, and the retry leaves it (WIRE-CLAIM-12).
    `until` is the stamp this pass wrote. `refusal` is why its create was not started."""

    ended_with: uuid.UUID | None = None
    read: DefineRecord | None = None
    until: datetime | None = None
    refusal: str | None = None

    def holds(self, record: DefineRecord) -> bool:
        """Whether this pass may write `record`, as read under the lock: it is under this pass's
        claim, or under no live one and as the retry read it."""
        if self.until is not None:
            return same_instant(record.claimed_until, self.until)
        return not claim_is_live(record.claimed_until) and self.read in (None, record)

    def start(self, row: VlanAssignment, switch_id: str) -> None:
        """Claim the create of `row`'s VLAN on the switch. Its attempts are kept."""
        self.until = claim_until(claim_budget())
        known = DefineRecord.of(row, switch_id)
        replace(known, last_error=CREATE_STARTED, claimed_until=self.until).store(row, switch_id)


def owed_switches(row: VlanAssignment) -> list[str]:
    """The switches of the allocation's scope on which its VLAN is not defined, in their order."""
    defined = {str(s) for s in row.defined_switch_ids or []}
    return [str(s) for s in row.switch_device_ids or [] if str(s) not in defined]


def forget_define(row: VlanAssignment, *switch_ids: str) -> None:
    """Drop the records of `switch_ids` from `row`, which the caller read under its lock."""
    if row.define_records and not row.define_records.keys().isdisjoint(switch_ids):
        kept = {s: r for s, r in row.define_records.items() if s not in switch_ids}
        row.define_records = kept


def without_driver_text(error: str) -> str:
    """The error of a create_vlan that was started, without what the driver or switch said: its
    run has that (CFG-EXEC-15)."""
    detail = error.removeprefix(f"{_LOGIN_FAILED}: ")
    said = detail if _SAFE_DETAIL.fullmatch(detail) else None
    if detail != error:
        return f"{_LOGIN_FAILED}: {said}" if said else _LOGIN_FAILED
    return said or "the driver reported a failure"


async def active_for_write(db: AsyncSession, allocation_id: uuid.UUID) -> VlanAssignment | None:
    """The `ACTIVE` allocation as it stands, its row locked to the transaction's end."""
    return await db.scalar(
        select(VlanAssignment)
        .where(VlanAssignment.id == allocation_id, VlanAssignment.status == "ACTIVE")
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def record_define_failed(
    db: AsyncSession,
    allocation_id: uuid.UUID,
    switch_id: str,
    attempts: int,
    reason: str,
    claim: DefineClaim,
) -> None:
    """The end of a create_vlan that did not succeed, or was not started: its attempts are added,
    its reason kept, and the pass's claim ended. Nothing is written when the create is not owed
    any more, or when the record is another pass's (`DefineClaim.holds`). Commits."""
    row = await active_for_write(db, allocation_id)
    if row is not None and switch_id in owed_switches(row):
        known = DefineRecord.of(row, switch_id)
        if claim.holds(known):
            DefineRecord(known.attempts + attempts, reason).store(row, switch_id)
    await db.commit()


@asynccontextmanager
async def claim_ended_if_raised(
    get_db_session, allocation_id: uuid.UUID, switch_id: str, claim: DefineClaim
) -> AsyncIterator[None]:
    """Around one create_vlan and its record: a pass that raises has made its call and has no
    outcome, so its claim ends and another pass may ask the switch at once. A cancelled pass
    leaves it, since the call may still be running on its worker thread (WIRE-STEP-1). What ending
    it raises is logged by class name, and the claim then ends with its time."""
    try:
        yield
    except Exception:
        try:
            async with get_db_session() as db:
                row = await active_for_write(db, allocation_id) if claim.until else None
                if row is not None and claim.holds(known := DefineRecord.of(row, switch_id)):
                    replace(known, claimed_until=None).store(row, switch_id)
                await db.commit()
        except Exception as exc:
            logger.error(
                "could not end the claim on a create_vlan (%s); it ends by time",
                type(exc).__name__,
                extra={"action": "vlan_define_claim_not_ended", "error_class": type(exc).__name__},
            )
        raise


async def forget_left_defines(db: AsyncSession, allocation_id: uuid.UUID) -> None:
    """Drop what is known of creates on switches the allocation names no more, so that a switch
    that comes back starts with no attempts. One under a live claim stays. Commits."""
    row = await active_for_write(db, allocation_id)
    if row is not None:
        owed = owed_switches(row)
        left = [s for s in row.define_records or {} if s not in owed]
        over = [s for s in left if not claim_is_live(DefineRecord.of(row, s).claimed_until)]
        forget_define(row, *over)
    await db.commit()
