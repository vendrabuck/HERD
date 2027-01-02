import uuid
from datetime import datetime

from sqlalchemy import DateTime, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class InstanceRequest(Base):
    """One dynamic request a device was asked for, kept after the device is gone
    (INV-DYN-16). `closed_at` set: the request's instance was torn down, and no device is
    stored for it any more. The row is also the lock a create and a close of one request
    take turns on (`app.services.instance_request`)."""

    __tablename__ = "instance_requests"
    __table_args__ = {"schema": _schema} if _schema else {}

    request_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
