"""Model package: import every model so Base.metadata sees all tables.

Importing any submodule (or the package) registers both the reservation models
and the outbox table on Base.metadata, so create_all in tests and the lifespan,
plus Alembic autogenerate, pick them up.
"""

from app.models.activity_ledger import ActivityLedgerStart, DeviceActivityHour
from app.models.fork_wiring_ledger import ForkWiringLedger
from app.models.outbox import OutboxEvent
from app.models.owed_release import OwedRelease
from app.models.reservation import (
    Reservation,
    ReservationDevice,
    ReservationStatus,
)
from app.models.status_write_counter import StatusWriteCounter

__all__ = [
    "ActivityLedgerStart",
    "DeviceActivityHour",
    "ForkWiringLedger",
    "OutboxEvent",
    "OwedRelease",
    "Reservation",
    "ReservationDevice",
    "ReservationStatus",
    "StatusWriteCounter",
]
