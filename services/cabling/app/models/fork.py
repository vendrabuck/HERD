"""Per-reservation editable topology fork (issue #25, fork-on-reserve).

These three tables hold the editable child fork of an immutable parent topology:

- ``reservation_fork`` is the fork's identity and lifecycle, keyed by a bare
  ``reservation_id`` UUID (no cross-schema FK, exactly like
  ``reservation_devices.device_id`` in the reservations service). It holds the
  editable canvas plus a pin to the parent ``TopologyVersion`` it forked from.
- ``fork_connections`` is the lease's real wiring, the unit of the save-time set
  arithmetic. It is a second connection-shaped table so the physical
  ``connections`` graph stays byte-for-byte unchanged.
- ``fork_versions`` mirrors ``TopologyVersion``: an immutable snapshot per save,
  numbered ``max+1`` under a unique constraint.

See docs/design/0001-editable-reservation-topologies.md (Decision 1).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

# The width of `created_by` on a fork's wiring and route rows, which a fork create and
# a fork save write from their request's `created_by`; the request schemas bound the
# field by it (#1803).
CREATED_BY_MAX_LENGTH = 150

ForkStatus_ACTIVE = "ACTIVE"
ForkStatus_ARCHIVED = "ARCHIVED"

# Partial index for GET /internal/forks (routes/forks.py): filters status = 'ACTIVE'
# and orders by created_at, and reservations' expiration sweep drains every page of
# it every tick (issue #710). fork rows are never deleted (an archived fork is the
# as-built record the transit report reads), so the table grows without bound while
# the listing stayed unindexed. `(created_at, id)` rather than created_at alone: id
# is the listing's stable pagination tie-breaker for rows sharing a created_at.
# Declared here (not only in the migration) so Base.metadata.create_all builds it
# for the SQLite unit-test DB; SQLite honors partial indexes too.
_active_fork_created_at = Index(
    "ix_reservation_fork_active_created_at",
    "created_at",
    "id",
    sqlite_where=text("status = 'ACTIVE'"),
    postgresql_where=text("status = 'ACTIVE'"),
)

# Computed ahead of ReservationFork so its draft_restored_from_id FK (added issue
# #622) can reference fork_versions.id even though the ForkVersion class is defined
# later in this module; SQLAlchemy resolves string-based ForeignKey targets against
# Base.metadata lazily, at mapper-configuration time, not at class-definition time,
# so the forward reference is safe.
_fork_version_fk = f"{_schema}.fork_versions.id" if _schema else "fork_versions.id"


class ReservationFork(Base):
    __tablename__ = "reservation_fork"
    __table_args__ = (
        (_active_fork_created_at, {"schema": _schema}) if _schema else (_active_fork_created_at,)
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Bare UUID over the service boundary; no FK into the reservations schema.
    # Indexed and unique so re-POSTing an activation is idempotent on the
    # reservation it belongs to.
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True, unique=True
    )
    # Nullable: a reservation may forge wiring with no parent topology
    # (Decision 3 Case A, lazy-create, a later PR).
    parent_topology_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # The parent TopologyVersion this fork was pinned to at activation
    # (Decision 3 Case B). Bare UUID; the parent lives in this same schema but the
    # pin is a snapshot handle, not an enforced FK, so an archived fork survives a
    # parent version delete.
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    canvas_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ForkStatus_ACTIVE, server_default=ForkStatus_ACTIVE
    )
    # The fork_versions row the draft was last restored from (issue #622,
    # restore-to-draft). Restore never appends a fork_versions row of its own (a
    # version means something was reconciled, per the canvas PUT below); instead it
    # sets this marker so the NEXT save can carry it onto the ForkVersion it
    # appends as that version's own restored_from_id, then clear this field in the
    # same transaction. A loose canvas PUT between a restore and a save leaves the
    # marker in place: the user is still editing the restored draft. ON DELETE SET
    # NULL so pruning old versions never blocks on this back-reference. use_alter=True
    # because this FK, together with fork_versions.fork_id -> reservation_fork.id,
    # forms a genuine table-level cycle (reservation_fork references fork_versions,
    # fork_versions references reservation_fork); without it, DDL table sorting
    # (create_all/drop_all, used by every SQLite unit test) raises SAWarning, which
    # this repo's filterwarnings=["error"] turns into a hard test failure.
    draft_restored_from_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            _fork_version_fk,
            ondelete="SET NULL",
            use_alter=True,
            name="fk_reservation_fork_draft_restored_from_id",
        ),
        nullable=True,
    )
    # The newest version whose wiring the person who drew the draft had seen (TOPO-ORDER-4,
    # issue #2387). 1 when that is not known: no canvas of a fork is older than its first.
    draft_from_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


_fork_fk = f"{_schema}.reservation_fork.id" if _schema else "reservation_fork.id"


class ForkConnection(Base):
    __tablename__ = "fork_connections"
    # The unique constraint makes the save-time reconcile a clean set operation and
    # gives the same IntegrityError-on-collision arbiter the VLAN and version code
    # already lean on. Mirrors the physical connections table's per-device indexing.
    __table_args__ = (
        UniqueConstraint(
            "fork_id",
            "device_a_id",
            "port_a",
            "device_b_id",
            "port_b",
            "layer",
            name="uq_fork_connections_endpoints",
        ),
        *(({"schema": _schema},) if _schema else ()),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fork_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_fork_fk, ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    device_a_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    port_a: Mapped[str] = mapped_column(String(255), nullable=False)
    device_b_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    port_b: Mapped[str] = mapped_column(String(255), nullable=False)
    # The "how" the global Connection lacks: L1 (physical) or L2 (VLAN).
    layer: Mapped[str] = mapped_column(String(10), nullable=False)
    # Back-reference to the global connections row a lease wire is realized over
    # for L1; null for pure-L2 intent (open risk #3). Bare UUID, no FK.
    physical_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    # The React Flow canvas edge id this hop was resolved from (issue #345 P3b).
    # A single canvas edge can resolve to several switch-touching hops; the execution
    # consumer needs the originating edge to group hops per edge when deriving L1
    # cross-connects, since two edges through the same switch flatten to hops whose
    # correct pairing is otherwise unrecoverable. Deliberately NOT part of the
    # connection identity (ADR 0006 Decision 3). Nullable: rows predating this column,
    # and any hop resolved without a known edge id, carry NULL and consumers must treat
    # NULL as ungrouped.
    edge_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[str] = mapped_column(String(CREATED_BY_MAX_LENGTH), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ForkVersion(Base):
    __tablename__ = "fork_versions"
    # Modeled exactly on TopologyVersion's uq_topology_versions_topology_version:
    # each save appends one immutable snapshot numbered max+1 under this constraint.
    __table_args__ = (
        UniqueConstraint("fork_id", "version_number", name="uq_fork_versions_fork_version"),
        *(({"schema": _schema},) if _schema else ()),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fork_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_fork_fk, ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    canvas_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # BB-PATH-2 (ADR 0019 phase 1, migration 0017): the path each link of this
    # version's canvas was wired on, as ``fork_save_service.link_paths_to_json``
    # writes it. NULL on a version written before 0017; never in an API answer.
    link_paths: Mapped[list | None] = mapped_column(JSON, nullable=True)
    restored_from_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_fork_version_fk, ondelete="SET NULL"),
        nullable=True,
    )
    # Which canvas of which page it was saved from (`CanvasOrigin.canvas_id`, TOPO-ORDER-4).
    # NULL for a version no page saved.
    canvas_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ForkCanvasMark(Base):
    """The newest canvas a fork has stored from one page session (TOPO-ORDER-1).

    Written only by ``app/services/fork_write_order.py``, under the fork's row lock and
    in the transaction of the write it belongs to. A fork keeps a bounded number of them,
    and none once it is archived.
    """

    __tablename__ = "fork_canvas_marks"
    __table_args__ = ({"schema": _schema},) if _schema else ()

    fork_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey(_fork_fk, ondelete="CASCADE"), primary_key=True
    )
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ForkDeviceSet(Base):
    """The highest number of its reservation's device set that cabling was told
    (TOPO-ORDER-3). Keyed by the reservation and not the fork: an edit tells it before there
    is a fork, and the fork's create is judged by it. Never deleted, like the fork. Written
    only by ``app/services/fork_device_set.py``."""

    __tablename__ = "fork_device_sets"
    __table_args__ = ({"schema": _schema},) if _schema else ()

    reservation_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, nullable=False)


class ForkInstance(Base):
    """A device one of the reservation's dynamic requests made, as its fork draws it
    (TOPO-INST-1). ``device`` is what a node made for it stores. ``held`` is false once the
    reservation gave it up: the row stays, so that an older canvas cannot bring it back.
    Written only by ``app/services/fork_instances.py``, under the fork's row lock or in the
    transaction that makes the fork."""

    __tablename__ = "fork_instances"
    __table_args__ = ({"schema": _schema},) if _schema else ()

    fork_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey(_fork_fk, ondelete="CASCADE"), primary_key=True
    )
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    device: Mapped[dict] = mapped_column(JSON, nullable=False)
    held: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ForkL3Route(Base):
    """Resolved Layer 3 routing intent for one fork (ADR 0014 phase 1, issue #34).

    The L3 analogue of ``fork_connections``: ``data.l3`` on a device node in the
    fork's canvas (see ``app/services/l3_intent.py``) is the user-editable intent,
    this table is what execution reads (a later phase), and both the save-reconcile
    (``fork_save_service.save_fork``) and fork-on-activation
    (``fork_service.create_fork``) write it under the same fork row lock that
    guards ``fork_connections``. A save is a set reconcile keyed on
    ``(device_id, route_key)``, exactly like the connection identity reconcile:
    released rows are deleted, built rows inserted, unchanged rows untouched.

    Archive leaves rows in place (the as-built record, like ``fork_connections``);
    device-removal pruning (``prune_canvas_for_devices``) deletes a removed
    device's rows in the same transaction as its ``fork_connections`` release;
    fork restore is canvas-only and never touches this table (the next save
    reconciles it, same as wiring).
    """

    __tablename__ = "fork_l3_routes"
    __table_args__ = (
        UniqueConstraint(
            "fork_id",
            "device_id",
            "route_key",
            name="uq_fork_l3_routes_device_route",
        ),
        *(({"schema": _schema},) if _schema else ()),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    fork_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_fork_fk, ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    destination: Mapped[str] = mapped_column(String(64), nullable=False)
    next_hop: Mapped[str | None] = mapped_column(String(64), nullable=True)
    interface: Mapped[str] = mapped_column(String(64), nullable=False)
    virtual_router: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The reconcile identity (``RouteSpec.route_key``): all four fields, JSON
    # -packed (S4 review fix, round 2: virtual_router is part of the identity now,
    # since two routes differing only by it must not collide). ``Text`` (#758 fix):
    # a fixed-width column overflowed for legal input (non-ASCII/quote/backslash
    # fields up to the 64-char per-field cap); Postgres btree caps an index key
    # near 2700 bytes, and the worst case here, four 64-char fields JSON-packed
    # with ``ensure_ascii=False``, stays well under that, so the unique
    # constraint on this column is still safe. Stored rather than recomputed so
    # the unique constraint and the reconcile's set arithmetic both key off one
    # column.
    route_key: Mapped[str] = mapped_column(Text, nullable=False)
    # The inventory config version the save-time L3 validation pass actually
    # judged this route against (S6 review fix, round 2), bare UUID with no FK
    # (inventory owns that table; this repo never uses cross-schema FKs). NULL
    # when the row was written by the tolerant activation path
    # (fork_service.create_fork), which never validates. Phase 3 compares this
    # to the switch's current config version and re-runs the per-route checks
    # before driving when they differ.
    validated_config_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    created_by: Mapped[str] = mapped_column(String(CREATED_BY_MAX_LENGTH), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
