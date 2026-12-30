import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base
from app.models.row_revision import RowRevision

_schema = settings.db_schema or None

# Partial-unique index (issue #2007, WIRE-LEDGER-3): at most one live route pin, one
# row that is not RELEASED, per (reservation, L3 switch). RELEASED rows are the audit
# trail and never block a new pin. This is the database's guard of the invariant every
# writer keeps (a FAILED pin is flipped or written in place, a new row is inserted only
# when the key holds no live pin): an insert that loses a race to another writer's
# insert of the key, whatever the status of either, is refused (SQLSTATE 23505), and
# each insert branch in route_service rolls back and goes through its update branch
# against the winner. It replaced `uq_route_active_per_res_device`, which covered
# ACTIVE rows only and so let a key hold an ACTIVE and a FAILED pin, or two FAILED
# pins (migration 0029 settles such keys before it builds this index). Declared here
# (not only in the migration) so Base.metadata.create_all builds it for a fresh
# install and for the SQLite unit-test DB; SQLite and Postgres both enforce partial
# unique indexes.
_live_route_unique = Index(
    "uq_route_live_per_res_device",
    "reservation_id",
    "device_id",
    unique=True,
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)

# Partial index for the retry tick's frozen-wiring warning (issue #1501,
# frozen_wiring.find_frozen_unsettled): the rows that are not RELEASED, keyed by
# reservation. RELEASED rows are the retained audit trail and the bulk of the table, so
# the warning reads only the live and unsettled rows, never the table's history. The
# predicate is the warning's own test, `status <> 'RELEASED'`, so a row in any status but
# RELEASED is in the index. Declared here (not only in migration 0022) so
# Base.metadata.create_all builds it for the SQLite unit-test DB.
_unreleased_route_reservation = Index(
    "ix_route_assignments_unreleased_reservation",
    "reservation_id",
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)


class RouteAssignment(RowRevision, Base):
    """The provisioned route set for one L3 switch in one reservation.

    `routes` stores the exact list of {destination, next_hop, interface} dicts
    passed to configure_route at provision time, read from the switch's latest
    inventory config version. Deprovision reads this row back and never
    re-derives from the (possibly edited) config, so remove_route always
    targets exactly what configure_route applied.

    `status` gains "FAILED" as a legal value in ADR 0009 (issue #369/#416): the
    L3 layered reconcile (phase 5) writes it when a fork-adjacency-driven provision
    or removal fails a driver call. `attempts`, `last_error`, and `intended`
    (ACTIVE/RELEASED, mirroring l1_connection_assignments.intended) carry the retry
    bookkeeping the two retry channels split on: a FAILED row intended ACTIVE
    re-provisions the PINNED set, one intended RELEASED re-removes it, always
    verbatim, never re-derived from the switch's current config (issue #20). The
    pin CONTENT (`routes`) is captured once at first provision and reused for the
    life of the pin; phase 5 changes only the row's STATUS lifecycle (driver-gated)
    and WHEN a switch is provisioned/deprovisioned (adjacency gained/lost).

    `claimed_until` (issue #817) is the per-row drive claim the two wiring retry
    channels take: a retry stamps it `now + budget` under a compare-and-swap
    immediately before this row's own driver call and every record path clears it,
    so the manual channel and the background tick can never drive the same row at
    once. The terminal teardown's park of a FAILED row, and the wiring_changed
    reconcile's stale park, also stamp it, for the removal that pass then drives with
    no claim (issues #1814, #1823). NULL means
    unclaimed; a stamp in the past is expired and reclaimable, so a process that dies
    mid-drive needs no reaper.
    """

    __tablename__ = "route_assignments"
    __table_args__ = (
        (_live_route_unique, _unreleased_route_reservation, {"schema": _schema})
        if _schema
        else (_live_route_unique, _unreleased_route_reservation)
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    routes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    intended: Mapped[str] = mapped_column(
        String(20), nullable=False, default="ACTIVE", server_default="ACTIVE"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
