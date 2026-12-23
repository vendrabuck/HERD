import uuid
from datetime import datetime
from typing import Literal

from app.schemas._types import OptionalUUIDStr, UUIDStr, UUIDStrList
from herd_common.column_text import ColumnText
from pydantic import BaseModel, ConfigDict, Field

# BB-SHARE-1 to BB-SHARE-4 (ADR 0019 phase 1). Omitted, a create is `exclusive`.
Sharing = Literal["exclusive", "shared"]


class ConnectionCreate(BaseModel):
    device_a_id: uuid.UUID
    port_a: ColumnText = Field(min_length=1, max_length=255)
    device_b_id: uuid.UUID
    port_b: ColumnText = Field(min_length=1, max_length=255)
    # connection_type is bounded but not vocabulary-locked here; constraining it
    # to an enum is a separate behavior change (see #130).
    connection_type: ColumnText = Field(default="ethernet", max_length=50)
    notes: ColumnText | None = Field(default=None, max_length=2000)
    sharing: Sharing = "exclusive"


class ConnectionUpdate(BaseModel):
    """PATCH /connections/{id}. `sharing` changes the whole chain of the connection
    together (BB-SHARE-2, BB-SHARE-4). `connection_ids` names that chain as the caller
    confirmed it (the ids `GET /connections/{id}/sharing-chain` answers, in any order);
    a chain with other cables is refused with 409."""

    model_config = ConfigDict(extra="forbid")

    sharing: Sharing
    connection_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class ConnectionResponse(BaseModel):
    id: UUIDStr
    device_a_id: UUIDStr
    port_a: str
    device_b_id: UUIDStr
    port_b: str
    connection_type: str
    notes: str | None
    sharing: Sharing = "exclusive"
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


class ListedConnectionResponse(ConnectionResponse):
    """One cable of `GET /connections`, with the name of the device at each end
    (TOPO-CONN-15, issue #2154).

    A name is null when the caller may not have it (a device they may not read, unless the
    other end is a device under test they may read), when it could not be read, or when
    inventory has no such device; it is otherwise exactly as inventory holds it.
    `device_a_visible` and `device_b_visible` say whether the caller may read that device;
    beside its id and its port, nothing else about a device they may not read is answered.
    """

    device_a_name: str | None
    device_a_visible: bool
    device_b_name: str | None
    device_b_visible: bool


class PaginatedListedConnectionResponse(BaseModel):
    items: list[ListedConnectionResponse]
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


class SharingChainResponse(BaseModel):
    """GET /connections/{id}/sharing-chain: the cables a change to the connection's
    sharing would act on, and whether the chain may be made `shared`."""

    connection_ids: UUIDStrList
    end_device_ids: UUIDStrList
    shareable: bool
    refusal: dict | None = None


class ProtectedPortsEntry(BaseModel):
    device_id: UUIDStr
    ports: list[str]


class ProtectedPortsResponse(BaseModel):
    """GET /internal/protected-ports (BB-PROT-1, phase 1): per device asked for, in
    the order first asked, the ports that are an end of a `shared` connection."""

    devices: list[ProtectedPortsEntry]
