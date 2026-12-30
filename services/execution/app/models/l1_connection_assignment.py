import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base
from app.models.execution_run import PORT_MAX_LENGTH
from app.models.row_revision import RowRevision

_schema = settings.db_schema or None

# Partial-unique index: at most one ACTIVE cross-connect per switch port pair.
# The predicate is ACTIVE-only so RELEASED/FAILED rows never block a new claim
# on the same pair, exactly as uq_vlan_active_per_fabric enforces one VLAN per
# fabric. This is the DB-level guard for the release-before-build reconcile
# (ADR 0007 Decision 4): a moved cable frees its old pair before the new claim,
# and a concurrent connect racing the same pair trips IntegrityError so the
# service retries. Declared here (not only in the migration) so
# Base.metadata.create_all builds it for the SQLite unit-test DB. SQLite and
# Postgres both honor partial unique indexes.
_active_l1_unique = Index(
    "uq_l1_active_per_switch_pair",
    "switch_device_id",
    "port_a",
    "port_b",
    unique=True,
    sqlite_where=text("status = 'ACTIVE'"),
    postgresql_where=text("status = 'ACTIVE'"),
)

# Partial-unique index (issue #2029, WIRE-LEDGER-3): at most one live row, one that is
# not RELEASED, per L1 key (reservation, switch, canonical port pair). RELEASED rows are
# the audit trail and never block a new row. This is the database's guard of the
# invariant every writer keeps (a FAILED row is flipped or written in place, a new row
# is inserted only when the key holds no live row): an insert that loses a race to
# another writer's insert of the key, whatever the status of either, is refused
# (SQLSTATE 23505), and each insert branch in l1_assignment_service rolls back and
# writes on the winner instead. It sits beside `uq_l1_active_per_switch_pair`, which
# it does not imply: that index spans reservations (one ACTIVE cross-connect per pair
# on a switch), this one holds one reservation's key to one live row. Migration 0030
# settles keys that held more than one live row before it builds this index. Declared
# here (not only in the migration) so Base.metadata.create_all builds it for a fresh
# install and for the SQLite unit-test DB; SQLite and Postgres both enforce partial
# unique indexes.
_live_l1_unique = Index(
    "uq_l1_live_per_res_switch_pair",
    "reservation_id",
    "switch_device_id",
    "port_a",
    "port_b",
    unique=True,
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)

# Partial index for the wiring auto-retry sweep's per-tick candidate query
# (due_failed_rows: WHERE status = 'FAILED' AND attempts < max_attempts AND the
# row is unclaimed AND neither skip rule sets it aside, ORDER BY created_at). The table
# is append-only (ADR 0007 Decision 4: RELEASED/FAILED rows are retained as the
# applied-wiring audit trail), so it grows without bound while the sweep runs
# every tick. Partial-on-FAILED keeps the index small and serves the status
# test and the ordering; attempts is left out of the index since it is rarely
# selective enough on its own append-heavy table to be worth the extra column,
# and the FAILED-only predicate already discards the bulk of rows. The claim
# test and the drive rule (wiring_due.tick_would_drive, issue #1190: the reason
# prefixes and the frozen-reservation subquery) are filters applied to the
# FAILED rows the index yields, not index conditions. Declared here (not only
# in the migration) so Base.metadata.create_all builds it for the SQLite
# unit-test DB.
_failed_l1_created_at = Index(
    "ix_l1_connection_assignments_failed_created_at",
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
_unreleased_l1_reservation = Index(
    "ix_l1_connection_assignments_unreleased_reservation",
    "reservation_id",
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)


class L1ConnectionAssignment(RowRevision, Base):
    """The applied L1 cross-connect state for one switch port pair.

    This table is the connection-addressable applied state (ADR 0007 Decision 4)
    that replaced the execution_runs inference of the retired
    execution_service.action_succeeded_for_reservation helper (deleted in ADR
    0009 phase 7): "is this pair's cross-connect live" is answered by an ACTIVE
    row here, not by scanning execution_runs (which remains the per-action audit
    log). `port_a`/`port_b`
    are the cross-connected switch port pair, canonicalized (sorted) before
    insert so (a, b) and (b, a) collide on the active-unique index.
    `physical_connection_id` is the inventory connection backing the hop; it is
    nullable because phase 1 write sites (and the migration backfill) do not
    carry it, and phase 3's event delta supplies it.

    `intended` (ADR 0009 Decision 2, issue #369) is the direction the row's last
    write was attempting: ACTIVE for a connect/build, RELEASED for a
    disconnect/release. It is tracked separately from `status` so a FAILED row
    records not just "this failed" but "which way it failed", letting the retry
    channels reattempt a failed disconnect as a disconnect rather than defaulting
    every FAILED row to a reconnect. Migration 0016 backfills it for rows that
    predate the column.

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

    __tablename__ = "l1_connection_assignments"
    __table_args__ = (
        (
            _active_l1_unique,
            _live_l1_unique,
            _failed_l1_created_at,
            _unreleased_l1_reservation,
            {"schema": _schema},
        )
        if _schema
        else (_active_l1_unique, _live_l1_unique, _failed_l1_created_at, _unreleased_l1_reservation)
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    switch_device_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    port_a: Mapped[str] = mapped_column(String(PORT_MAX_LENGTH), nullable=False)
    port_b: Mapped[str] = mapped_column(String(PORT_MAX_LENGTH), nullable=False)
    physical_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    intended: Mapped[str] = mapped_column(
        String(20), nullable=False, default="ACTIVE", server_default="ACTIVE"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
