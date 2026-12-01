"""herd_common.explicit_null: an explicit null on a field the schema lists is refused
by name; anything else, an omitted field included, passes untouched (#1654)."""

from __future__ import annotations

from typing import Any

import pytest
from herd_common.explicit_null import refuse_explicit_null
from pydantic import BaseModel, ValidationError, ValidationInfo, field_validator


class _Update(BaseModel):
    name: str | None = None
    note: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _refuse(cls, v: Any, info: ValidationInfo) -> Any:
        return refuse_explicit_null(v, info)


def test_a_null_on_a_listed_field_is_refused_naming_the_field():
    with pytest.raises(ValidationError) as exc:
        _Update(name=None)
    errors = exc.value.errors(include_input=False, include_url=False)
    assert [(e["loc"], e["msg"]) for e in errors] == [
        (("name",), "Value error, name cannot be null; omit the field to leave it unchanged")
    ]


def test_a_null_on_an_unlisted_field_passes_and_stays_in_the_update():
    assert _Update(note=None).model_dump(exclude_unset=True) == {"note": None}


def test_an_omitted_field_never_reaches_the_refusal():
    assert _Update().model_dump(exclude_unset=True) == {}


@pytest.mark.parametrize("value", ["", "x", 0, False, [], {}], ids=repr)
def test_every_value_but_none_passes_unchanged(value):
    class _Any(BaseModel):
        v: Any = None

        @field_validator("v", mode="before")
        @classmethod
        def _refuse(cls, v: Any, info: ValidationInfo) -> Any:
            return refuse_explicit_null(v, info)

    assert _Any(v=value).v == value
