"""Rows that wait for their instances, and signs of work, for the provision timeout's
suites (issue #2584): on SQLite in test_provision_progress.py, on PostgreSQL in
test_provision_progress_live_pg.py."""

import uuid
from datetime import datetime, timedelta, timezone

from app.models.reservation import Reservation, ReservationDynamicRequest, ReservationStatus
from herd_common.provision_progress import ProvisionProgress, ProvisionStage
from sqlalchemy import select


def waiting_row(now: datetime, *, waited: float, wanted: int = 1, **columns) -> Reservation:
    """A PENDING_PROVISION row with `wanted` dynamic requests that began to wait `waited`
    seconds before `now`."""
    began = now - timedelta(seconds=waited)
    row = Reservation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        device_ids=[],
        topology_type="CLOUD",
        purpose="t",
        start_time=began,
        end_time=columns.pop("end_time", now + timedelta(days=20)),
        status=columns.pop("status", ReservationStatus.PENDING_PROVISION),
        provision_started_at=columns.pop("provision_started_at", began),
        **columns,
    )
    row.updated_at = began
    row.dynamic_requests = [
        ReservationDynamicRequest(template_id=uuid.uuid4()) for _ in range(wanted)
    ]
    return row


def sign(at: datetime, rid=None, stage: ProvisionStage = ProvisionStage.MAKING, made: int = 0):
    """A sign for `rid`, or one that names no reservation, given at `at`."""
    return ProvisionProgress(
        reservation_id=rid,
        stage=None if rid is None else stage,
        made=None if rid is None else made,
        occurred_at=at,
    )


async def read(sessions, rid) -> Reservation:
    async with sessions() as db:
        return (await db.execute(select(Reservation).where(Reservation.id == rid))).scalar_one()


def utc(value: datetime | None) -> datetime | None:
    """A stored time as an aware one (SQLite keeps no offset)."""
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value
