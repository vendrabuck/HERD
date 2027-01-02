"""Requests and answers of the plans of devices (ADR 0020, issues #2592, #2608, and #2622).

No answer holds a password or a template's password default: a row names the fields that
wait for one, and a password field says only that the template fills it. What only a plan
from a table has (`source_table`, a row's `source`), what only one that creates a template has
(`creates_template`, `new_template`), and what only one that creates device groups has (`groups`,
`new_groups`), is left out of the answer of any other.
"""

import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal

from herd_common.column_text import refuse_nul_deep
from pydantic import AfterValidator, BaseModel, Field, StrictInt, StrictStr

from app.models.device_plan import DevicePlan
from app.schemas.device_plan_groups import NewGroup, new_groups
from app.schemas.device_plan_template import NewTemplate, new_template
from app.services.device_plan_columns import HeldBack, ShownColumn
from app.services.device_plan_results import Results, RowOutcome, in_utc, outcome_counts
from app.services.device_plan_shapes import CellShape
from app.services.device_plan_table import MAX_TABLE_ROWS, SeparatorName, Table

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


class DraftDevicesRequest(BaseModel):
    """Devices on the template the plan of the path creates."""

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


Count = Annotated[StrictInt, Field(ge=0)]


class PlanWrites(BaseModel):
    """How many of each kind of thing the confirm creates, as the page showed them."""

    template: Count
    devices: Count
    groups: Count


class ConfirmPlanRequest(BaseModel):
    fingerprint: str = Field(min_length=1, max_length=64)
    writes: PlanWrites | None = Field(
        default=None,
        description="Needed for a plan that creates more than devices: what was shown to the "
        "person. Missing or with other counts, nothing is created.",
    )
    passwords: Annotated[TypedPasswords, AfterValidator(refuse_nul_deep)] = Field(
        default={}, repr=False, description="Field key to the password for every row."
    )
    row_passwords: Annotated[
        dict[Annotated[str, Field(max_length=3)], TypedPasswords], AfterValidator(refuse_nul_deep)
    ] = Field(
        default={},
        max_length=MAX_TABLE_ROWS,
        repr=False,
        description="Row number to the passwords of that row alone.",
    )


FILL_MAX_LENGTH = 1024


# The `fill` part: field key to the one value every row gets.
FillRequest = Annotated[
    dict[
        Annotated[StrictStr, Field(max_length=FIELD_KEY_MAX_LENGTH)],
        Annotated[StrictStr, Field(max_length=FILL_MAX_LENGTH)],
    ],
    AfterValidator(refuse_nul_deep),
]


class TableColumnResponse(BaseModel):
    number: int
    header: str = Field(description='"Column 4" where the table gives none.')
    held_back: HeldBack | None = Field(description="Why the assistant would not get the column.")
    shapes: dict[CellShape, int] = Field(
        description="How many of its first cells have each shape: all the assistant would get "
        "of them. Empty for a column held back."
    )
    trimmed: int = Field(description="How many cells, the header among them, lost spaces.")


class TableColumnsResponse(BaseModel):
    separator: SeparatorName
    header_line: int = Field(
        description="The line taken for the headers, 0 for none. A guess where the request names "
        "none: a plan is made only when the person sends it."
    )
    header_looks_like_device: bool = Field(
        description="A warning: that line reads like one of the devices, so the table may have "
        "no header."
    )
    lines_like_headers: list[int] = Field(
        description="A warning: lines under it, near the top, that hold a credential's name, so "
        "the real headers may be on one of them."
    )
    rows: int
    empty_lines: int
    lines_above: int = Field(description="Lines above the header that are not read.")
    short_lines: list[int] = Field(
        description="Lines with fewer cells than the header or than most lines have."
    )
    long_lines: list[int] = Field(description="Lines with more, whose rows HERD will refuse.")
    extra_lines: list[int] = Field(
        description="Lines with more cells than the header or than most lines have, those past "
        "the header's count empty: kept, and marked."
    )
    rows_over_lines: list[int] = Field(
        description="Lines on which a row begins that a quotation mark carries over the next: "
        "kept, and marked."
    )
    columns: list[TableColumnResponse]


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


def _is_none(value: Any) -> bool:
    return value is None


def _is_false(value: Any) -> bool:
    return value is False


def _is_zero(value: Any) -> bool:
    return value == 0


class RowSource(BaseModel):
    """Where a row of a table came from, and what a person should look at."""

    line: int
    last_line: int = Field(
        description="A later line than `line` where a quotation mark carries the row over more "
        "than one: a value with a line break, or a mark left open, and then the devices on the "
        "lines after the first have no row of their own."
    )
    written: dict[str, str] = Field(
        description="Field key to the cell, where the value is not that cell letter for letter, "
        "or is a whole number a browser would show rounded."
    )
    looks_like_credential: list[str] = Field(
        description="Fields whose cell looks as if it holds a password; copied all the same."
    )
    short_line: bool
    long_line: bool
    extra_cells: bool = Field(
        description="The line has more cells than the header or than most lines have, the ones "
        "past the header's count empty: a value may stand in the wrong column."
    )


