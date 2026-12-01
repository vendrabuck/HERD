"""The one refusal of an explicit null on a NOT NULL column in an update body.

Every inventory update route reads its body with ``model_dump(exclude_unset=True)``
or an equivalent, so an omitted field means "leave it unchanged" and an explicit
null means "store null". For a nullable column (a description, a part number, a
poll interval override) that clears it. For a NOT NULL column it can only fail:
at the commit as a NOT NULL violation, or, for a JSON column, by storing a JSON
null that the next read cannot answer. Each update schema therefore refuses null
for its NOT NULL fields here, before any database work, as a 422 naming the field
(INV-DEV-11, issue #1016; INV-TPL-29 and INV-HYP-14, issue #1654).
"""

from typing import Any

from pydantic import ValidationInfo


def refuse_explicit_null(value: Any, info: ValidationInfo) -> Any:
    """Raise a ValueError naming the field when ``value`` is None; else return it.

    Call it from a ``field_validator(..., mode="before")`` that lists the schema's
    NOT NULL fields, so the refusal runs before the field's own type check.
    """
    if value is None:
        raise ValueError(f"{info.field_name} cannot be null; omit the field to leave it unchanged")
    return value
