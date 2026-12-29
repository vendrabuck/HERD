import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationInfo, field_validator

from app.models.driver_package import NAME_MAX_LENGTH
from app.schemas.column_bounds import ColumnText, filled_string
from app.schemas.explicit_null import refuse_explicit_null

# Written to driver_packages.name, which PostgreSQL holds to its width (INV-DRV-25).
DriverName = filled_string(NAME_MAX_LENGTH)


class DriverPackageInfo(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    connection_type: str
    filename: str
    size_bytes: int
    sha256: str
    uploaded_by: str
    supports_dry_run: bool = False
    supports_vrf: bool = False
    created_at: datetime
    updated_at: datetime
    modified_by: uuid.UUID | None = None

    model_config = {"from_attributes": True}


class DriverUpdate(BaseModel):
    name: DriverName | None = None
    description: ColumnText | None = None
    connection_type: str | None = None

    @field_validator("name", "connection_type", mode="before")
    @classmethod
    def _refuse_explicit_null(cls, v: Any, info: ValidationInfo) -> Any:
        # NOT NULL columns (issue #1654): a null here used to answer 200 and
        # change nothing; it is refused instead. A null description clears it.
        return refuse_explicit_null(v, info)


class PaginatedDriverResponse(BaseModel):
    items: list[DriverPackageInfo]
    total: int
    skip: int
    limit: int
