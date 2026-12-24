import uuid
from datetime import datetime

from sqlalchemy import DateTime, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class ConfigureLease(Base):
    """The one `configure` run a device is held for (CFG-EXEC-22, issue #2296).

    A row exists while a run holds its device; `services/configure_lease.py` is its only
    writer. `holder` is that run's id. Past `held_until` the row holds nothing.
    """

    __tablename__ = "configure_leases"
    __table_args__ = ({"schema": _schema},) if _schema else ()

    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    holder: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    held_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
