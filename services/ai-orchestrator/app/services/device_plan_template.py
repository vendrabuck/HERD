"""The new template of a plan (ADR 0020, issue #2622): what a person sends, what is planned of
it, the one row inventory gets, and the comparison with what inventory stores.

`TemplatePlanRequest` is the person's own statement and comes from no model. Of each field but
a yes or no it takes an answer to the question whether the field holds a password or another
secret, and `planned_sections` refuses a template with one left open: the answer has no
default. What is planned is a `PlannedTemplate`, whose `PasswordField` has no place for a
default or for choices, so no plan, no stored row, and no request to inventory can carry one.

The planned form is the full form inventory stores (`FieldDefinition`): every key of a field is
there, and a number is a decimal. So `is_as_planned` compares values, and a template nobody
touched since is equal. What a template may hold beyond its shape is inventory's to say, and its
rehearsal says it. Nothing here reads or writes.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from herd_common.column_text import ColumnText
from herd_common.field_masking import is_password_type
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from pydantic_core import PydanticCustomError

from app.services.device_plan import PlanRefused
from app.services.device_plan_columns import held_back_by_header

# The kinds of a field, by the names inventory gives them (`FieldDefinition`; a test holds
# the two equal).
FieldKind = Literal["string", "number", "boolean", "dropdown", "password"]
Default = str | float | bool | None

# Inventory's connection type of a driver that runs a hypervisor and no device
# (tests/unit/test_planned_template_parity.py keeps the two equal).
HYPERVISOR_DRIVER = "Hypervisor"

DEVICE_TEMPLATES_ONLY = (
    "Only a device template can be planned here. Make a dynamic or a port template in the "
    "template editor."
)


def named_like_a_secret(key: str, label: str) -> bool:
    """Whether a field's key or label is a credential's name, by the rule the headers of a table
    are judged by (AI-TABLE-5). It only ever adds a warning or a "yes"."""
    return any(held_back_by_header(name, ()) for name in (key, label))


# --- What the person sends --------------------------------------------------------------


class _Given(BaseModel):
    """A part of the request. A key it does not have is refused, never left out without a
    word; the values are read as inventory's own schema reads them."""

    model_config = ConfigDict(extra="forbid")


class GivenField(_Given):
    key: str
    label: str
    type: FieldKind
    secret: StrictBool | None = Field(
        default=None,
        description="Whether the field holds a password or another secret. Needed for every "
        "field but a yes or no: one without it is refused. True stores the field as a password "
        "field, whatever its type.",
    )
    required: bool = False
    default: Default = Field(default=None, repr=False, description="Never for a secret.")
    options: list[str] | None = None


class GivenSection(_Given):
    name: str
    fields: list[GivenField]


class TemplatePlanRequest(_Given):
    """A whole device template, as the person corrected it. Its five texts go to text columns,
    which take no NUL; what the sections hold goes to a JSON column, which does."""

    name: ColumnText
    template_type: Literal["device"] = "device"
    driver_id: uuid.UUID
    exclusive: bool = True
    description: ColumnText | None = None
    vendor: ColumnText
    model: ColumnText
    part_number: ColumnText | None = None
    sections: list[GivenSection]

    @model_validator(mode="before")
    @classmethod
    def _refuse_another_type(cls, given: Any) -> Any:
        # Before the parts are read: such a template has others, and is refused for its type.
        if isinstance(given, dict) and given.get("template_type") in ("dynamic", "port"):
            raise PydanticCustomError("device_templates_only", DEVICE_TEMPLATES_ONLY)
        return given


# --- What is planned --------------------------------------------------------------------


