"""The new template in the answer of a plan (ADR 0020, issue #2622). The request is
`TemplatePlanRequest` in `app/services/device_plan_template.py`.

No password field has a place for a default here either: its `default` is null.
"""

import uuid

from pydantic import BaseModel, Field

from app.models.device_plan import DevicePlan
from app.services.device_plan_results import RowOutcome
from app.services.device_plan_template import (
    Default,
    FieldKind,
    PlannedTemplate,
    named_like_a_secret,
)
from app.services.device_plan_template_ends import template_now

READ_BY_EVERYONE_TEXT = "Everyone who may see the device will read this value."


class NewTemplateField(BaseModel):
    key: str
    label: str
    type: FieldKind
    required: bool
    default: Default = Field(description="Null for a password field, always.")
    options: list[str] | None
    warning: str | None = Field(
        description="What to say beside a field that is named like a credential and was answered "
        "as holding no secret."
    )


class NewTemplateSection(BaseModel):
    name: str
    fields: list[NewTemplateField]


class NewTemplate(BaseModel):
    """The template the plan creates, as it will be stored, and what became of it."""

    name: str
    driver_id: uuid.UUID
    driver_name: str
    exclusive: bool
    description: str | None
    vendor: str
    model: str
    part_number: str | None
    sections: list[NewTemplateSection]
    result: RowOutcome | None = Field(description="Null until the confirm ended.")
    reason: str | None = Field(
        description="Why it is not created or not known; beside `created`, why nothing may be "
        "made on it."
    )
    template_id: uuid.UUID | None = Field(
        description="The stored template, once HERD has read it back."
    )


def _warning(key: str, label: str, kind: FieldKind) -> str | None:
    # A yes or no is not asked about, and a password field is hidden.
    if kind in ("boolean", "password") or not named_like_a_secret(key, label):
        return None
    return READ_BY_EVERYONE_TEXT


def new_template(plan: DevicePlan) -> NewTemplate | None:
    if plan.new_template is None:
        return None
    planned, now = PlannedTemplate.read(plan.new_template), template_now(plan)
    parts = planned.model_dump(exclude={"template_type", "sections"})
    sections = [
        NewTemplateSection(
            name=section.name,
            fields=[
                NewTemplateField(**f.model_dump(), warning=_warning(f.key, f.label, f.type))
                for f in section.fields
            ],
        )
        for section in planned.sections
    ]
    return NewTemplate(
        **parts,
        sections=sections,
        result=now and now.outcome,
        reason=now and now.reason,
        template_id=now and now.id,
    )
