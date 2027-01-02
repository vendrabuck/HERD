"""A plan an administrator reviews and confirms (ADR 0020, issues #2592, #2608, #2622): devices
from a text or a table, a new template, a new template and devices on it, and new device groups
for the devices a plan creates.

One row per plan. What the review shows (`fields`, `rows`, `explanation`, `masked_lines`,
`source_table`, the template, the groups, the topology type) is written once, with the plan's
`fingerprint`, and never changes, but that the confirmation empties `explanation`; a
refinement is another row that names this one in `from_plan_id`. Only the confirmation
(`state`, `confirmed_*`), the record of its steps (`steps`), and the results (`results`,
`outcome_counts`, `problem`, `looked_up_to`, `finished_at`) are added later. No column is for a
password: a row names the fields that wait for one, and a password field of a new template has
no default.

The list of plans reads `device_count`, `refused_count`, `outcome_counts`, and `group_count`,
never the rows, results, or groups they count: those of 500 devices are hundreds of KiB a plan.

The JSON columns are `json`, not `jsonb`: a plan is read back exactly as it was stored, so
its fingerprint can be computed again from it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, Integer, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

OPEN = "open"
# A confirm is writing the plan, or stopped and no reader has come by since.
CONFIRMED = "confirmed"
# No request of the plan is sent any more: the confirm ended, or a reader closed it.
DONE = "done"


class DevicePlan(Base):
    __tablename__ = "device_plans"
    __table_args__ = (
        Index("ix_device_plans_created_at", "created_at"),
        CheckConstraint(
            "(template_id IS NULL) = (new_template IS NOT NULL)",
            name="ck_device_plans_one_template",
        ),
        {"schema": _schema} if _schema else {},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    person_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    person_name: Mapped[str] = mapped_column(Text, nullable=False)
    # No foreign key: the plan it came from is deleted after its day when nobody confirmed it.
    from_plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # The stored template the plan is on, null in a plan that creates its own, also once that
    # one is stored: its id is in the record of the steps.
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # Of the stored template, or of the planned one.
    template_name: Mapped[str] = mapped_column(Text, nullable=False)
    # As inventory answered it: a text that is compared, never read as a time. Null with
    # `template_id`.
    template_updated_at: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The template the plan creates (`device_plan_template.PlannedTemplate`), null in a plan on
    # a stored one.
    new_template: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    # The groups the plan creates for its devices (`device_plan_groups.PlannedGroup`), null in a
    # plan without any.
    new_groups: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    # Null in a plan that holds no devices.
    topology_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    fields: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    masked_lines: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    # How the table was read and mapped (`device_plan_cells.source_table`); null for a plan
    # from a text.
    source_table: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    device_count: Mapped[int] = mapped_column(Integer, nullable=False)
    refused_count: Mapped[int] = mapped_column(Integer, nullable=False)
    group_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False, default=OPEN)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    confirmed_by_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Each step the confirm marked as sent, by name (`device_plan_steps.Step`). Null before
    # the confirm, and in a plan confirmed before steps were recorded: it had the import alone.
    steps: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Row number (as text) to `RowResult`, or null until the import ended.
    results: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Outcome to the number of `results` with it, written with them.
    outcome_counts: Mapped[dict[str, int] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The number of the last row whose name was asked for to settle it, 0 before any was: the
    # next search begins after it.
    looked_up_to: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
