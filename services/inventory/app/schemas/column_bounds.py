"""Request field types bounded by the columns their values are written to.

A value that passes an inventory request schema is one its column accepts
(docs/specs/inventory.md section 8.17):

- a string field written to a `String(n)` column is at most `n` characters, equal to
  the column's length in `app/models`, an equality `test_column_bounds.py` pins
  (`column_string`);
- a string that must say something, a name above all, holds at least one character
  that is not white space (`filled_string`, or `FilledText` for one with no column of its
  own; `is_blank` is the one judgment, INV-COL-8);
- an integer field written to an `Integer` column is within Postgres's `integer`
  range (`INT32_MAX`);
- a string field written to a text or varchar column holds no NUL character,
  which neither type can store (`ColumnText`, `column_string`), refused by the ONE
  shared refusal, `herd_common.column_text.refuse_nul`: one 422 item of type
  `text_holds_nul` (INV-COL-2, the same item as INV-COL-6);
- a value written to a `json` column holds no number that is not finite (NaN,
  Infinity, or -Infinity), which the column's input refuses (`JsonObject`,
  `refuse_non_finite`), and nests at most `JSON_OBJECT_MAX_DEPTH` levels deep, so the
  responses that answer it can serialize it (`JsonObject`,
  `herd_common.json_depth.refuse_too_deep`, INV-COL-7). A `json` column stores a NUL
  and any string, so nothing else in such a value is bounded here.

Each refusal is the ordinary 422 item naming the field, with fixed wording.
"""

import math
from typing import Annotated, Any

# `ColumnText`, a string written to a `Text` column with no length bound of its own, is
# herd_common's type, re-exported (the redundant alias marks it so) so inventory's
# schemas take every column type from this one module.
from herd_common.column_text import ColumnText as ColumnText
from herd_common.column_text import refuse_nul
from herd_common.json_depth import refuse_too_deep
from pydantic import AfterValidator, Field

# Postgres `integer` is a signed 32-bit integer.
INT32_MAX = 2**31 - 1

BLANK_MESSAGE = "must not be blank or whitespace"
NON_FINITE_NUMBER_MESSAGE = "must not hold a number that is not finite (NaN or Infinity)"


def _holds_non_finite(value: Any) -> bool:
    """True when `value`, or anything nested in it, is a float that is not finite.
    Walks with its own stack, so a deeply nested value cannot exhaust the
    interpreter's recursion limit."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float):
            if not math.isfinite(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def refuse_non_finite(value: Any) -> Any:
    """The validator for a value written to a `json` column."""
    if _holds_non_finite(value):
        raise ValueError(NON_FINITE_NUMBER_MESSAGE)
    return value


# A JSON object written to a `json` column (`field_data`): holding no number that is
# not finite, and nested at most JSON_OBJECT_MAX_DEPTH levels deep (judged second, so
# a value the first rule refuses keeps its refusal).
JsonObject = Annotated[
    dict[str, Any], AfterValidator(refuse_non_finite), AfterValidator(refuse_too_deep)
]


def is_blank(text: str) -> bool:
    """True for a text with nothing in it but white space, as Python's `str.strip` knows
    it: empty, spaces, tabs, line breaks, and the no-break and other Unicode spaces."""
    return not text.strip()


def refuse_blank(value: str) -> str:
    """The validator of a string that must not be blank. The value is kept as sent: a
    space at its start or end is not refused and not removed."""
    if is_blank(value):
        raise ValueError(BLANK_MESSAGE)
    return value


def column_string(length: int, *, min_length: int | None = None) -> Any:
    """A string written to a `String(length)` column: the bound sits before the NUL
    refusal, as in `herd_common.column_text.column_text`, so a value too long is
    `string_too_long` whether or not it holds a NUL."""
    return Annotated[
        str, Field(min_length=min_length, max_length=length), AfterValidator(refuse_nul)
    ]


# What a string that must not be blank adds to its type: the refusal, of an empty value
# too, and the generated schema's "at least one character".
_NOT_BLANK = (AfterValidator(refuse_blank), Field(json_schema_extra={"minLength": 1}))

# A string that must not be blank and has no column of its own (a section's name).
FilledText = Annotated[str, *_NOT_BLANK]


def filled_string(length: int) -> Any:
    """A `column_string(length)` that must not be blank."""
    return Annotated[column_string(length), *_NOT_BLANK]
