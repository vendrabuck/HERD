"""How the cells of a table become the rows of a plan (ADR 0020, ADM-2, issue #2608).

Every value is the cell of its line and column, letter for letter, or that cell read as the
number or the yes or no its field asks for, with the cell kept beside it in the row's
`source`. Nothing here takes a value from the model: `table_rows` gets the numbers of the
columns and reads the table itself.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from herd_common.config_redaction import redact_command_text

from app.services.device_plan import (
    DraftedDevice,
    EveryValueKnown,
    PlanField,
    plan_rows,
    text_form,
)
from app.services.device_plan_columns import ColumnMapping, ShownColumn, lines_like_headers
from app.services.device_plan_shapes import FALSE_WORDS, NUMBER, TRUE_WORDS
from app.services.device_plan_table import Table, TableRow

# Any number this long fits a float. A longer cell stays text, which the rehearsal refuses.
_NUMBER_MAX_LENGTH = 300
# The largest whole number every reader of JSON holds exactly. A browser shows a larger one
# rounded.
_EXACT_IN_A_BROWSER = 2**53 - 1


def value_of(cell: str, field_type: str) -> str | int | float | bool:
    """A cell that is not empty as its field's value. One that is no such value stays as it
    is written, and the rehearsal refuses its row and says why."""
    if field_type == "number" and len(cell) <= _NUMBER_MAX_LENGTH:
        number = NUMBER.fullmatch(cell)
        if number:
            return float(cell) if number[1] else int(cell)
    if field_type == "boolean":
        word = cell.lower()
        if word in TRUE_WORDS or word in FALSE_WORDS:
            return word in TRUE_WORDS
    return cell


def _reads_as(value: Any, cell: str) -> bool:
    """Whether the person who reads the value on a page reads the cell, letter for letter."""
    if isinstance(value, int) and abs(value) > _EXACT_IN_A_BROWSER:
        return False
    return text_form(value) == cell


def table_rows(
    table: Table,
    mapping: ColumnMapping,
    fields: list[PlanField],
    filled: Mapping[str, str],
) -> list[dict[str, Any]]:
    """The plan's rows before the rehearsal, one for each line of the table. A line with
    more cells than the header is refused here and holds no value."""
    type_of = {field.key: field.type for field in fields}
    cells = [_cells_of(row, mapping, type_of, filled) for row in table.rows]
    devices = [
        DraftedDevice(
            name="" if row.is_long else row.cells[mapping.name_column - 1],
            values={key: value_of(cell, type_of[key]) for key, cell in written.items()},
        )
        for row, written in zip(table.rows, cells, strict=True)
    ]
    rows = plan_rows(devices, fields, EveryValueKnown())
    for made, line, written in zip(rows, table.rows, cells, strict=True):
        made["source"] = {
            "line": line.line,
            "written": {
                key: cell
                for key, cell in written.items()
                if not _reads_as(made["values"][key], cell)
            },
            "looks_like_credential": [
                key for key, cell in written.items() if redact_command_text(cell)[1]
            ],
            "short_line": line.is_short,
            "long_line": line.is_long,
            "extra_cells": line.has_extra,
        }
        if line.is_long:
            made["refused"] = _too_many_cells(table, line)
            made["waits_for"] = []
            made["marks"] = {"name": [], "values": {}, "from_template": [], "missing": []}
    return rows


def _cells_of(
    row: TableRow, mapping: ColumnMapping, keys: Sequence[str], filled: Mapping[str, str]
) -> dict[str, str]:
    """What the table, or the person for every row, gives each field, in the template's
    order. An empty cell gives nothing."""
    if row.is_long:
        return {}
    given = {key: row.cells[column - 1] for key, column in mapping.column_of.items()} | dict(filled)
    return {key: given[key] for key in keys if given.get(key)}


def _too_many_cells(table: Table, row: TableRow) -> str:
    compared = "the header has" if table.header_line else "most lines have"
    return (
        f"Line {row.line} of the table has {row.count} cells and {compared} "
        f"{table.cells_in_a_line}, so HERD cannot tell which value belongs where. Correct the "
        "line and draft the table again."
    )


def source_table(
    table: Table,
    columns: Sequence[ShownColumn],
    mapping: ColumnMapping,
    fields: Sequence[PlanField],
    filled: Mapping[str, str],
    mapped_by: str,
) -> dict[str, Any]:
    """What the plan keeps of its table: how it was read and where each column went. Of a
    column held back it keeps the number alone, and also of every column without a use where
    the person mapped the table and left open a header line that a warning speaks against:
    its text may be a device's."""
    is_doubted = not table.is_header_named and (
        table.header_looks_like_device or bool(lines_like_headers(table, fields))
    )
    keys_of: dict[int, list[str]] = {}
    for key, column in mapping.column_of.items():
        keys_of.setdefault(column, []).append(key)
    kept = []
    for column in columns:
        is_name = column.number == mapping.name_column
        keys = keys_of.get(column.number, [])
        if (column.held_back or is_doubted) and not is_name and not keys:
            kept.append({"number": column.number, "use": "held_back"})
            continue
        kept.append(
            {
                "number": column.number,
                "use": "used" if is_name or keys else "not_used",
                "header": column.header,
                "is_name": is_name,
                "fields": keys,
                "trimmed": column.trimmed,
            }
        )
    return {
        "separator": table.separator,
        "header_line": table.header_line,
        "empty_lines": table.empty_lines,
        "lines_above": table.lines_above,
        "mapped_by": mapped_by,
        "filled": dict(filled),
        "columns": kept,
    }
