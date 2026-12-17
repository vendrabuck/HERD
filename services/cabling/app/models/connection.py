import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

SHARING_EXCLUSIVE = "exclusive"
SHARING_SHARED = "shared"


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = {"schema": _schema} if _schema else {}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    device_a_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    port_a: Mapped[str] = mapped_column(String(255), nullable=False)
    device_b_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    port_b: Mapped[str] = mapped_column(String(255), nullable=False)
    connection_type: Mapped[str] = mapped_column(String(100), nullable=False, default="ethernet")
    # ADR 0019 phase 1 (BB-SHARE-1 to BB-SHARE-4): `exclusive` (one active fork may
    # claim each end) or `shared` (no end is ever claimed). Migration 0016 adds it with
    # the same server default, so every row written before it reads `exclusive`.
    sharing: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SHARING_EXCLUSIVE, server_default=SHARING_EXCLUSIVE
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(150), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    modified_by: Mapped[str | None] = mapped_column(String(150), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, onupdate=func.now()
    )
