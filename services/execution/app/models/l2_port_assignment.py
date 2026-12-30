import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base
from app.models.execution_run import PORT_MAX_LENGTH
from app.models.row_revision import RowRevision

_schema = settings.db_schema or None

# Partial-unique index: at most one ACTIVE membership per (switch, port, VLAN
# allocation). Mirrors uq_l1_active_per_switch_pair and uq_vlan_active_per_fabric:
# RELEASED/FAILED rows are retained and never block a new claim on the same
# (switch, port, vlan_assignment_id).
_active_l2_unique = Index(
    "uq_l2_active_per_switch_port_vlan",
    "switch_device_id",
    "port",
    "vlan_assignment_id",
    unique=True,
    sqlite_where=text("status = 'ACTIVE'"),
    postgresql_where=text("status = 'ACTIVE'"),
)

# Partial-unique index (issue #2029, WIRE-LEDGER-3): at most one live row, one that is
# not RELEASED, per L2 key (reservation, switch, port, VLAN allocation). The allocation
# is part of the key by the owner's decision: a port may hold one live row per
# allocation, and only a second live row on the same allocation is refused. RELEASED
# rows are the audit trail and never block a new row. An insert, or a write that moves
# a row onto an allocation, that loses a race to another writer's live row of the key
# is refused (SQLSTATE 23505), and the writers in l2_membership_service roll back and
# write on the winner instead. It sits beside `uq_l2_active_per_switch_port_vlan`,
# which spans reservations and which it does not imply. Migration 0030 settles keys
# that held more than one live row before it builds this index. Declared here (not
# only in the migration) so Base.metadata.create_all builds it for a fresh install and
# for the SQLite unit-test DB.
_live_l2_unique = Index(
    "uq_l2_live_per_res_switch_port_vlan",
    "reservation_id",
    "switch_device_id",
    "port",
    "vlan_assignment_id",
    unique=True,
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)

# Partial index for the future retry sweep's per-tick candidate query, mirroring
# ix_l1_connection_assignments_failed_created_at (issue #390 pattern): FAILED-only,
# ordered by created_at, so the sweep is an index scan rather than a sequential scan
# plus sort on an append-heavy table.
_failed_l2_created_at = Index(
    "ix_l2_port_assignments_failed_created_at",
    "created_at",
    sqlite_where=text("status = 'FAILED'"),
    postgresql_where=text("status = 'FAILED'"),
)

# Partial index for the retry tick's frozen-wiring warning (issue #1501,
# frozen_wiring.find_frozen_unsettled): the rows that are not RELEASED, keyed by
# reservation. RELEASED rows are the retained audit trail and the bulk of the table, so
# the warning reads only the live and unsettled rows, never the table's history. The
# predicate is the warning's own test, `status <> 'RELEASED'`, so a row in any status but
# RELEASED is in the index. Declared here (not only in migration 0022) so
# Base.metadata.create_all builds it for the SQLite unit-test DB.
_unreleased_l2_reservation = Index(
    "ix_l2_port_assignments_unreleased_reservation",
    "reservation_id",
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)


class L2PortAssignment(RowRevision, Base):
    """Per-port L2 VLAN membership ledger (ADR 0009 Decision 2, issues #369/#416).

    Schema only in this phase: nothing in the service reads or writes this table
    yet. It is introduced now so the layered L2 reconcile (ADR 0009 phase 4,
    docs/design/0009-l2-l3-connection-driven-reconcile.md) has its ledger ready
    when that phase lands.

    Splits allocation from membership. `vlan_assignments` stays the per-fabric
    VLAN-number allocation (find-or-assign, written before any driver call since
    allocation is a database decision, not a hardware outcome). This table
    records the DRIVER-CONFIRMED per-port membership in that allocation: one row
    per (switch, port) the reconcile put into or took out of the fabric.
    `status` reflects the driver outcome only and is never written ACTIVE before
    hardware confirms, closing the gap where `vlan_assignments` alone cannot
    distinguish "the VLAN number is allocated" from "this specific port is a
    member of it".

    `intended` mirrors `l1_connection_assignments.intended`: the direction
    (ACTIVE for join, RELEASED for leave) the row's last write was attempting,
    so the phase 4/5 retry channels can honor it exactly as the L1 retry channel
    does for cross-connects (issue #369).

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

    __tablename__ = "l2_port_assignments"
    __table_args__ = (
        (
            _active_l2_unique,
            _live_l2_unique,
            _failed_l2_created_at,
            _unreleased_l2_reservation,
            {"schema": _schema},
        )
        if _schema
        else (_active_l2_unique, _live_l2_unique, _failed_l2_created_at, _unreleased_l2_reservation)
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    vlan_assignment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    switch_device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    port: Mapped[str] = mapped_column(String(PORT_MAX_LENGTH), nullable=False)
    intended: Mapped[str] = mapped_column(
        String(20), nullable=False, default="ACTIVE", server_default="ACTIVE"
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
