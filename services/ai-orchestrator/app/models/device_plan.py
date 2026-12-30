"""A plan of devices an administrator's text was drafted into (ADR 0020, issue #2592).

One row per plan. What the review shows (`fields`, `rows`, `explanation`, `masked_lines`,
the template, the topology type) is written once, with the plan's `fingerprint`, and never
changes, but that the confirmation empties `explanation`; a refinement is another row that
names this one in `from_plan_id`. Only the confirmation (`state`, `confirmed_*`) and the
results (`results`, `problem`, `finished_at`) are added later. No column is for a
password: a row names the fields that wait for one.

The JSON columns are `json`, not `jsonb`: a plan is read back exactly as it was stored, so
its fingerprint can be computed again from it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Index, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

OPEN = "open"
CONFIRMED = "confirmed"
DONE = "done"


class DevicePlan(Base):
    __tablename__ = "device_plans"
    __table_args__ = (
        Index("ix_device_plans_created_at", "created_at"),
        {"schema": _schema} if _schema else {},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    person_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    person_name: Mapped[str] = mapped_column(Text, nullable=False)
    # No foreign key: the plan it came from is deleted after its day when nobody confirmed it.
    from_plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    template_name: Mapped[str] = mapped_column(Text, nullable=False)
    # As inventory answered it: a text that is compared, never read as a time.
    template_updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    topology_type: Mapped[str] = mapped_column(Text, nullable=False)
    fields: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    masked_lines: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, default=OPEN)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    confirmed_by_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Row number (as text) to `RowResult`, or null until the import ended.
    results: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)
