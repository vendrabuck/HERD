"""The steps of making a plan from a table, in their order (ADR 0020, issue #2608).

`read_columns` shows what HERD read, which line it took for the headers with what speaks
against it, and what the assistant would get, and asks nobody.
`draft_from_table` reads the same table again, gets the mapping from the person or from the
model, copies the rows, and hands them to `rehearse_and_store`, the end every plan shares.
The table is read, judged, and copied on a bulk worker thread, and no database connection is held
while it, inventory, or the model is waited for.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from herd_common.bulk_work import run_bulk_work
from herd_common.read_transaction import end_read_transaction
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_plan import DevicePlan
from app.services import usage_repo
from app.services.ai_client import AIClient
from app.services.device_plan import PlanField, PlanRefused
from app.services.device_plan_cells import source_table, table_rows
from app.services.device_plan_columns import (
    ColumnMapping,
    MappingAnswer,
    ShownColumn,
    build_mapping_tool,
    filled_values,
    lines_like_headers,
    mapping_message,
    mapping_unreadable,
    no_name_column,
    read_mapping,
    requested_mapping,
    shown_columns,
)
from app.services.device_plan_flow import (
    Basis,
    Person,
    answer_of_the_model,
    planned_basis,
    rehearse_and_store,
    stored_basis,
)
from app.services.device_plan_table import SeparatorName, Table, read_table

ANSWER_CUT_TEXT = (
    "The assistant's answer was cut off, so no plan was made. Try again, or choose the "
    "columns yourself."
)


@dataclass(frozen=True)
class GivenTable:
    """The table as it was sent, and how the person says it is to be read."""

    raw: bytes = field(repr=False)
    separator: SeparatorName | None = None


@dataclass(frozen=True)
class DraftedOn:
    """The template the table is read for: a stored one, or the one an open plan creates. One of
    the two is given."""

    template_id: uuid.UUID | None
    plan_id: uuid.UUID | None

    async def planned(
        self, db: AsyncSession, person: Person, topology_type: str | None = None
    ) -> Basis | None:
        """The basis where a plan creates the template, which is known before anything of the
        table is read; None for a stored one."""
        if self.plan_id is None:
            return None
        return await planned_basis(db, person, self.plan_id, topology_type)

    async def stored(self, person: Person, topology_type: str | None = None) -> Basis:
        return await stored_basis(person, self.template_id, topology_type)


async def _read(given: GivenTable, header_line: int | None) -> Table:
    return await run_bulk_work(read_table, given.raw, given.separator, header_line)


async def read_columns(
    db: AsyncSession, person: Person, on: DraftedOn, given: GivenTable, header_line: int | None
) -> tuple[Table, list[ShownColumn], list[int]]:
    """The table, its columns, and the lines that may hold the real headers. Only here may the
    header line be absent, and HERD's guess of it be read."""
    planned = await on.planned(db, person)
    await end_read_transaction(db)
    table = await _read(given, header_line)
    fields = (planned or await on.stored(person)).fields
    columns = await run_bulk_work(shown_columns, table, fields)
    return table, columns, await run_bulk_work(lines_like_headers, table, fields)


async def draft_from_table(
    db: AsyncSession,
    ai: AIClient | None,
    person: Person,
    *,
    on: DraftedOn,
    topology_type: str,
    given: GivenTable,
    header_line: int,
    marked: Collection[int],
    asked: MappingAnswer | None,
    fill: Mapping[str, str],
) -> DevicePlan:
    """A plan of the table's rows. `ai` is asked for the mapping when `asked` is None, and
    only then is the caller's quota checked and booked.

    `header_line` is the person's word, 0 for a table without headers, and there is no plan
    without it: so a header, sent to the model or kept in the plan, is a cell of the line they
    named and never of one HERD took for it."""
    planned = await on.planned(db, person, topology_type)
    if asked is None:
        await usage_repo.enforce_quota(db, person.id)
    await end_read_transaction(db)
    table = await _read(given, header_line)
    if all(row.is_long for row in table.rows):
        raise PlanRefused(
            422,
            "no_row_to_check",
            "Every row has more cells than the header, so no plan was made. Correct the table.",
        )
    basis = planned or await on.stored(person, topology_type)
    fields = basis.fields
    filled = filled_values(fill, fields)
    columns = await run_bulk_work(shown_columns, table, fields, marked)
    if asked is None:
        mapping, explanation = await _ask_for_the_mapping(
            db, ai, person, basis.template["name"], fields, filled, columns
        )
        mapped_by = "assistant"
    else:
        mapping = requested_mapping(asked, table.columns, marked, fields, filled)
        explanation, mapped_by = "", "person"
    await end_read_transaction(db)
    rows = await run_bulk_work(table_rows, table, mapping, fields, filled)
    kept = source_table(table, columns, mapping, filled, mapped_by)
    basis = replace(basis, source_table=kept)
    return await rehearse_and_store(db, person, basis, rows, explanation, [])


async def _ask_for_the_mapping(
    db: AsyncSession,
    ai: AIClient,
    person: Person,
    template_name: str,
    fields: list[PlanField],
    filled: Mapping[str, Any],
    columns: list[ShownColumn],
) -> tuple[ColumnMapping, str]:
    offered = [column for column in columns if column.held_back is None]
    if not offered:
        raise no_name_column()
    open_fields = [field for field in fields if field.key not in filled]
    message = mapping_message(template_name, open_fields, offered)
    answer = await answer_of_the_model(
        db,
        person,
        ai.map_columns(message=message, tool=build_mapping_tool(offered, open_fields)),
        message,
        cut=ANSWER_CUT_TEXT,
        not_whole=mapping_unreadable(),
    )
    return read_mapping(answer, columns, fields, filled)
