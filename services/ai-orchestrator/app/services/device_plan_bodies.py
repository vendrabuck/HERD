"""The two bodies a plan is sent to inventory as, and nothing else (ADR 0020, ADM-2, ADM-4).

`rehearsal_items` goes into the dry run only. It alone knows the stand-in for a password
nobody typed yet, and puts it into a copy. `confirmed_items` builds the write from the
stored rows and the typed passwords, and refuses while one is missing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.services.device_plan import PlanRefused, accepted_rows

# No credential: inventory's rehearsal needs any text there, and rolls it back.
_STAND_IN = "herd-dry-run-value-never-stored"


def _item(
    row: Mapping[str, Any], template_name: str, topology_type: str, typed: Mapping[str, str]
) -> dict[str, Any]:
    return {
        "name": row["name"],
        "template_name": template_name,
        "topology_type": topology_type,
        "field_data": {**row["values"], **typed},
    }


def rehearsal_items(
    rows: Iterable[Mapping[str, Any]], template_name: str, topology_type: str
) -> list[dict[str, Any]]:
    """Every row of a plan, for the dry run."""
    return [
        _item(row, template_name, topology_type, {key: _STAND_IN for key in row["waits_for"]})
        for row in rows
    ]


def confirmed_items(
    rows: Iterable[dict[str, Any]],
    template_name: str,
    topology_type: str,
    for_all: Mapping[str, str],
    for_row: Mapping[str, Mapping[str, str]],
) -> list[dict[str, Any]]:
    """The rows the rehearsal accepted, each with the passwords the person typed: its own
    where it has one, else the one for all rows. PlanRefused, naming fields and rows and
    never a value, for a field or a row the plan does not have and for a password still
    missing. An empty text is no password, as inventory reads it."""
    rows = list(rows)
    waiting = {key for row in rows for key in row["waits_for"]}
    numbers = {str(row["number"]) for row in rows}
    asked = set(for_all).union(*(typed.keys() for typed in for_row.values()))
    if not asked <= waiting or not set(for_row) <= numbers:
        raise PlanRefused(
            422,
            "unknown_password_field",
            "A password was sent for a field or a row this plan does not ask one for. "
            "Nothing was created.",
        )
    items, missing = [], []
    for row in accepted_rows(rows):
        own = for_row.get(str(row["number"]), {})
        typed = {key: own.get(key) or for_all.get(key) or "" for key in row["waits_for"]}
        missing += [f"{key} (row {row['number']})" for key, value in typed.items() if not value]
        items.append(_item(row, template_name, topology_type, typed))
    if missing:
        rest = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
        raise PlanRefused(
            422,
            "password_missing",
            f"Type the missing passwords first: {', '.join(missing[:3])}{rest}. "
            "Nothing was created.",
        )
    return items
