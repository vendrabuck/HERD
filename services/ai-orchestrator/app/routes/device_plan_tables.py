"""A plan of devices from a table: the two routes (ADR 0020, issue #2608).

Both take the table as a file part, read it, and store none of it; `POST /table/columns`
answers its columns and asks nobody, `POST /table` makes the plan of a table whose header line
the request names. The model, the provider, and the caller's daily tokens are needed only when
it brings no `mapping`.
"""

import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from herd_common.validation_errors import body_too_large_error, extends_body_limit
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.routes.device_plans import (
    refusal_of,
    require_admin_assistant,
    require_provider,
    the_person,
)
from app.schemas.device_plan import (
    FillRequest,
    PlanResponse,
    TableColumnsResponse,
    TopologyType,
    columns_response,
    plan_response,
)
from app.services import device_plan_table_flow as flow
from app.services.ai_client import AIClient, get_ai_client
from app.services.device_plan import PlanRefused
from app.services.device_plan_columns import SHOWN_MAX_LENGTH, MappingAnswer, mapping_not_usable
from app.services.device_plan_flow import Person
from app.services.device_plan_table import TABLE_MAX_BYTES, SeparatorName, header_line_needed
from app.services.refusal_text import bounded

# The parts of the two forms, as the routes below declare them (a test holds them equal).
COLUMNS_PARTS = ("file", "template_id", "separator", "header_line")
DRAFT_PARTS = (*COLUMNS_PARTS, "topology_type", "held_back", "mapping", "fill")
# The one that holds a number and comes once for every column.
PART_THAT_REPEATS = "held_back"


def the_form(*parts: str) -> Callable[[Request], Awaitable[None]]:
    """Refuses a form HERD would read otherwise than it was sent: a part of another name is
    not read at all, so a misspelt `held_back` would leave its column open; of two parts of
    one name only the last is read; and an empty `mapping` counts as none, which would ask
    the model."""

    async def judge(request: Request) -> None:
        form = await request.form()
        for part, times in Counter(name for name, _ in form.multi_items()).items():
            shown = bounded(part, SHOWN_MAX_LENGTH)
            if part not in parts:
                why = f"This request has no part '{shown}', only {', '.join(parts)}."
                raise refusal_of(PlanRefused(422, "part_unknown", f"{why} No plan was made."))
            if times > 1 and part != PART_THAT_REPEATS:
                why = f"The part '{shown}' was sent {times} times. Send it once. No plan was made."
                raise refusal_of(PlanRefused(422, "part_repeated", why))
        if form.get("mapping") == "":
            raise refusal_of(
                mapping_not_usable(
                    "The mapping of this request is empty. Leave it out to ask the assistant."
                )
            )

    return judge


router = APIRouter(
    prefix="/admin/plans/table",
    tags=["admin-plans"],
    # Who asks is judged before what the form holds.
    dependencies=[Depends(require_admin_assistant), Depends(the_person)],
)

_MAPPING = TypeAdapter(MappingAnswer)
_FILL = TypeAdapter(FillRequest)


HeaderLine = Annotated[
    int | None,
    Form(
        ge=0,
        description="The line that holds the headers, as the person says; 0 says that none does. "
        "A draft has to name it. Without it `table/columns` shows the first line that is not "
        "empty as HERD's guess.",
    ),
]


async def the_named_line(header_line: HeaderLine = None) -> int:
    """THE rule of the header line: no plan is made of a table on HERD's own guess of it,
    whoever maps the columns. Only who asks and `the_form` are judged before it."""
    if header_line is None:
        raise refusal_of(header_line_needed())
    return header_line


async def the_table(
    file: Annotated[UploadFile, File(description="The table, as CSV in UTF-8.")],
    separator: Annotated[SeparatorName | None, Form(description="Absent: found by HERD.")] = None,
) -> flow.GivenTable:
    """The table of the form. One byte past the limit is read, so a longer file is refused
    exactly at it, whatever the request body limit is."""
    raw = await file.read(TABLE_MAX_BYTES + 1)
    if len(raw) > TABLE_MAX_BYTES:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, [body_too_large_error(TABLE_MAX_BYTES)]
        )
    return flow.GivenTable(raw, separator)


def ai_client_maker() -> Callable[[], AIClient]:
    """Makes the client only when the model is asked: `get_ai_client` as a dependency would
    refuse a request that brings its own mapping where no provider can be built."""
    return get_ai_client


def _read_json(part: str, shape: TypeAdapter, what: str) -> Any:
    try:
        return shape.validate_json(part)
    except ValidationError:
        raise mapping_not_usable(f"The {what} of this request could not be read.") from None


@router.post(
    "/columns",
    response_model=TableColumnsResponse,
    dependencies=[Depends(the_form(*COLUMNS_PARTS))],
)
@extends_body_limit(lambda: TABLE_MAX_BYTES)
async def read_table_columns(
    template_id: Annotated[uuid.UUID, Form()],
    header_line: HeaderLine = None,
    given: flow.GivenTable = Depends(the_table),
    person: Person = Depends(the_person),
) -> TableColumnsResponse:
    """Show the columns of a table, which of them are held back, and exactly what the
    assistant would get of the others: the header and the shapes of the first cells, never a
    cell. Without a `header_line` it shows the line HERD would take, and says what speaks
    against it. Asks no model, stores nothing, and reads only the template."""
    try:
        shown = await flow.read_columns(person, template_id, given, header_line)
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return columns_response(*shown)


@router.post(
    "",
    response_model=PlanResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(the_form(*DRAFT_PARTS))],
)
@extends_body_limit(lambda: TABLE_MAX_BYTES)
async def draft_plan_from_table(
    template_id: Annotated[uuid.UUID, Form()],
    topology_type: Annotated[TopologyType, Form()],
    held_back: Annotated[
        list[int], Form(description="The columns to hold back; repeat the part for each.")
    ] = [],  # noqa: B006
    mapping: Annotated[
        str | None,
        Form(
            description='JSON: `{"name_column": 1, "fields": [{"column": 2, "field": "ip"}]}`. '
            "With it no model is asked."
        ),
    ] = None,
    fill: Annotated[
        str | None, Form(description="JSON: field key to one plain value for every row.")
    ] = None,
    header_line: int = Depends(the_named_line),
    given: flow.GivenTable = Depends(the_table),
    person: Person = Depends(the_person),
    make_ai: Callable[[], AIClient] = Depends(ai_client_maker),
    db: AsyncSession = Depends(get_db),
) -> PlanResponse:
    """Make a plan of up to 500 devices from a table whose `header_line` the request names. The
    assistant, or the request's own mapping, says which column is which field; every value is
    copied from the table. Checks the rows against the inventory without storing anything
    there. Creates no device."""
    if mapping is None:
        require_provider()
    try:
        asked = None if mapping is None else _read_json(mapping, _MAPPING, "mapping")
        plan = await flow.draft_from_table(
            db,
            make_ai() if asked is None else None,
            person,
            template_id=template_id,
            topology_type=topology_type,
            given=given,
            header_line=header_line,
            marked=held_back,
            asked=asked,
            fill=_read_json(fill, _FILL, "values for every row") if fill is not None else {},
        )
    except PlanRefused as exc:
        raise refusal_of(exc) from exc
    return plan_response(plan, None, person.id)
