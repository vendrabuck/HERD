import math
import re
import uuid
from datetime import datetime
from typing import Any, Literal

from herd_common.driver_context import (
    case_colliding_field_keys,
    case_colliding_field_keys_detail,
    reserved_field_keys,
    reserved_field_keys_detail,
)
from pydantic import BaseModel, ValidationInfo, field_validator, model_validator

from app.schemas.column_bounds import NON_FINITE_NUMBER_MESSAGE, ColumnText, column_string
from app.schemas.device import PollInterval, _validate_poll_interval
from app.schemas.explicit_null import refuse_explicit_null

# The device_templates columns' widths (String(255), app/models/template.py).
TEMPLATE_STRING_MAX_LENGTH = 255
TemplateString = column_string(TEMPLATE_STRING_MAX_LENGTH)


FIELD_KEY_CHARACTERS_MESSAGE = "Field key must contain only alphanumeric characters and underscores"
_FIELD_KEY = re.compile(r"[a-zA-Z0-9_]+")


def field_key_is_valid(key: str) -> bool:
    """True when `key` is one or more letters, digits, and underscores, and nothing
    else: `fullmatch`, so a trailing newline is refused (issue #1785)."""
    return _FIELD_KEY.fullmatch(key) is not None


def field_key_characters_detail(keys: list[str]) -> str:
    """The refusal naming each key once, in order, quoted with `repr` so a newline or
    another control character shows as an escape, never raw (issue #1785)."""
    named = list(dict.fromkeys(keys))
    return f"{FIELD_KEY_CHARACTERS_MESSAGE}: {', '.join(repr(key) for key in named)}"


class FieldDefinition(BaseModel):
    key: str
    label: str
    type: Literal["string", "number", "boolean", "dropdown", "password"]
    required: bool = False
    default: str | float | bool | None = None
    options: list[str] | None = None

    @field_validator("default")
    @classmethod
    def refuse_non_finite_default(cls, v: str | float | bool | None) -> str | float | bool | None:
        # Sections are stored in a `json` column, which refuses NaN and Infinity.
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(NON_FINITE_NUMBER_MESSAGE)
        return v

    @field_validator("key")
    @classmethod
    def validate_key_format(cls, v: str) -> str:
        # One final newline passes here, as it did under the old `^...$` check, so
        # a template stored with such a key stays editable; create refuses it
        # (TemplateCreate.refuse_newline_and_reserved_field_keys) and so does an update that
        # adds it (template_service.update_template), issue #1785.
        if not v:
            raise ValueError("Field key must not be empty")
        if not field_key_is_valid(v.removesuffix("\n")):
            raise ValueError(field_key_characters_detail([v]))
        return v

    @model_validator(mode="after")
    def validate_options_and_default(self):
        if self.type == "dropdown":
            if not self.options or len(self.options) == 0:
                raise ValueError("Dropdown fields must have an options list")
            for opt in self.options:
                if not opt or not opt.strip():
                    raise ValueError("Dropdown options must not contain empty strings")
        else:
            if self.options is not None:
                raise ValueError("Only dropdown fields may have options")

        if self.default is not None:
            if self.type in ("string", "password") and not isinstance(self.default, str):
                raise ValueError(f"Default for {self.type} field must be a string")
            if self.type == "number" and not isinstance(self.default, (int, float)):
                raise ValueError("Default for number field must be a number")
            if self.type == "boolean" and not isinstance(self.default, bool):
                raise ValueError("Default for boolean field must be a boolean")
            if self.type == "dropdown":
                if not isinstance(self.default, str):
                    raise ValueError("Default for dropdown field must be a string")
                if self.default not in self.options:
                    # Each submitted value is quoted with repr: a plain `str` takes a
                    # lone surrogate, and pydantic-core cannot build an error whose
                    # message holds one (it raises UnicodeEncodeError, a 500), while
                    # repr writes it as its escape (herd_common.validation_errors).
                    options = ", ".join(repr(option) for option in self.options)
                    raise ValueError(f"Default {self.default!r} is not in options: {options}")
        return self


class SectionDefinition(BaseModel):
    name: str
    fields: list[FieldDefinition]

    @field_validator("name")
    @classmethod
    def validate_name_not_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Section name must not be empty")
        return v

    @model_validator(mode="after")
    def validate_unique_field_keys(self):
        keys = [f.key for f in self.fields]
        if len(keys) != len(set(keys)):
            seen = set()
            dupes = [k for k in keys if k in seen or seen.add(k)]
            raise ValueError(f"Duplicate field keys in section: {', '.join(dupes)}")
        return self


def section_field_keys(sections: list[SectionDefinition]) -> list[str]:
    """Every field key of `sections`, in order."""
    return [field.key for section in sections for field in section.fields]


TemplateType = Literal["device", "port", "dynamic"]