class _Planned(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PasswordField(_Planned):
    """A field that holds a secret. Inventory's form of it has a default and choices; here both
    are null and can be nothing else."""

    key: str
    label: str
    type: Literal["password"] = "password"
    required: bool
    default: None = None
    options: None = None


class PlainField(_Planned):
    """A field whose value everyone who may see the device can read."""

    key: str
    label: str
    type: Literal["string", "number", "boolean", "dropdown"]
    required: bool
    default: Default
    options: list[str] | None


class PlannedSection(_Planned):
    name: str
    fields: list[Annotated[PasswordField | PlainField, Field(discriminator="type")]]


class PlannedTemplate(_Planned):
    """The template a plan creates, as `DevicePlan.new_template` keeps it: every part inventory
    is sent, and the driver's id, by which the confirm finds the driver again."""

    name: str
    template_type: Literal["device"] = "device"
    driver_id: uuid.UUID
    driver_name: str
    exclusive: bool
    description: str | None
    vendor: str
    model: str
    part_number: str | None
    sections: list[PlannedSection]

    def stored(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @classmethod
    def read(cls, stored: Mapping[str, Any]) -> PlannedTemplate:
        return cls.model_validate(stored)


@dataclass(frozen=True)
class Driver:
    """A driver as inventory answered it."""

    id: uuid.UUID
    name: str
    connection_type: str


def _refuse(code: str, faulty: list[GivenField], sentence: str) -> None:
    """PlanRefused while a field is `faulty`. The sentence names them by key, each once, and
    never a default or a choice."""
    if not faulty:
        return
    keys = list(dict.fromkeys(field.key for field in faulty))
    rest = f" and {len(keys) - 5} more" if len(keys) > 5 else ""
    named = f"{', '.join(repr(key[:100]) for key in keys[:5])}{rest}"
    raise PlanRefused(422, code, f"{sentence}: {named}. No plan was made.")


def _answers_differ(field: GivenField, secret_keys: set[str]) -> bool:
    """Inventory hides the values of a key that is a password field in any section."""
    return not field.secret and (is_password_type(field.type) or field.key in secret_keys)


def planned_sections(given: list[GivenSection]) -> list[PlannedSection]:
    """The sections as they will be stored, or PlanRefused: while an answer is missing or
    contradicts itself, and for a secret that comes with a default or with choices."""
    fields = [field for section in given for field in section.fields]
    _refuse(
        "field_not_answered",
        [field for field in fields if field.secret is None and field.type != "boolean"],
        "Say of each field whether it holds a password or another secret. Not answered",
    )
    secrets = [field for field in fields if field.secret]
    secret_keys = {field.key for field in secrets}
    _refuse(
        "field_answers_differ",
        [field for field in fields if _answers_differ(field, secret_keys)],
        "A field cannot be a password in one place and no secret in another. Correct the type "
        "or the answer",
    )
    _refuse(
        "password_field_has_a_value",
        [f for f in secrets if f.default is not None or f.options is not None],
        "A field that holds a secret has no default and no choices here, since everyone who may "
        "read the template would know them. Remove them",
    )
    return [
        PlannedSection(name=section.name, fields=[_planned_field(f) for f in section.fields])
        for section in given
    ]


def _planned_field(field: GivenField) -> PasswordField | PlainField:
    if field.secret:
        return PasswordField(key=field.key, label=field.label, required=field.required)
    return PlainField(**field.model_dump(exclude={"secret"}))


def planned_template(
    given: TemplatePlanRequest, sections: list[PlannedSection], driver: Driver
) -> PlannedTemplate:
    return PlannedTemplate(
        name=given.name,
        driver_id=driver.id,
        driver_name=driver.name,
        exclusive=given.exclusive,
        # The import reads an empty text as none.
        description=given.description or None,
        vendor=given.vendor,
        model=given.model,
        part_number=given.part_number or None,
        sections=sections,
    )


# --- What inventory gets, and what it stores ------------------------------------------------


def import_row(planned: PlannedTemplate) -> dict[str, Any]:
    """THE row a planned template is rehearsed and written as: all of it, and nothing else. The
    import finds the driver by its name."""
    row = planned.stored()
    del row["driver_id"]
    return row


# What of a stored template must be as it was reviewed before anything is made on it.
_COMPARED = (
    *("name", "template_type", "driver_id", "exclusive", "description"),
    *("vendor", "model", "part_number", "sections"),
)
_ABSENT = object()


def _same(planned: Any, stored: Any) -> bool:
    """Equal as values: 22 is 22.0. But true is not 1."""
    if isinstance(planned, bool) or isinstance(stored, bool):
        return planned is stored
    if isinstance(planned, dict) and isinstance(stored, dict):
        return planned.keys() == stored.keys() and all(
            _same(value, stored[key]) for key, value in planned.items()
        )
    if isinstance(planned, list) and isinstance(stored, list):
        return len(planned) == len(stored) and all(map(_same, planned, stored))
    return planned == stored


def is_as_planned(planned: PlannedTemplate, stored: Mapping[str, Any]) -> bool:
    """Whether a template, as inventory answers it, is the one that was reviewed."""
    mine = planned.stored()
    return all(_same(mine[part], stored.get(part, _ABSENT)) for part in _COMPARED)
