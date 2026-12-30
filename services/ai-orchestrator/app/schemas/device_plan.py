"""Requests and answers of the plans of devices (ADR 0020, issue #2592).

No answer holds a password or a template's password default: a row names the fields that
wait for one, and a password field says only that the template fills it.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from herd_common.column_text import refuse_nul_deep
from pydantic import AfterValidator, BaseModel, Field

from app.models.device_plan import DevicePlan
from app.services.device_plan import MAX_DEVICES
from app.services.device_plan_results import Results, RowOutcome, in_utc

TEXT_MAX_LENGTH = 20000
REMARK_MAX_LENGTH = 4000
PASSWORD_MAX_LENGTH = 1024
FIELD_KEY_MAX_LENGTH = 255
MAX_PASSWORD_FIELDS = 100

TopologyType = Literal["PHYSICAL", "CLOUD"]


class DraftPlanRequest(BaseModel):
    template_id: uuid.UUID
    topology_type: TopologyType
    text: str = Field(min_length=1, max_length=TEXT_MAX_LENGTH)


class RefinePlanRequest(BaseModel):
    remark: str = Field(min_length=1, max_length=REMARK_MAX_LENGTH)


# Field key to what the person typed. Forwarded to inventory's `field_data`, so a NUL is
# refused here, by the field's name and never with the value.
TypedPasswords = Annotated[
    dict[
        Annotated[str, Field(max_length=FIELD_KEY_MAX_LENGTH)],
        Annotated[str, Field(max_length=PASSWORD_MAX_LENGTH)],
    ],
    Field(max_length=MAX_PASSWORD_FIELDS),
]


class ConfirmPlanRequest(BaseModel):
    fingerprint: str = Field(min_length=1, max_length=64)
    passwords: Annotated[TypedPasswords, AfterValidator(refuse_nul_deep)] = Field(
        default={}, repr=False, description="Field key to the password for every row."
    )
    row_passwords: Annotated[
        dict[Annotated[str, Field(max_length=3)], TypedPasswords], AfterValidator(refuse_nul_deep)
    ] = Field(
        default={},
        max_length=MAX_DEVICES,
        repr=False,
        description="Row number to the passwords of that row alone.",
    )


class PlanFieldResponse(BaseModel):
    key: str
    label: str
    type: str
    required: bool
    options: list[str] | None
    default: str | int | float | bool | None = Field(
        description="What the template fills in; null for a password field, whatever it has."
    )
    has_default: bool


Mark = Literal["not_in_text", "outer_space", "hidden_characters"]


class RowMarks(BaseModel):
    name: list[Mark]
    values: dict[str, list[Mark]]
    from_template: list[str]
    missing: list[str]


class PlanRowResponse(BaseModel):
    number: int
    name: str
    values: dict[str, Any]
    waits_for: list[str]
    marks: RowMarks
    refused: str | None = Field(description="Inventory's reason in the rehearsal, or null.")
    result: RowOutcome | None = None
    reason: str | None = None


class PlanSummary(BaseModel):
    id: uuid.UUID
    state: Literal["open", "confirmed", "done"]
    mine: bool
    person: str
    template_name: str
    topology_type: TopologyType
    devices: int
    refused: int = Field(description="Rows the rehearsal refused; a confirm never sends them.")
    outcomes: dict[RowOutcome, int] = Field(
        description="How many rows ended each way; empty until the import ended."
    )
    created_at: datetime
    confirmed_by: str | None
    confirmed_at: datetime | None
    finished_at: datetime | None
    from_plan_id: uuid.UUID | None = Field(
        description="The plan this one was refined or made again from; if open, it can still be "
        "confirmed. Null for a draft."
    )


class PlanResponse(PlanSummary):
    fingerprint: str
    fields: list[PlanFieldResponse]
    rows: list[PlanRowResponse]
    explanation: str = Field(
        description="The assistant's own words, shown as its words; empty once confirmed."
    )
    masked_lines: list[int]
    problem: str | None


class PlanPage(BaseModel):
    items: list[PlanSummary]
    total: int
    skip: int
    limit: int


def _summary(plan: DevicePlan, results: Results | None, reader: uuid.UUID) -> dict[str, Any]:
    ended = [result.outcome for result in (results or {}).values()]
    return {
        "id": plan.id,
        # A confirm that stopped reads as done, with its rows not known.
        "state": plan.state if results is None else "done",
        "mine": plan.person_id == reader,
        "person": plan.person_name,
        "template_name": plan.template_name,
        "topology_type": plan.topology_type,
        "devices": len(plan.rows),
        "refused": sum(row["refused"] is not None for row in plan.rows),
        "outcomes": {outcome: ended.count(outcome) for outcome in RowOutcome if outcome in ended},
        "created_at": in_utc(plan.created_at),
        "confirmed_by": plan.confirmed_by_name,
        "confirmed_at": plan.confirmed_at and in_utc(plan.confirmed_at),
        "finished_at": plan.finished_at and in_utc(plan.finished_at),
        "from_plan_id": plan.from_plan_id,
    }


def plan_summary(plan: DevicePlan, results: Results | None, reader: uuid.UUID) -> PlanSummary:
    return PlanSummary(**_summary(plan, results, reader))


def plan_response(plan: DevicePlan, results: Results | None, reader: uuid.UUID) -> PlanResponse:
    rows = []
    for row in plan.rows:
        ended = results[row["number"]] if results else None
        rows.append(
            PlanRowResponse(
                **row,
                result=ended.outcome if ended else None,
                reason=ended.reason if ended else None,
            )
        )
    return PlanResponse(
        **_summary(plan, results, reader),
        fingerprint=plan.fingerprint,
        fields=plan.fields,
        rows=rows,
        explanation=plan.explanation,
        masked_lines=plan.masked_lines,
        problem=plan.problem,
    )
