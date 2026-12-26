import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

# The widths of the columns a manual execute writes its request's action and ports
# to; `ManualExecuteRequest` bounds each field by them (#1803). PORT_MAX_LENGTH is
# also the width of the wiring ledgers' port columns (`l1_connection_assignments`
# `port_a` and `port_b`, `l2_port_assignments.port`, issue #1822), as wide as the
# port names cabling and inventory hold.
ACTION_MAX_LENGTH = 50
PORT_MAX_LENGTH = 255


class RunInitiator(enum.StrEnum):
    """What started a run (issue #1937, CFG-RUN-10), stored in `execution_runs.initiator`.

    Every writer passes one to `create_execution_run`, which refuses `UNKNOWN`: that
    value is only the one migration 0027 gives a row written before the column whose
    writer it cannot tell from the row.
    """

    USER = "user"
    API_TOKEN = "api_token"
    SCHEDULED_APPLY = "scheduled_apply"
    RETRY = "retry"
    HEALTH_POLL = "health_poll"
    DEVICE_CHECK = "device_check"
    WIRING = "wiring"
    DYNAMIC_INSTANCE = "dynamic_instance"
    UNKNOWN = "unknown"


INITIATOR_MAX_LENGTH = 32
_INITIATOR_CHECK = "initiator IN ({})".format(", ".join(f"'{v.value}'" for v in RunInitiator))


class ExecutionRun(Base):
    __tablename__ = "execution_runs"
    # created_at is indexed for the default `ORDER BY created_at DESC` listing;
    # the composites serve filtered listings and the reporting windowed count
    # (equality filter + created_at ordering) in a single index. See migration
    # 0008. The DESC qualifier is a no-op on SQLite and used by Postgres.
    __table_args__ = (
        Index("ix_execution_runs_created_at", text("created_at DESC")),
        Index("ix_execution_runs_device_created_at", "device_id", text("created_at DESC")),
        Index(
            "ix_execution_runs_reservation_created_at",
            "reservation_id",
            text("created_at DESC"),
        ),
        # Added for a redelivery guard keyed on dedupe_key ("has a SUCCESS run for
        # this source message already applied this (device, action, ports)?", issue
        # #133) that the consumer never called and that is gone, so no query uses
        # this index today.
        Index(
            "ix_execution_runs_dedupe_device_action",
            "dedupe_key",
            "device_id",
            "action",
        ),
        CheckConstraint(_INITIATOR_CHECK, name="ck_execution_runs_initiator"),
        {"schema": _schema} if _schema else {},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    driver_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    driver_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(ACTION_MAX_LENGTH), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # What started the run, one `RunInitiator` value; no default, so a writer that
    # names none is refused by the column (CFG-RUN-10).
    initiator: Mapped[str] = mapped_column(String(INITIATOR_MAX_LENGTH), nullable=False)
    # The admin whose retry started the run; set only on a run with initiator `retry`,
    # whose `user_id` stays the original run's (CFG-RUN-5).
    retried_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    input_params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    port_a: Mapped[str | None] = mapped_column(String(PORT_MAX_LENGTH), nullable=True)
    port_b: Mapped[str | None] = mapped_column(String(PORT_MAX_LENGTH), nullable=True)
    # NATS "<stream>:<sequence>" of the source reservation event, stable across
    # redeliveries. Written on the login, create_instance, and logout runs of a
    # dynamic-instance create (`_provision_one_instance`); null for every other run
    # and when JetStream metadata is unavailable. Rows written from #190 to #447
    # (release v0.1.0 among them) carry it on the consumer's L1, L2, and L3
    # provisioning runs too (migration 0027). It was added for a redelivery guard
    # keyed on it (issue #133) that the consumer never called and that is gone.
    dedupe_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
