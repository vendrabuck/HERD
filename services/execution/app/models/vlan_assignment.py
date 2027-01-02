import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

# Partial-unique index: at most one ACTIVE assignment per (fabric, VLAN). The
# predicate is ACTIVE-only so RELEASED rows do not block VLAN reuse. This is the
# DB-level guard that closes the find_or_assign_vlan check-then-act race; the
# service catches the resulting IntegrityError and retries. Declared here (not
# only in the migration) so Base.metadata.create_all builds it for the SQLite
# unit-test DB. SQLite and Postgres both honor partial unique indexes.
_active_vlan_unique = Index(
    "uq_vlan_active_per_fabric",
    "fabric_id",
    "vlan_id",
    unique=True,
    sqlite_where=text("status = 'ACTIVE'"),
    postgresql_where=text("status = 'ACTIVE'"),
)

# Partial index for the retry tick's frozen-wiring warning (issue #1501,
# frozen_wiring.find_frozen_unsettled): the rows that are not RELEASED, keyed by
# reservation. RELEASED rows are the retained audit trail and the bulk of the table, so
# the warning reads only the live and unsettled rows, never the table's history. The
# predicate is the warning's own test, `status <> 'RELEASED'`, so a row in any status but
# RELEASED is in the index. Declared here (not only in migration 0022) so
# Base.metadata.create_all builds it for the SQLite unit-test DB.
_unreleased_vlan_reservation = Index(
    "ix_vlan_assignments_unreleased_reservation",
    "reservation_id",
    sqlite_where=text("status <> 'RELEASED'"),
    postgresql_where=text("status <> 'RELEASED'"),
)


# Partial index for the picker, which reads the ACTIVE rows and the few RELEASED ones whose
# number is still held (WIRE-VLAN-14), never the table's history.
_held_vlan_number = Index(
    "ix_vlan_assignments_number_held",
    "number_held_until",
    sqlite_where=text("number_held_until IS NOT NULL"),
    postgresql_where=text("number_held_until IS NOT NULL"),
)

_indexes = (_active_vlan_unique, _unreleased_vlan_reservation, _held_vlan_number)


class VlanAssignment(Base):
    __tablename__ = "vlan_assignments"
    __table_args__ = (*_indexes, {"schema": _schema}) if _schema else _indexes

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    fabric_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    vlan_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # The allocation's current VLAN-definition scope (issue #442): the transit-inclusive
    # set of L2 switch ids derived from the recorded-hop walk (membership switches PLUS
    # trunk-transit switches). Refreshed on every fork-driven reconcile; the retry-path
    # resolve seeds it with the add switches only, and the next reconcile widens it.
    switch_device_ids: Mapped[dict] = mapped_column(JSON, nullable=False, default=list)
    # The switches on which create_vlan has CONFIRMED success for this allocation
    # (issue #442, define-on-allocation). Grows on a gated create_vlan success, shrinks
    # on a gated delete_vlan success at last-free; the delete pass targets THIS list,
    # never the scope, so a switch that was never defined is never contacted and a
    # pre-#442 allocation (backfilled empty) drives no unprovable deletes.
    defined_switch_ids: Mapped[dict] = mapped_column(JSON, nullable=False, default=list)
    # The switches, a subset of defined_switch_ids, on which create_vlan reported that it
    # created the VLAN (issue #1769): the driver answered `created: true`, so the VLAN was
    # not on the switch before HERD defined it. The release deletes the VLAN only from
    # these switches; a switch where the VLAN was already present, or where the driver
    # could not tell, is left as it is. Written only by record_allocation_defined (which
    # only adds), settle_deletes (which removes what a pass deleted), and the start of a delete
    # (which lists its switch).
    # An allocation made before the column existed has it empty, so its VLAN is never
    # deleted (migration 0024).
    created_switch_ids: Mapped[dict] = mapped_column(JSON, nullable=False, default=list)
    # By switch id, what is known of each create_vlan that is still owed: its attempts, its
    # reason, and the claim of the pass that asks the switch now (vlan_define.DefineRecord,
    # WIRE-VLAN-15). A switch that is owed and not named here was never asked; NULL, on a row from
    # before the column, names none.
    define_records: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    # On a RELEASED row: until when its number still counts as in use, because its VLAN is
    # being deleted from a switch (WIRE-VLAN-14). Set by the release, renewed before each
    # delete, and NULL again once the deletes are settled; a pass that is cut off leaves it to
    # end by itself. NULL on an ACTIVE row.
    number_held_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