class SourceColumn(BaseModel):
    number: int
    use: Literal["used", "not_used", "held_back"]
    header: str | None = Field(default=None, description="Null for a column held back.")
    is_name: bool = False
    fields: list[str] = []
    trimmed: int = 0


class SourceTable(BaseModel):
    """How the table of a plan was read, and where each column went."""

    separator: SeparatorName
    header_line: int
    empty_lines: int
    lines_above: int
    mapped_by: Literal["assistant", "person"]
    filled: dict[str, str] = Field(description="Field key to the value every row was given.")
    columns: list[SourceColumn]


class PlanRowResponse(BaseModel):
    number: int
    name: str
    values: dict[str, Any]
    waits_for: list[str]
    marks: RowMarks
    refused: str | None = Field(
        description="Why the row is never sent: inventory's reason in the rehearsal, or HERD's "
        "for a line of a table with too many cells. Null for a row a confirm sends."
    )
    result: RowOutcome | None = None
    reason: str | None = None
    source: RowSource | None = Field(
        default=None, exclude_if=_is_none, description="Only in a plan made from a table."
    )


class PlanSummary(BaseModel):
    id: uuid.UUID
    state: Literal["open", "confirmed", "done"]
    mine: bool
    person: str
    template_name: str
    creates_template: bool = Field(
        default=False,
        exclude_if=_is_false,
        description="Only in a plan that creates the template it names.",
    )
    topology_type: TopologyType | None = Field(
        description="Null only in a plan that creates a template and holds no devices."
    )
    devices: int
    refused: int = Field(description="Rows the rehearsal refused; a confirm never sends them.")
    groups: int = Field(
        default=0,
        exclude_if=_is_zero,
        description="How many device groups it creates. Only in a plan that creates one.",
    )
    outcomes: dict[RowOutcome, int] = Field(
        description="How many rows ended each way; empty until the import ended."
    )
    created_at: datetime
    confirmed_by: str | None
    confirmed_at: datetime | None
    finished_at: datetime | None
    from_plan_id: uuid.UUID | None = Field(
        description="The plan this one was refined or made again from, or whose new template its "
        "devices were drafted on; if open, it can still be confirmed. Null for any other draft."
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
    source_table: SourceTable | None = Field(
        default=None, exclude_if=_is_none, description="Only in a plan made from a table."
    )
    new_template: NewTemplate | None = Field(
        default=None, exclude_if=_is_none, description="Only in a plan that creates a template."
    )
    new_groups: list[NewGroup] | None = Field(
        default=None, exclude_if=_is_none, description="Only in a plan that creates device groups."
    )


class PlanPage(BaseModel):
    items: list[PlanSummary]
    total: int
    skip: int
    limit: int


def _summary(
    plan: DevicePlan, outcomes: dict[str, int] | None, reader: uuid.UUID
) -> dict[str, Any]:
    return {
        "id": plan.id,
        # A confirm that stopped reads as done, with its rows not known.
        "state": plan.state if outcomes is None else "done",
        "mine": plan.person_id == reader,
        "person": plan.person_name,
        "template_name": plan.template_name,
        # The one or the other (`ck_device_plans_one_template`), and the list reads this one.
        "creates_template": plan.template_id is None,
        "topology_type": plan.topology_type,
        "devices": plan.device_count,
        "refused": plan.refused_count,
        "groups": plan.group_count,
        "outcomes": outcomes or {},
        "created_at": in_utc(plan.created_at),
        "confirmed_by": plan.confirmed_by_name,
        "confirmed_at": plan.confirmed_at and in_utc(plan.confirmed_at),
        "finished_at": plan.finished_at and in_utc(plan.finished_at),
        "from_plan_id": plan.from_plan_id,
    }


def plan_summary(
    plan: DevicePlan, outcomes: dict[str, int] | None, reader: uuid.UUID
) -> PlanSummary:
    """A plan of the list, from its counts (`device_plan_store.outcomes_now`)."""
    return PlanSummary(**_summary(plan, outcomes, reader))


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
    ends = None if results is None else outcome_counts(r.outcome for r in results.values())
    return PlanResponse(
        **_summary(plan, ends, reader),
        fingerprint=plan.fingerprint,
        fields=plan.fields,
        rows=rows,
        explanation=plan.explanation,
        masked_lines=plan.masked_lines,
        problem=plan.problem,
        source_table=plan.source_table,
        new_template=new_template(plan),
        new_groups=new_groups(plan, results),
    )


def columns_response(
    table: Table, columns: list[ShownColumn], like_headers: list[int]
) -> TableColumnsResponse:
    return TableColumnsResponse(
        separator=table.separator,
        header_line=table.header_line,
        header_looks_like_device=table.header_looks_like_device,
        lines_like_headers=like_headers,
        rows=len(table.rows),
        empty_lines=table.empty_lines,
        lines_above=table.lines_above,
        short_lines=[row.line for row in table.rows if row.is_short],
        long_lines=[row.line for row in table.rows if row.is_long],
        extra_lines=[row.line for row in table.rows if row.has_extra],
        rows_over_lines=[row.line for row in table.rows if row.last_line > row.line],
        columns=[TableColumnResponse(**asdict(column)) for column in columns],
    )
