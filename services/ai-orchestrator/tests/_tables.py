"""Tables for the tests of a plan made from one: a writer that is not the reader under test,
and the template whose fields the cells become."""

from __future__ import annotations

import json
import random
from typing import Any

from app.services import device_plan as plans

from tests._plan_world import SECTIONS, TEMPLATE_ID, headers

TABLE_SECTIONS = [
    *SECTIONS,
    {
        "name": "More",
        "fields": [
            {"key": "managed", "label": "Managed", "type": "boolean"},
            {"key": "note", "label": "Note", "type": "string"},
        ],
    },
]
FIELDS = plans.template_fields(TABLE_SECTIONS)
PLAIN_KEYS = [field.key for field in plans.model_fields(FIELDS)]


def written(cells: list[str], separator: str, quote_all: bool = False) -> str:
    """One line, quoted where it must be."""

    def one(cell: str) -> str:
        if quote_all or cell[:1].isspace() or any(c in cell for c in f'{separator}"\r\n'):
            return '"' + cell.replace('"', '""') + '"'
        return cell

    return separator.join(one(cell) for cell in cells)


def form(text: str | bytes, **parts: Any) -> dict[str, Any]:
    """The arguments of a request that sends the table, for the stored template unless a
    `plan_id` names the plan that creates one."""
    raw = text.encode() if isinstance(text, str) else text
    data = {} if "plan_id" in parts else {"template_id": TEMPLATE_ID}
    data |= {"topology_type": "PHYSICAL"}
    data |= {
        key: json.dumps(part) if key in ("mapping", "fill") and not isinstance(part, str) else part
        for key, part in parts.items()
        if part is not None
    }
    data = {key: value for key, value in data.items() if value is not None}
    return {
        "files": {"file": ("devices.csv", raw, "text/csv")},
        "data": data,
        "headers": headers(),
    }


def columns_form(text: str | bytes, **parts: Any) -> dict[str, Any]:
    """The same for the route that shows the columns, which takes no topology type."""
    sent = form(text, **parts)
    if "topology_type" not in parts:
        del sent["data"]["topology_type"]
    return sent


def mapped(name_column: int | None = 1, **columns: int) -> dict[str, Any]:
    """A mapping: `mapped(1, ip=2)`."""
    pairs = [{"column": column, "field": key} for key, column in columns.items()]
    return {"name_column": name_column, "fields": pairs}


def random_cell(chosen: random.Random, kind: str) -> str:
    if kind == "number":
        return chosen.choice(
            ["22", "0022", "-5", "1.10", "0.5", "1,500", "1e3", "9_0", "", "x", "+4", ".5", "7."]
        )
    if kind == "boolean":
        return chosen.choice(["yes", "NO", "True", "0", "1", "y", "maybe", "", "f"])
    letters = "ab-01.,;\t\"' \u00e9\u4e2d\u200b=\n"
    text = "".join(chosen.choices(letters, k=chosen.randrange(9)))
    return chosen.choice([text, f" {text}", f"{text}  ", "10.0.0.1", "auth server 10.0.0.1"])
