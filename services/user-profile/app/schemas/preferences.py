import json
import uuid
from datetime import datetime
from typing import Annotated, Any

from herd_common.column_text import ColumnText, refuse_nul_deep
from herd_common.json_depth import refuse_too_deep
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
)

# Bounds for preference payloads. These are self-scoped (a user can only set
# their own row), so the caps exist to keep a single row from holding an
# unbounded JSONB blob and to enforce that page_sizes really are positive page
# sizes, which downstream code (the frontend getPageSize) assumes.
_MAX_KEYS = 200
_MAX_PAGE_SIZE = 500
_MAX_BLOB_BYTES = 64 * 1024  # 64 KB serialized cap per dict field

# A preference object is written to a jsonb column, which refuses a NUL character in
# any string or key it holds (issue #1764): such an object is refused with one 422
# item of type `text_holds_nul` at the field. It is answered back by
# PreferencesResponse, so one that holds no NUL but is nested deeper than
# JSON_OBJECT_MAX_DEPTH levels is refused with one 422 item of type `json_too_deep` at
# the field (OPS-PREF-9, issue #1842).
JsonbObject = Annotated[dict, AfterValidator(refuse_nul_deep), AfterValidator(refuse_too_deep)]


def _validate_page_sizes(value: dict | None) -> dict | None:
    if value is None:
        return value
    if len(value) > _MAX_KEYS:
        raise ValueError(f"page_sizes has too many keys (max {_MAX_KEYS})")
    for key, size in value.items():
        # bool is a subclass of int; reject it so True/False is not a page size.
        if not isinstance(size, int) or isinstance(size, bool):
            raise ValueError(f"page_sizes[{key!r}] must be an integer")
        if not 1 <= size <= _MAX_PAGE_SIZE:
            raise ValueError(f"page_sizes[{key!r}] must be between 1 and {_MAX_PAGE_SIZE}")
    return value


def _validate_blob(value: dict | None, field_name: str) -> dict | None:
    if value is None:
        return value
    if len(value) > _MAX_KEYS:
        raise ValueError(f"{field_name} has too many keys (max {_MAX_KEYS})")
    try:
        size = len(json.dumps(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be JSON-serializable") from exc
    if size > _MAX_BLOB_BYTES:
        raise ValueError(f"{field_name} is too large (max {_MAX_BLOB_BYTES} bytes serialized)")
    return value


class PreferencesResponse(BaseModel):
    user_id: uuid.UUID
    saved_filters: dict
    page_sizes: dict
    extras: dict
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PreferencesReplaceRequest(BaseModel):
    saved_filters: JsonbObject = Field(default_factory=dict)
    page_sizes: JsonbObject = Field(default_factory=dict)
    extras: JsonbObject = Field(default_factory=dict)

    @field_validator("page_sizes")
    @classmethod
    def _check_page_sizes(cls, value: dict) -> dict:
        return _validate_page_sizes(value)

    @field_validator("saved_filters", "extras")
    @classmethod
    def _check_blob(cls, value: dict, info: Any) -> dict:
        return _validate_blob(value, info.field_name)


class NotificationSwitches(BaseModel):
    channels: dict[ColumnText, bool] = Field(default_factory=dict)
    events: dict[ColumnText, bool] = Field(default_factory=dict)


class NotificationSwitchesPatch(BaseModel):
    changed: NotificationSwitches = Field(
        default_factory=NotificationSwitches, description="The switches this PATCH sets."
    )
    defaults: NotificationSwitches = Field(
        default_factory=NotificationSwitches,
        description="Stored for a switch that is neither stored nor in `changed`.",
    )


class PreferencesPatchRequest(BaseModel):
    saved_filters: JsonbObject | None = None
    page_sizes: JsonbObject | None = None
    extras: JsonbObject | None = None
    saved_filter_fields: dict[str, Annotated[list[str], Field(min_length=1)]] | None = Field(
        default=None,
        description=(
            "For a page named here, the only fields of its saved_filters object this "
            "PATCH changes: a named field the object holds is stored, a named field it "
            "lacks is removed, and every other stored field stays. A page not named here "
            "has its stored object replaced whole."
        ),
    )
    notification_switches: NotificationSwitchesPatch | None = Field(
        default=None,
        description=(
            "Merged switch by switch into the stored extras.notifications, which `extras` "
            "can only replace whole: every stored switch not in `changed` stays."
        ),
    )

    @field_validator("page_sizes")
    @classmethod
    def _check_page_sizes(cls, value: dict | None) -> dict | None:
        return _validate_page_sizes(value)

    @field_validator("saved_filters", "extras")
    @classmethod
    def _check_blob(cls, value: dict | None, info: Any) -> dict | None:
        return _validate_blob(value, info.field_name)

    @field_validator("saved_filter_fields")
    @classmethod
    def _check_named_pages(
        cls, value: dict[str, list[str]] | None, info: ValidationInfo
    ) -> dict[str, list[str]] | None:
        # A saved_filters that was refused has its own item and is not in info.data.
        if value and "saved_filters" in info.data:
            pages = info.data["saved_filters"] or {}
            if not all(isinstance(pages.get(page), dict) for page in value):
                raise ValueError("every page named must hold an object in saved_filters")
        return value
