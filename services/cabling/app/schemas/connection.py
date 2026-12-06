import uuid
from datetime import datetime

from app.schemas._types import OptionalUUIDStr, UUIDStr, UUIDStrList
from herd_common.column_text import ColumnText
from pydantic import BaseModel, Field


class ConnectionCreate(BaseModel):
    device_a_id: uuid.UUID
    port_a: ColumnText = Field(min_length=1, max_length=255)
    device_b_id: uuid.UUID
    port_b: ColumnText = Field(min_length=1, max_length=255)
    # connection_type is bounded but not vocabulary-locked here; constraining it
    # to an enum is a separate behavior change (see #130).
    connection_type: ColumnText = Field(default="ethernet", max_length=50)
    notes: ColumnText | None = Field(default=None, max_length=2000)


class ConnectionResponse(BaseModel):
    id: UUIDStr
    device_a_id: UUIDStr
    port_a: str
    device_b_id: UUIDStr
    port_b: str
    connection_type: str
    notes: str | None
    created_by: str
    created_at: datetime
    modified_by: str | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class PaginatedConnectionResponse(BaseModel):
    items: list[ConnectionResponse]
    total: int
    skip: int
    limit: int


class ConnectionsByPortResponse(BaseModel):
    """GET /connections/internal/by-port result (issue #1023).

    `connection_count` is the true number of `Connection` rows naming the
    device port on either end (a loopback row counts once); `connection_ids`
    is a sorted sample capped at `CONNECTION_ID_SAMPLE_LIMIT`, so the count can
    exceed the list length. Zero and empty for a port no cable names, including
    a device or port name cabling has never seen.
    """

    connection_count: int = 0
    connection_ids: UUIDStrList = Field(default_factory=list)


class ConnectionBulkCreate(BaseModel):
    # The 200 cap mirrors inventory's BulkPortCreate.instances.
    items: list[ConnectionCreate] = Field(min_length=1, max_length=200)


class ConnectionBulkRowResult(BaseModel):
    index: int  # position in the submitted items list
    status: str  # "created" or "rejected"
    connection_id: OptionalUUIDStr
    error: str | None  # human-readable reason when rejected


class ConnectionBulkReport(BaseModel):
    created: int
    rejected: int
    rows: list[ConnectionBulkRowResult]
