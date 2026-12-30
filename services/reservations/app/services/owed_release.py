"""What is owed: the devices whose status in inventory is still to be put right
(issue #2384, RES-HOLD-12). Mostly a release, set AVAILABLE once its hold has ended; and a
device a reservation has that the sweep found AVAILABLE (issue #2532, RES-HOLD-15).

This module owns the rows of `owed_releases` and nothing else does: `owe` writes them in
the transaction that ends a hold, `owe_unless_owed` those the sweep found, `read` and
`confirm` find them, `settle` deletes them, and `take_next` and `count_refusal` are the
sweep's. A row does not say which status is owed: `release_owed_devices` in
`reservation_service.py` writes the one that is true when it tries.
"""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.owed_release import OwedRelease
from app.models.reservation import ReservationDevice

# A debt ends after this many tries that inventory answered with an error, a 5xx included:
# a day of them at the sweep's default interval, one try a tick in each reservations
# process. A try inventory did not answer counts nothing, however long it is away.
MAX_REFUSALS = 1440


@dataclass(frozen=True)
class Debt:
    """One device a reservation owes the release of, as one read found it."""

    reservation_id: uuid.UUID
    device_id: uuid.UUID
    owed_at: datetime


@dataclass(frozen=True)
class GivenUp:
    """A debt that ended unsettled. `device_name` is the newest name any reservation has
    stored for the device (RES-CREATE-24), None when none has one."""

    device_name: str | None


async def owe(
    db: AsyncSession, reservation_id: uuid.UUID, device_ids: Iterable[uuid.UUID] | None = None
) -> None:
    """Write that `reservation_id` owes the release of `device_ids`, by default of every
    device it has. The caller commits it with the change that ends the hold.

    Which of them are exclusive is not asked here, since inventory may be the one that is
    away: the release reads it. A device owed already starts again as a new debt and keeps
    its place in the sweep's order, so one that is owed again and again passes no other.

    The rows are written in the order `confirm` locks them, so a reservation that comes to
    owe its devices anew waits for a release of them under way, and neither deadlocks.
    """
    if device_ids is None:
        members = select(ReservationDevice.device_id).where(
            ReservationDevice.reservation_id == reservation_id
        )
        device_ids = (await db.execute(members)).scalars().all()
    owed_at = datetime.now(timezone.utc)
    rows = [
        {
            "reservation_id": reservation_id,
            "device_id": device_id,
            "owed_at": owed_at,
            "refusals": 0,
        }
        for device_id in sorted(set(device_ids))
    ]
    if not rows:
        return
    dialect = postgresql if db.bind.dialect.name == "postgresql" else sqlite
    stmt = dialect.insert(OwedRelease).values(rows)
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[OwedRelease.reservation_id, OwedRelease.device_id],
            set_={"owed_at": stmt.excluded.owed_at, "refusals": stmt.excluded.refusals},
        )
    )


async def owe_unless_owed(db: AsyncSession, owed: list[tuple[uuid.UUID, uuid.UUID]]) -> None:
    """Write each (reservation, device) of `owed` that has no row yet. One that has keeps its
    count and its place. The caller commits."""
    if not owed:
        return
    owed_at = datetime.now(timezone.utc)
    rows = [
        {"reservation_id": r, "device_id": d, "owed_at": owed_at, "refusals": 0}
        for r, d in sorted(owed)
    ]
    dialect = postgresql if db.bind.dialect.name == "postgresql" else sqlite
    await db.execute(dialect.insert(OwedRelease).values(rows).on_conflict_do_nothing())


async def read(
    db: AsyncSession, reservation_id: uuid.UUID, device_ids: Iterable[uuid.UUID]
) -> list[Debt]:
    """The debts of `reservation_id` among `device_ids`, in the order given."""
    asked = list(dict.fromkeys(device_ids))
    rows = await db.execute(
        select(OwedRelease.device_id, OwedRelease.owed_at).where(
            OwedRelease.reservation_id == reservation_id, OwedRelease.device_id.in_(asked)
        )
    )
    owed_at: Mapping[uuid.UUID, datetime] = {row.device_id: row.owed_at for row in rows}
    return [Debt(reservation_id, d, owed_at[d]) for d in asked if d in owed_at]


def _is_one_of(debts: Iterable[Debt]):
    """The rows of `debts`, each only while it is still the debt that was read."""
    return tuple_(OwedRelease.reservation_id, OwedRelease.device_id, OwedRelease.owed_at).in_(
        [(d.reservation_id, d.device_id, d.owed_at) for d in debts]
    )


async def confirm(db: AsyncSession, debts: list[Debt]) -> list[Debt]:
    """Those of `debts` that are still owed, their rows locked until the caller's
    transaction ends."""
    if not debts:
        return []
    rows = await db.execute(
        select(OwedRelease.device_id)
        .where(_is_one_of(debts))
        .order_by(OwedRelease.reservation_id, OwedRelease.device_id)
        .with_for_update()
    )
    owed = set(rows.scalars())
    return [d for d in debts if d.device_id in owed]


async def settle(db: AsyncSession, debts: list[Debt]) -> None:
    """Delete `debts`. One the reservation has come to owe anew since it was read stays.
    Their rows are locked first, in the order `owe` writes them."""
    still_owed = await confirm(db, debts)
    if still_owed:
        await db.execute(delete(OwedRelease).where(_is_one_of(still_owed)))


async def take_next(db: AsyncSession, tick: datetime) -> Debt | None:
    """The debt to try next in the sweep's tick that began at `tick`: the one tried
    longest ago, never-tried ones first, or None when this tick has had every one.

    It is stamped and committed before it is tried, so a try that raises has still sent it
    to the back. A row another transaction holds is being taken or settled there and is
    passed by, so two sweeps that began together never take one debt.
    """
    row = (
        await db.execute(
            select(OwedRelease)
            .where(or_(OwedRelease.tried_at.is_(None), OwedRelease.tried_at < tick))
            .order_by(
                OwedRelease.tried_at.asc().nulls_first(),
                OwedRelease.owed_at,
                OwedRelease.reservation_id,
                OwedRelease.device_id,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()
    if row is not None:
        row.tried_at = datetime.now(timezone.utc)
    await db.commit()
    return None if row is None else Debt(row.reservation_id, row.device_id, row.owed_at)


async def count_refusal(db: AsyncSession, debt: Debt) -> GivenUp | None:
    """Count one try of `debt` that inventory answered with an error, and commit. When that
    was the last one (`MAX_REFUSALS`) the debt is deleted and the answer says so; None while
    it stays, or when it is no longer owed.

    The name comes with the count, in one statement: a call of its own could fail after the
    debt is gone, and the line about it would be lost.
    """
    newest_name = (
        select(ReservationDevice.device_name)
        .where(
            ReservationDevice.device_id == debt.device_id,
            ReservationDevice.device_name.is_not(None),
        )
        .order_by(ReservationDevice.added_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    row = (
        await db.execute(
            update(OwedRelease)
            .where(_is_one_of([debt]))
            .values(refusals=OwedRelease.refusals + 1)
            .returning(OwedRelease.refusals, newest_name)
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    given_up = None if row is None or row[0] < MAX_REFUSALS else GivenUp(device_name=row[1])
    if given_up is not None:
        await settle(db, [debt])
    await db.commit()
    return given_up
