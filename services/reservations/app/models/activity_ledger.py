"""The activity ledger: which booked devices were acted on through HERD, by UTC hour
(issue #1944, RES-ACTIVITY-5).

`DeviceActivityHour` holds one row per (reservation, device, UTC hour) in which at
least one counted `device.activity` event was attributed to the reservation, with the
earliest and the latest such event of that hour. There is no counter: a redelivered
event finds its row and leaves it as it was, so a row exists or not, and the number of
rows is the reservation's active device-hours before the read's window and device-set
filters. `reservation_id` is a foreign key to the reservation in this same schema (the
row goes with its reservation); `device_id` is a bare inventory id, as in
`reservation_devices`.

`ActivityLedgerStart` is one row holding the instant the ledger began, which every
activity answer gives as `since`: written by migration 0024 on a migrated database,
and by the `after_create` hook below on a schema `create_all` builds (a fresh install
and the tests), in the statement batch that creates the table.
"""

import uuid
from datetime import datetime

from sqlalchemy import DDL, CheckConstraint, DateTime, ForeignKey, Index, Integer, Uuid, event
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None
_fk_prefix = f"{settings.db_schema}." if settings.db_schema else ""

# The one id the ledger start row has.
LEDGER_START_ID = 1


class DeviceActivityHour(Base):
    __tablename__ = "device_activity_hours"
    # The primary key leads with reservation_id, so one reservation's rows are a range
    # of it; the hour index is for a report over a window of hours (issue #1946).
    __table_args__ = (
        Index("ix_device_activity_hours_hour_start", "hour_start"),
        *([{"schema": _schema}] if _schema else [{}]),
    )

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(f"{_fk_prefix}reservations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    # A UTC hour boundary: the hour the events of this row happened in.
    hour_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ActivityLedgerStart(Base):
    __tablename__ = "activity_ledger_start"
    __table_args__ = (
        CheckConstraint(f"id = {LEDGER_START_ID}", name="ck_activity_ledger_start_one_row"),
        *([{"schema": _schema}] if _schema else [{}]),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


event.listen(
    ActivityLedgerStart.__table__,
    "after_create",
    DDL(f"INSERT INTO %(fullname)s (id, started_at) VALUES ({LEDGER_START_ID}, CURRENT_TIMESTAMP)"),
)