class TemplateCreate(BaseModel):
    name: TemplateString
    template_type: TemplateType = "device"
    driver_id: uuid.UUID | None = None
    hypervisor_id: uuid.UUID | None = None
    exclusive: bool = True
    icon: ColumnText | None = None
    description: ColumnText | None = None
    vendor: TemplateString | None = None
    model: TemplateString | None = None
    part_number: TemplateString | None = None
    sections: list[SectionDefinition]
    poll_interval_seconds: PollInterval | None = None

    @field_validator("vendor", "model")
    @classmethod
    def validate_identity_not_whitespace(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.strip():
            raise ValueError("Value must not be blank or whitespace")
        return v

    @field_validator("part_number")
    @classmethod
    def validate_part_number_not_whitespace(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not v.strip():
            raise ValueError("part_number must not be blank or whitespace")
        return v

    @field_validator("poll_interval_seconds")
    @classmethod
    def _check_poll_interval(cls, v: int | None) -> int | None:
        return _validate_poll_interval(v)

    @model_validator(mode="after")
    def validate_sections(self):
        if len(self.sections) == 0:
            raise ValueError("At least one section is required")
        # hypervisor_id is meaningful only on dynamic templates.
        if self.hypervisor_id is not None and self.template_type != "dynamic":
            raise ValueError("hypervisor_id is only valid on dynamic templates")
        # driver_id rides both device and dynamic templates (device driver, recipe).
        if self.driver_id is not None and self.template_type not in ("device", "dynamic"):
            raise ValueError("driver_id is only valid on device or dynamic templates")
        if self.template_type == "device" and self.driver_id is None:
            raise ValueError("Device templates must have a driver")
        if self.template_type == "dynamic":
            # A dynamic template needs BOTH a recipe driver and a hypervisor.
            if self.driver_id is None:
                raise ValueError("Dynamic templates must have a driver")
            if self.hypervisor_id is None:
                raise ValueError("Dynamic templates must have a hypervisor")
        # vendor/model identity is required only for device templates; dynamic
        # templates are exempt from the "unknown" identity rule.
        if self.template_type == "device":
            if not self.vendor or not self.vendor.strip():
                raise ValueError("vendor is required for device templates")
            if not self.model or not self.model.strip():
                raise ValueError("model is required for device templates")
        return self

    @model_validator(mode="after")
    def refuse_newline_and_reserved_field_keys(self):
        # A key ending in a newline, or one keyed like a name the driver's context
        # reserves (the driver could receive another value), is refused (issue
        # #1785, INV-TPL-5). An update refuses only the keys it adds
        # (template_service.update_template).
        keys = section_field_keys(self.sections)
        invalid = [key for key in keys if not field_key_is_valid(key)]
        if invalid:
            raise ValueError(field_key_characters_detail(invalid))
        refused = reserved_field_keys(keys, self.template_type)
        if refused:
            raise ValueError(reserved_field_keys_detail(refused))
        return self

    @model_validator(mode="after")
    def refuse_case_colliding_field_keys(self):
        # Two field keys that differ only in case, in one section or in two, would be
        # one variable in the driver child's environment (INV-TPL-32). Runs after the
        # key format and reserved-key refusals, so a body has one refusal. An update
        # refuses only a group holding a key it adds (template_service.update_template).
        groups = case_colliding_field_keys(section_field_keys(self.sections), self.template_type)
        if groups:
            raise ValueError(case_colliding_field_keys_detail(groups))
        return self


class TemplateUpdate(BaseModel):
    name: TemplateString | None = None
    driver_id: uuid.UUID | None = None
    hypervisor_id: uuid.UUID | None = None
    exclusive: bool | None = None
    icon: ColumnText | None = None
    description: ColumnText | None = None
    vendor: TemplateString | None = None
    model: TemplateString | None = None
    part_number: TemplateString | None = None
    sections: list[SectionDefinition] | None = None
    poll_interval_seconds: PollInterval | None = None

    @field_validator("name", "exclusive", "vendor", "model", "sections", mode="before")
    @classmethod
    def _refuse_explicit_null(cls, v: Any, info: ValidationInfo) -> Any:
        # NOT NULL columns (issue #1654): an explicit null used to reach the
        # commit (an unhandled 500) or, for sections, store a JSON null the next
        # read could not answer. An omitted field is still left unchanged; null
        # still clears icon, description, part_number, and the poll interval.
        return refuse_explicit_null(v, info)

    @field_validator("vendor", "model")
    @classmethod
    def validate_identity_not_whitespace(cls, v: str) -> str:
        # A null never reaches here: _refuse_explicit_null runs first.
        if not v.strip():
            raise ValueError("Value must not be blank or whitespace")
        return v

    @field_validator("poll_interval_seconds")
    @classmethod
    def _check_poll_interval(cls, v: int | None) -> int | None:
        return _validate_poll_interval(v)

    @model_validator(mode="after")
    def validate_sections(self):
        if self.sections is not None and len(self.sections) == 0:
            raise ValueError("At least one section is required")
        return self


class TemplateResponse(BaseModel):
    id: uuid.UUID
    name: str
    template_type: str
    driver_id: uuid.UUID | None = None
    driver_name: str | None = None
    # Derived through template.driver so the execution service can load the
    # recipe/driver package (load_driver needs sha256 + filename). Null when the
    # template has no driver (port templates). Mirrors DeviceResponse.
    driver_sha256: str | None = None
    driver_filename: str | None = None
    hypervisor_id: uuid.UUID | None = None
    connection_type: str | None = None
    exclusive: bool
    icon: str | None
    description: str | None
    vendor: str
    model: str
    part_number: str | None = None
    sections: list[dict[str, Any]]
    created_at: datetime
    updated_at: datetime
    modified_by: uuid.UUID | None = None
    poll_interval_seconds: int | None = None

    model_config = {"from_attributes": True}


class PaginatedTemplateResponse(BaseModel):
    items: list[TemplateResponse]
    total: int
    skip: int
    limit: int


class TemplateRecipeHoldResponse(BaseModel):
    """A dynamic template's recipe as execution's hold read sees it, with its row and
    the named hypervisor's row held `FOR SHARE` (DYN-HOLD-3, issues #2004 and #2005).
    `template_found` false says the template is gone (both ids are then null); the
    route never answers 404 for it."""

    template_found: bool
    driver_id: uuid.UUID | None
    hypervisor_id: uuid.UUID | None
    hypervisor_found: bool
