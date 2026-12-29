import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from app.schemas.column_bounds import JsonObject, column_string, filled_string
from app.schemas.explicit_null import refuse_explicit_null

# Matches the ports.name column width (String(255), app/models/port.py).
PORT_NAME_MAX_LENGTH = 255
PortName = filled_string(PORT_NAME_MAX_LENGTH)


class PortCreate(BaseModel):
    name: PortName
    template_id: uuid.UUID
    field_data: JsonObject = {}


class BulkPortCreate(BaseModel):
    # The final port name is name_prefix + index, so cap the prefix below the
    # 255 column width to leave room for the suffix. A blank prefix is taken: the
    # index after it makes every name hold a character that is not white space.
    name_prefix: column_string(200, min_length=1)
    starting_index: int = Field(..., ge=0)
    instances: int = Field(..., ge=1, le=200)
    template_id: uuid.UUID
    field_data: JsonObject = {}

    @model_validator(mode="after")
    def _final_names_fit_column(self) -> "BulkPortCreate":
        # The prefix cap alone does not bound the suffix: starting_index has no
        # upper bound, so the LAST generated name (the longest) is checked
        # against the column width here, making an oversize request a 422
        # instead of a database error (issue #1022).
        last_name = f"{self.name_prefix}{self.starting_index + self.instances - 1}"
        if len(last_name) > PORT_NAME_MAX_LENGTH:
            raise ValueError(
                f"generated port names would exceed {PORT_NAME_MAX_LENGTH} characters; "
                "use a shorter name_prefix or a smaller starting_index"
            )
        return self


class PortUpdate(BaseModel):
    name: PortName | None = None
    field_data: JsonObject | None = None

    @field_validator("name", "field_data", mode="before")
    @classmethod
    def _refuse_explicit_null(cls, v: Any, info: ValidationInfo) -> Any:
        # Both are NOT NULL columns (issue #1654): a null name used to fail at
        # the commit as an unhandled error, and a null field_data stored a JSON
        # null the next read could not answer.
        return refuse_explicit_null(v, info)


class PortResponse(BaseModel):
    id: uuid.UUID
    name: str
    device_id: uuid.UUID
    template_id: uuid.UUID
    template_name: str | None = None
    template_icon: str | None = None
    exclusive: bool = True
    field_data: dict[str, Any]
    # True when the stored field_data nests deeper than JSON_OBJECT_MAX_DEPTH levels
    # and `field_data` leaves out the top-level keys that make it so (INV-PORT-12):
    # the answer is then not the whole stored value. False for every other row.
    field_data_withheld: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}
