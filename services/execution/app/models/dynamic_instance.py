import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

# The live statuses of the ledger (`dynamic_instance_service.LIVE_STATUSES`) as the
# predicate of the two partial indexes below, written out because an index predicate
# is SQL text. `count_live_rows` filters with this same text, literal values and not
# bound parameters, so the planner can prove the predicate on every plan, a generic
# plan of a prepared statement included.
LIVE_PREDICATE = "status IN ('CREATING', 'ACTIVE')"

# Partial indexes for inventory's question "how many live rows name this template, or
# this hypervisor" (issues #2004, #2005; `count_live_rows`): a template's driver or
# hypervisor change, a template delete, and a hypervisor delete each ask it before they
# commit. DESTROYED rows are the retained history and the bulk of the table, so the
# count reads only live rows. Declared here (not only in migration 0028) so
# Base.metadata.create_all builds them for the SQLite unit-test database.
_live_by_template = Index(
    "ix_dynamic_instances_live_template",
    "template_id",
    sqlite_where=text(LIVE_PREDICATE),
    postgresql_where=text(LIVE_PREDICATE),
)
_live_by_hypervisor = Index(
    "ix_dynamic_instances_live_hypervisor",
    "hypervisor_id",
    sqlite_where=text(LIVE_PREDICATE),
    postgresql_where=text(LIVE_PREDICATE),
)


class DynamicInstance(Base):
    """Applied-state ledger for one dynamically-materialized instance (ADR 0004).

    The direct peer of VlanAssignment and RouteAssignment: the create flow
    inserts a CREATING row keyed by the booking's request_id, flips it to ACTIVE
    once the recipe's create_instance succeeds and the instance is materialized
    as an inventory device, and the teardown flow flips it to DESTROYED after
    destroy_instance plus the device delete. Teardown drives strictly from these
    rows, so an ACTIVE row means "the instance may still exist hypervisor-side".

    request_id is unique so a NATS redelivery of reservation.provision_requested
    reuses the same row instead of double-creating an instance; recipes are also
    required to be deterministic on HERD_request_id so a mid-flight retry names
    the same hypervisor-side resource.
    """

    __tablename__ = "dynamic_instances"
    __table_args__ = (
        (_live_by_template, _live_by_hypervisor, {"schema": _schema})
        if _schema
        else (_live_by_template, _live_by_hypervisor)
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, unique=True, index=True
    )
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, index=True
    )
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    hypervisor_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # Null until the instance is materialized as an inventory device.
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # The hypervisor-side identity (e.g. a VM id) returned by create_instance.
    instance_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="CREATING")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
