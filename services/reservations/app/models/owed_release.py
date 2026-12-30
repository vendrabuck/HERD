"""The releases reservations owes inventory: one row per reservation and device whose
status is still to be put right, mostly set back to AVAILABLE (issue #2384, RES-HOLD-12).

A row is written in the transaction that ends the hold, and by the sweep for a held device
it found AVAILABLE (RES-HOLD-15). It is deleted once inventory has confirmed the device's
status, so it exists exactly while that is owed. A table and not
a marker on the reservation: each device is tried, counted, and settled by itself, and
the sweep reads the few rows that are owed instead of every reservation there is.

`reservation_id` is no foreign key, as in `fork_wiring_ledger`: what is owed is about the
device, and stays owed whatever becomes of the reservation's row. `device_id` is a bare
inventory id, as in `reservation_devices`.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class OwedRelease(Base):
    __tablename__ = "owed_releases"
    __table_args__ = {"schema": _schema} if _schema else {}

    reservation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    # When the hold ended, or the sweep found the device. It also tells this debt from a
    # later one of the same pair, so that a try settles only the debt it read.
    owed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # When the sweep last took the row, written before it tries; NULL until it has. The
    # sweep's order. A later debt of the same pair keeps it.
    tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How many of the sweep's tries inventory has answered with an error.
    refusals: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
