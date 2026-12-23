import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from herd_common.column_text import ColumnText, refuse_nul_deep
from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from pydantic_core import PydanticCustomError

# The closed v1 element vocabulary (ADR 0012 "Canvas shape"), mirrored from
# the frontend's NetworkElementType (frontend/src/types/topology.types.ts).
# Kept in sync by hand: the AI path is the only backend producer of this
# value, so a fifth element type needs a matching frontend/ADR change too.
NetworkElementType = Literal["vlan_segment", "subnet", "external_cloud", "patch_trunk"]


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=20000)


class ExtractedFile(BaseModel):
    filename: str
    text: str
    truncated: bool = False


class ProposedDevice(BaseModel):
    role: str
    template_name: str
    topology_type: str = "PHYSICAL"
    device: dict[str, Any] | None = None
    config: dict[str, Any] | None = None


class ProposedEdge(BaseModel):
    source_role: str
    target_role: str
    layer: str = "L2"


# A proposed network element (issue #632): role is a synthetic identifier the
# model invents, distinct from a device role but drawn from the same
# namespace (D1: roles are unique across devices AND elements). attrs is
# descriptive only in v1 (ADR 0012), so it is not validated beyond being a
# JSON object here; the tool schema allowlists its keys at the LLM boundary.
class ProposedElement(BaseModel):
    role: str
    element_type: NetworkElementType
    label: str
    attrs: dict[str, Any] = Field(default_factory=dict)


class GenerateWindow(BaseModel):
    """The half-open window [start_time, end_time) a generation planned for (issue
    #1948), both times the UTC instants the request named."""

    start_time: datetime
    end_time: datetime


class GenerateResponse(BaseModel):
    purpose: str
    devices: list[ProposedDevice]
    edges: list[ProposedEdge]
    # Additive and optional (D1): a device-only proposal from before this
    # field existed still validates unchanged.
    elements: list[ProposedElement] = Field(default_factory=list)
    notes: str = ""
    file_summaries: list[dict[str, Any]] = Field(default_factory=list)
    # The request's window, or null without one (AI-GEN-20). Always set by the
    # generator after validation; a model answer's own `window` key is dropped before
    # validation (generator.GENERATOR_OWNED_KEYS), so it can neither fail the proposal
    # nor decide the echo.
    window: GenerateWindow | None = None


# The type of one entry of a reservation create's `device_ids` (`ReservationCreate` in
# services/reservations/app/schemas/reservation.py), so a spelling is taken here exactly
# when the booking takes it: Python's own `uuid.UUID(text)` reads more of them.
# tests/unit/test_commit_booking_bounds_parity.py keeps the two types equal.
BOOKED_DEVICE_ID: TypeAdapter[uuid.UUID] = TypeAdapter(uuid.UUID)


def booked_device_id(value: str) -> str:
    """`value` as written when the booking would take it as a device id, or the booking's
    own refusal of it (issue #2223)."""
    try:
        BOOKED_DEVICE_ID.validate_python(value)
    except ValidationError as exc:
        [error] = exc.errors(include_input=False, include_url=False)
        raise PydanticCustomError(error["type"], error["msg"]) from None
    return value


class CommitDevice(BaseModel):
    role: str
    device_id: Annotated[str, AfterValidator(booked_device_id)]
    position: dict[str, float] | None = None
    # Forwarded to execution as a `configure` run's keyword arguments, which the
    # driver's transcript turns into lines in a text column: a NUL character in any
    # string or key is refused before anything is committed (AI-TEXT-1).
    config: Annotated[dict[str, Any], AfterValidator(refuse_nul_deep)] | None = None
    connection_type: str | None = None


class CommitEdge(BaseModel):
    source_role: str
    target_role: str
    layer: str = "L2"


# Mirrors ProposedElement for the accept/commit side of the flow (D1).
class CommitElement(BaseModel):
    role: str
    element_type: NetworkElementType
    label: str
    attrs: dict[str, Any] = Field(default_factory=dict)


def _aware(dt: datetime) -> datetime:
    """`dt` with a missing tzinfo taken as UTC; an aware value is left as it is.

    A comparison-only helper (CONVENTIONS: sites that only make a naive value aware
    before a comparison): it never converts, so it cannot overflow.
    """
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# Mirrors cabling's NAME_MAX_LENGTH (services/cabling/app/schemas/_types.py), the bound
# of the topology the commit creates, so a name accepted here is one cabling accepts.
TOPOLOGY_NAME_MAX_LENGTH = 100

# Mirrors the most `device_ids` a reservation create takes (`ReservationCreate` in
# services/reservations/app/schemas/reservation.py), counted as sent, a repeated device
# included, so a commit too large to book is refused before anything is written (issue
# #2041). tests/unit/test_commit_booking_bounds_parity.py keeps the two equal.
COMMIT_MAX_DEVICES = 200


class CommitRequest(BaseModel):
    topology_name: ColumnText = Field(..., min_length=1, max_length=TOPOLOGY_NAME_MAX_LENGTH)
    purpose: ColumnText | None = Field(default=None, max_length=500)
    start_time: datetime
    end_time: datetime
    devices: list[CommitDevice] = Field(max_length=COMMIT_MAX_DEVICES)
    edges: list[CommitEdge] = Field(default_factory=list)
    # Additive and optional (D1): existing device-only commit requests still
    # validate unchanged.
    elements: list[CommitElement] = Field(default_factory=list)
    apply_configs: bool = False

    @field_validator("end_time")
    @classmethod
    def end_after_start(cls, v: datetime, info: Any) -> datetime:
        """Compare the instants, a time with no offset taken as UTC.

        Only the comparison makes the values aware: the times are forwarded to
        reservations as written, and reservations converts them (RES-CREATE-20). The
        rest of what the booking asks of a window is `booking_window`'s, which
        `commit_proposal` calls first.
        Comparing the raw values raised TypeError, a 500, for a naive time paired
        with an aware one.
        """
        start = info.data.get("start_time")
        if start and _aware(v) <= _aware(start):
            raise ValueError("end_time must be after start_time")
        return v

    @field_validator("devices")
    @classmethod
    def devices_not_empty(cls, v: list[CommitDevice]) -> list[CommitDevice]:
        if not v:
            raise ValueError("At least one device is required")
        return v


class DeviceConfigResult(BaseModel):
    role: str
    device_id: str
    status: str
    error: str | None = None
    run_id: str | None = None


class CommitResponse(BaseModel):
    topology_id: str
    reservation_id: str
    config_results: list[DeviceConfigResult] = Field(default_factory=list)
