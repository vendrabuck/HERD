import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Uuid, false, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None
_runs_fk = f"{_schema}.execution_runs.id" if _schema else "execution_runs.id"


class DeviceHealthStatus(Base):
    __tablename__ = "device_health_status"
    __table_args__ = {"schema": _schema} if _schema else {}

    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="UNKNOWN", server_default="UNKNOWN"
    )
    last_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey(_runs_fk, ondelete="SET NULL"), nullable=True
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Whether a bad_news event was staged for the failure the row is in (issue #2329), so
    # that a recovery is sent only for a failure people were told about. NULL on a row no
    # poll has written since the column was added: the next poll settles it.
    failure_reported: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=False, server_default=false()
    )
    next_poll_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=True,
    )
    # The claim of the poll that is running (issue #2276): the time `_claim_row` also
    # writes to next_poll_at, cleared when the poll writes its outcome. A poll that dies
    # leaves it to pass by itself, as `claimed_until` of the wiring ledgers does.
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Polling tier (issue #24): "idle" or "in_use", flipped by consumed
    # reservation lifecycle events. Persisted (not derived at poll time)
    # because the events are acked exactly once and never replay, so an
    # in-memory tier would be lost on a service restart.
    poll_tier: Mapped[str] = mapped_column(
        String(10), nullable=False, default="idle", server_default="idle"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
