import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from herd_common.column_text import ColumnText, column_text
from herd_common.json_depth import answer_stored_object
from herd_common.reservation_window import (
    UTC_RANGE_TEXT,  # noqa: F401  (re-exported: the router's list filters read it here)
    check_duration,
    check_start_bounds,
    start_ahead_text,  # noqa: F401  (re-exported: the start-ahead tests read it here)
    window_instant,
)
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.config import settings
from app.models.reservation import (
    LONG_RUNNING_NOTE_MAX_LENGTH,
    ProvisionFailure,
    ReservationStatus,
    TopologyType,
)

logger = logging.getLogger(__name__)


def answer_stored_suggestion(suggestion: Any, reservation_id: uuid.UUID) -> tuple[Any, bool]:
    """What an answer of a reservation holds for its stored `purpose_suggestion`, and
    whether it left keys out (RES-PURPOSE-17, issue #1904): `answer_stored_object`,
    which answers a suggestion nested deeper than JSON_OBJECT_MAX_DEPTH levels without
    the top-level keys that make it so and logs one warning naming the reservation by
    id. No route stores such a suggestion (RES-PURPOSE-7 bounds it at 32 levels, below
    the read bound, and migration 0019 reset the deeper ones), so only a row written
    outside both can be one; past 255 levels no response could serialize it. The
    stored value is not changed."""
    return answer_stored_object(
        suggestion,
        logger=logger,
        row=f"Reservation {reservation_id} has a stored purpose_suggestion",
        extra={"action": "purpose_suggestion_withheld", "reservation_id": str(reservation_id)},
    )


def _naive_as_utc(dt: datetime) -> datetime:
    """Treat a naive datetime as UTC; leave an aware one as-is.

    SQLite (test backend) drops tzinfo and Postgres preserves it, so a stored
    datetime reads back either naive or aware. check_max_duration normalizes its
    arguments with this so a caller that passes a stored value compares correctly on
    both backends; request datetimes never need it, since the schemas convert them
    to aware UTC instants (request_utc_instant).
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def request_utc_instant(value: datetime, field: str) -> datetime:
    """A request body's datetime as the aware UTC instant it names, or a field error.

    The one conversion for body datetimes (create's start_time and end_time, PATCH's
    end_time): an offset is converted, a naive value is taken as UTC (never the
    host's zone), so nothing after the schema sees a naive value. A value with no UTC
    equivalent raises a value_error located at `field`, worded as the list filters'
    422, never an OverflowError that would surface as a 500. The conversion and the
    sentence are `herd_common.reservation_window.window_instant`'s, which
    ai-orchestrator's window check calls too (issue #2223).
    """
    try:
        return window_instant(value, field)
    except ValueError as exc:
        raise PydanticCustomError("value_error", str(exc)) from None


def check_max_duration(start: datetime, end: datetime) -> None:
    """Refuse a window longer than RESERVATION_MAX_DURATION_SECONDS (0 disables the cap).

    Reservations' ONE entry to the duration cap (issue #995): create's schema
    validator, the PATCH path in update_reservation, and POST /availability's body
    (issue #1939) all call it, so they cannot drift. The check itself is
    `herd_common.reservation_window.check_duration`, which ai-orchestrator's window
    check calls too (issues #1948, #2223). A window of exactly the cap passes; one
    second more fails.
    Naive datetimes are treated as UTC (SQLite drops tzinfo on read).
    """
    check_duration(
        _naive_as_utc(start),
        _naive_as_utc(end),
        max_duration_seconds=settings.reservation_max_duration_seconds,
    )


def _dedupe_preserve_order(values: list[uuid.UUID]) -> list[uuid.UUID]:
    """Drop duplicate device ids, keeping first-seen order.

    The reservation_devices join table has a unique (reservation_id, device_id)
    constraint, so a request listing the same device twice would otherwise raise
    an integrity error on flush. Order is not part of the API contract.
    """
    seen: set[uuid.UUID] = set()
    result: list[uuid.UUID] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


class DynamicRequestSpec(BaseModel):
    """One requested dynamic instance (ADR 0004, issue #32).

    Listing the same template_id N times requests N instances of it; there is
    deliberately no dedupe.
    """

    template_id: uuid.UUID


class ReservationCreate(BaseModel):
    device_ids: list[uuid.UUID] = Field(max_length=200)
    topology_id: uuid.UUID | None = None
    topology_revision: int | None = Field(
        default=None,
        ge=0,
        le=2_147_483_647,
        description=(
            "The revision of the topology as the caller read it. The booking is made only "
            "while the stored topology still holds this revision; otherwise 409 "
            "topology_changed with the current revision, or 409 topology_gone for a "
            "topology that was deleted, and nothing is booked. Without it the topology is "
            "booked as it is stored when the booking arrives."
        ),
    )
    purpose: ColumnText | None = Field(default=None, max_length=2000)
    start_time: datetime
    end_time: datetime
    # Dynamic instance requests (ADR 0004). Each entry materializes one
    # hypervisor-backed instance; a reservation carrying any of these books
    # through PENDING_PROVISION and activates only on the provision-result
    # callback. Instances are hypervisor-bound, so the cap is deliberately
    # tighter than the 200-device cap.
    dynamic_requests: list[DynamicRequestSpec] = Field(default_factory=list, max_length=50)
    # Lab purpose classification (issue #646 phase 1). Validated against the
    # configured taxonomy in the service layer (app.services.purpose_service),
    # not here: a schema-level field_validator raising ValueError would wrap
    # the pinned "Unknown purpose_category; allowed: ..." message in
    # pydantic's request-validation envelope instead of returning it verbatim.
    purpose_category: str | None = None

    @field_validator("device_ids")
    @classmethod
    def dedupe_device_ids(cls, v: list[uuid.UUID]) -> list[uuid.UUID]:
        # device_ids may be empty for a dynamic-only booking (ADR 0004, issue
        # #274); the device-or-dynamic requirement is enforced cross-field in
        # require_device_or_dynamic below. This validator only dedupes.
        return _dedupe_preserve_order(v)

    @field_validator("start_time", "end_time")
    @classmethod
    def as_utc_instant(cls, v: datetime, info: Any) -> datetime:
        """Convert each time to the UTC instant it names, once, at the boundary.

        Declared before end_after_start, so that check, validate_window, the create
        path's "starts now" decision, the conflict check, the stored row, and the
        events all see the instant whatever offset the client wrote, or none
        (RES-CREATE-20).
        """
        return request_utc_instant(v, info.field_name)

    @field_validator("end_time")
    @classmethod
    def end_after_start(cls, v: datetime, info: Any) -> datetime:
        start = info.data.get("start_time")
        if start and v <= start:
            raise ValueError("end_time must be after start_time")
        return v

    @model_validator(mode="after")
    def require_device_or_dynamic(self) -> "ReservationCreate":
        """Reject a booking that reserves nothing at all.

        device_ids may be empty only when the booking carries at least one
        dynamic request (ADR 0004, issue #274): a dynamic-only lab needs no
        pre-existing physical device. A request with neither is meaningless and
        is rejected here rather than deeper in the service, where an empty
        device fetch would otherwise derive no topology_type.
        """
        if not self.device_ids and not self.dynamic_requests:
            raise ValueError("A reservation must include at least one device or dynamic request")
        return self

    @model_validator(mode="after")
    def revision_is_of_a_topology(self) -> "ReservationCreate":
        """A revision with no topology would be compared with nothing (RES-TOPO-7)."""
        if self.topology_revision is not None and self.topology_id is None:
            raise ValueError("topology_revision needs the topology_id it is the revision of")
        return self

    @model_validator(mode="after")
    def validate_window(self) -> "ReservationCreate":
        """Reject a start_time too far in the past or the future, and an over-long window.

        The start grace tolerates clock skew and "start now"; only a start
        older than now minus the grace is rejected. A start later than now plus
        RESERVATION_MAX_START_AHEAD_SECONDS is rejected (issue #1556): exactly
        the bound passes, one microsecond more fails, and 0 disables it. Both
        checks read the one `now` below, in
        `herd_common.reservation_window.check_start_bounds`, which ai-orchestrator's
        window check calls too (issues #1948, #2223). The duration cap guards against
        runaway or typo'd windows; 0 disables it. Both times are already aware
        UTC instants (as_utc_instant).
        """
        now = datetime.now(timezone.utc)
        start = self.start_time
        check_start_bounds(
            start,
            now,
            grace_seconds=settings.reservation_start_grace_seconds,
            max_start_ahead_seconds=settings.reservation_max_start_ahead_seconds,
        )
        check_max_duration(start, self.end_time)
        return self


class ReservationUpdate(BaseModel):
    end_time: datetime | None = None
    purpose: ColumnText | None = Field(default=None, max_length=2000)
    device_ids: list[uuid.UUID] | None = Field(default=None, max_length=200)

    @field_validator("end_time")
    @classmethod
    def end_time_as_utc_instant(cls, v: datetime | None) -> datetime | None:
        """Convert a new end time to the UTC instant it names, once, at the boundary.

        update_reservation compares this value with the stored start, the stored
        end, and now, conflict-checks the span it adds, and stores it, so each of
        those sees the instant whatever offset the client wrote (RES-PATCH-3). A
        value with no UTC equivalent is a 422 with the list filters' wording.
        """
        if v is None:
            return None
        return request_utc_instant(v, "end_time")

    @field_validator("device_ids")
    @classmethod
    def device_ids_not_empty(cls, v: list[uuid.UUID] | None) -> list[uuid.UUID] | None:
        if v is None:
            return None
        if len(v) == 0:
            raise ValueError("device_ids cannot be empty")
        return _dedupe_preserve_order(v)


class AvailabilityRequest(BaseModel):
    """Body of POST /availability (issue #1939): may these devices be booked over the
    half-open window [start_time, end_time)?

    device_ids takes 1 to 200 ids, create's bound, and is deduped in order. Both
    times are converted to the UTC instant they name, a naive value taken as UTC, as
    on create (RES-CREATE-20). exclude_reservation_id names a reservation whose own
    windows do not count, the one an edit would change; it must be the caller's own,
    or any for an admin.
    """

    device_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    start_time: datetime
    end_time: datetime
    exclude_reservation_id: uuid.UUID | None = None

    @field_validator("device_ids")
    @classmethod
    def dedupe_device_ids(cls, v: list[uuid.UUID]) -> list[uuid.UUID]:
        return _dedupe_preserve_order(v)

    @field_validator("start_time", "end_time")
    @classmethod
    def as_utc_instant(cls, v: datetime, info: Any) -> datetime:
        return request_utc_instant(v, info.field_name)

    @field_validator("end_time")
    @classmethod
    def end_after_start(cls, v: datetime, info: Any) -> datetime:
        start = info.data.get("start_time")
        if start and v <= start:
            raise ValueError("end_time must be after start_time")
        return v

    @model_validator(mode="after")
    def window_within_the_duration_cap(self) -> "AvailabilityRequest":
        """Refuse a window longer than RESERVATION_MAX_DURATION_SECONDS with create's
        sentence (issue #1939). The cap bounds the cost of the read behind the answer,
        which reaches that far past each side of the window. It does not bound every
        window a booking is judged over: a PATCH that only adds a device judges the
        reservation's remaining window without the cap, so a client previewing that
        edit of a reservation booked under a larger cap gets this 422 where the PATCH
        itself would be answered."""
        check_max_duration(self.start_time, self.end_time)
        return self


class BusyRun(BaseModel):
    """One span a device is held: overlapping or back-to-back holding windows joined,
    unclipped by the requested window. Windows are read up to the duration cap past
    each side of the requested window (RES-CONFLICT-7), so a first run whose
    start_time is that far or farther before the window may have begun earlier."""

    start_time: datetime
    end_time: datetime


class BusyRunWithHolders(BusyRun):
    """A BusyRun as an admin sees it: with the ids of the reservations that hold it."""

    reservation_ids: list[uuid.UUID]


class DeviceAvailability(BaseModel):
    """One device of an availability answer (issue #1939).

    free is false exactly when a booking's time-conflict check would refuse this
    device over the window; that is not a booking's only check (a start-now booking
    of a device that is not AVAILABLE is refused before it), so free promises nothing
    about the others. free_at is the end of its last run when it is busy (it may be
    after the window's end), else null. free_at_is_lower_bound is true when that run
    reaches the end of what was read, so the device may or may not stay held past
    free_at; when it is false, free_at is exact. A read with no end (the duration cap
    disabled or too large, or the window's end within the cap of the largest datetime)
    never sets it, and a free device never has it. A non-exclusive device is always
    free.
    """

    device_id: uuid.UUID
    exclusive: bool
    free: bool
    free_at: datetime | None
    free_at_is_lower_bound: bool
    busy: list[BusyRun]


class DeviceAvailabilityWithHolders(DeviceAvailability):
    busy: list[BusyRunWithHolders]


class AvailabilityResponse(BaseModel):
    """Body of POST /availability for a non-admin: no holder of another booking is
    named (no reservation id, user, owner name, or purpose)."""

    start_time: datetime
    end_time: datetime
    devices: list[DeviceAvailability]


class AvailabilityResponseWithHolders(AvailabilityResponse):
    """Body of POST /availability for an admin: every run names its reservations."""

    devices: list[DeviceAvailabilityWithHolders]


class ConflictingDevice(BaseModel):
    """One entry of a window-conflict 409's `conflicts` list (issue #1939): the refused
    device, when it is free again, and the runs that hold it. free_at is exact when
    free_at_is_lower_bound is false; when it is true the last run reaches the end of
    what was read and the device may stay held past free_at. No holder identity, for
    any caller."""

    device_id: uuid.UUID
    free_at: datetime
    free_at_is_lower_bound: bool
    busy: list[BusyRun]


class ConflictingDeviceWithoutTimes(BaseModel):
    """The entry of a refused device that is given no booked times (RES-CONFLICT-6): its id
    alone."""

    device_id: uuid.UUID


class PurposeCategoryUpdate(BaseModel):
    """Body of PATCH /{reservation_id}/purpose-category (issue #646 phase 1).

    A null purpose_category clears the classification (and its set_by/set_at)
    rather than being rejected; taxonomy membership is validated in the
    service layer, not here, for the same pinned-detail-wording reason
    ReservationCreate.purpose_category is unvalidated at the schema level.
    """

    purpose_category: str | None = None


class LongRunningDeclaration(BaseModel):
    """Body of PUT /{reservation_id}/long-running (issue #1943, RES-LONGRUN-3).

    `note` is the holder's optional note, at most LONG_RUNNING_NOTE_MAX_LENGTH
    characters (one more is the 422 `string_too_long`) and holding no NUL (the 422
    `text_holds_nul`); null or absent clears the note and keeps the declaration. The
    service stores an empty or whitespace-only note as null and any other note as
    given, never trimmed.
    """

    note: column_text(LONG_RUNNING_NOTE_MAX_LENGTH) | None = None


class PurposeCategoriesResponse(BaseModel):
    """Body of GET /purpose-categories: the configured taxonomy, in order."""

    categories: list[str]


class PurposeReviewItem(BaseModel):
    """One row of GET /admin/purpose-review (issue #646 phase 2, ADR 0013 point 10).

    purpose_suggestion is the orchestrator's classify-purpose response stored
    verbatim, answered by RES-PURPOSE-17's depth rule. device_count is
    len(device_ids), not the ids themselves: the review page groups by category and
    shows scale, not device identity.
    Built by hand in the router (not model_validate), since reservation_id
    and device_count do not map onto Reservation attribute names.
    """

    reservation_id: uuid.UUID
    user_id: uuid.UUID
    purpose: str | None
    start_time: datetime
    end_time: datetime
    status: ReservationStatus
    purpose_category: str | None
    purpose_suggestion: dict[str, Any]
    # True when the stored suggestion nests deeper than JSON_OBJECT_MAX_DEPTH levels
    # and `purpose_suggestion` leaves out the top-level keys that make it so
    # (RES-PURPOSE-17): the answer is then not the whole stored value.
    purpose_suggestion_withheld: bool = False
    purpose_suggested_at: datetime | None
    device_count: int

    @model_validator(mode="after")
    def withhold_too_deep_suggestion(self) -> "PurposeReviewItem":
        """Read the stored suggestion through `answer_stored_suggestion`
        (RES-PURPOSE-17), once per answer, when the router builds the item from the
        row. Validating the item, or a dump of it, once more sees the answered value,
        so it keeps a flag already true and logs nothing."""
        answered, withheld = answer_stored_suggestion(self.purpose_suggestion, self.reservation_id)
        if withheld:
            self.purpose_suggestion = answered
            self.purpose_suggestion_withheld = True
        return self


class PurposeReviewListResponse(BaseModel):
    """Body of GET /admin/purpose-review, matching this service's other paginated shapes."""

    items: list[PurposeReviewItem]
    total: int
    skip: int
    limit: int


class PurposeReviewAcceptBody(BaseModel):
    """Body of POST /admin/purpose-review/{id}/accept.

    A null purpose_category accepts the suggestion's own top_category; a
    non-null value is validated against the configured taxonomy in the
    service layer (the same pinned-wording reason PurposeCategoryUpdate is
    unvalidated here), letting an admin pick a category other than the AI's
    top pick from the same distribution.
    """

    purpose_category: str | None = None


class PurposeBackfillResponse(BaseModel):
    """Body of POST /admin/purpose/backfill."""

    marked: int


class PurposeClassifyTriggerResponse(BaseModel):
    """Body of POST /admin/purpose-review/{id}/classify (issue #808).

    outcome is the reconciler's outcome vocabulary as
    app.services.purpose_service.outcome_for_classify_now answers it: "ok", "timeout",
    "transient", "failed", "unusable", or "forbidden". A non-"ok" outcome still answers
    200: the request itself succeeded, the classification attempt did not,
    and outcome says why. purpose_suggestion is the stored suggestion after
    this call (only "ok" ever sets one) or null.
    """

    reservation_id: uuid.UUID
    outcome: str
    purpose_suggestion: dict[str, Any] | None = None


class DynamicRequestResponse(BaseModel):
    """A booked dynamic instance request; `id` is the execution-side request_id."""

    id: uuid.UUID
    template_id: uuid.UUID

    model_config = {"from_attributes": True}


class ReservationActivitySummary(BaseModel):
    """The figures `GET /` puts on each item it lists (issue #1946, RES-ACTIVITY-11):
    reserved and active device-hours through HERD, computed by RES-ACTIVITY-7's one
    definition, so they equal `GET /{id}/activity`'s. `measured` false means both are
    0. No field names a user or ranks anything."""

    since: datetime | None
    measured: bool
    reserved_device_hours: int
    active_device_hours: int
    scope: str


class WiringRefusalPort(BaseModel):
    """One port cabling named as claimed by another booking, on a device of this
    reservation (RES-FORK-21)."""

    device_id: str
    port: str


class WiringRefusal(BaseModel):
    """Why an ACTIVE reservation has no wiring: cabling's last refusal of its fork
    create (RES-FORK-21). `ports` names only conflicts on the reservation's own
    devices; every other conflict is only counted in `other_ports`. `retrying` is
    true when the sweep asks cabling again each tick (a port claim)."""

    reason: Literal["port_claimed", "device_not_in_reservation", "topology_gone", "other"]
    retrying: bool
    ports: list[WiringRefusalPort]
    other_ports: int
    refused_at: datetime


class Provisioning(BaseModel):
    """How far the instances of a reservation with dynamic requests are (RES-PROGRESS-6).

    `waiting`: execution has not taken the request up. `making`: it is at work on it.
    `retrying`: a try failed and another follows. `finishing`: every instance is made and
    the reservation is about to start. `stopped`: execution does no more for it, and the
    reservation fails unless a result arrives. `failed`: it has failed, for `failure`.
    """

    state: Literal["waiting", "making", "retrying", "finishing", "stopped", "failed"]
    made: int
    wanted: int
    failure: ProvisionFailure | None = None


class ReservationResponse(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    owner_name: str = ""
    # Reconstructed from the reservation_devices join table via an association
    # proxy; the validator coerces defensively in case strings reach it.
    device_ids: list[uuid.UUID]
    topology_id: uuid.UUID | None
    topology_type: TopologyType
    purpose: str | None
    start_time: datetime
    end_time: datetime
    status: ReservationStatus
    # When the reservation entered its terminal status (issue #1938, RES-STATUS-4):
    # null while it is live, and on a row that ended before migration 0023 with no
    # purpose marker to fill it from.
    ended_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    modified_by: uuid.UUID | None = None
    # Non-null only when an admin cancelled a reservation they do not own (#340).
    cancelled_by: uuid.UUID | None = None
    dynamic_requests: list[DynamicRequestResponse] = []
    # Lab purpose classification (issue #646 phase 1). purpose_category_set_by
    # is deliberately not exposed here; the response carries only the value and
    # when it was set.
    purpose_category: str | None = None
    purpose_category_set_at: datetime | None = None
    # AI purpose suggestion (issue #646 phase 2, ADR 0013 points 8-9): the
    # orchestrator's classify-purpose response stored verbatim, or null before
    # the background classifier (or an admin backfill) has run. Internal
    # review state, not exposed on the v1 facade: it is not confirmed until an
    # admin accepts it into purpose_category above.
    purpose_suggestion: dict[str, Any] | None = None
    # True when the stored suggestion nests deeper than JSON_OBJECT_MAX_DEPTH levels
    # and `purpose_suggestion` leaves out the top-level keys that make it so
    # (RES-PURPOSE-17). False for every other reservation.
    purpose_suggestion_withheld: bool = False
    purpose_suggested_at: datetime | None = None
    purpose_suggestion_dismissed_at: datetime | None = None
    # The holder's long-running test declaration (issue #1943, RES-LONGRUN-6): when
    # it was first declared and the holder's note, both null when not declared.
    # Carried wherever a reservation is answered, as `purpose` is.
    long_running_declared_at: datetime | None = None
    long_running_note: str | None = None
    # Reserved and active device-hours (issue #1946, RES-ACTIVITY-11): filled only by
    # GET /, for every item it lists; null on every other route, the calendar included.
    activity: ReservationActivitySummary | None = None
    # Cabling's last refusal of the fork create, the reason the reservation has no
    # wiring (RES-FORK-21): read from the row's `wiring_refusal` property, null unless
    # ACTIVE. The owner's and an admin's alone: a route that answers another user's
    # reservation sets it to null (the calendar, `_withhold_from_other_users`).
    wiring_refusal: WiringRefusal | None = None
    # How many of the reservation's instances are made and, once it failed, why
    # (issue #2584, RES-PROGRESS-6): null for a reservation without dynamic requests and
    # outside PENDING_PROVISION and FAILED. The owner's and an admin's alone.
    provisioning: Provisioning | None = None
    # The name each device had when it joined the reservation, by device id (issue
    # #2150, RES-VIEW-10): filled only once the reservation has ended, since a device it
    # held may be deleted by then, and only for a device whose name is known. The
    # owner's and an admin's alone, as `wiring_refusal` is.
    device_names: dict[uuid.UUID, str] = {}
    # When each device joined the reservation, by device id (issue #2320, RES-VIEW-11):
    # filled only while it is ACTIVE. Live edit reads it to tell a device taken off the
    # canvas from one added since the canvas was saved. The owner's and an admin's alone.
    device_added_at: dict[uuid.UUID, datetime] = {}

    model_config = {"from_attributes": True}

    @model_validator(mode="after")
    def withhold_too_deep_suggestion(self) -> "ReservationResponse":
        """Every reservation this service answers (the detail, both lists, the
        calendar, a create, a PATCH, a release, the category PATCH, and an accept or
        dismiss) reads its stored suggestion through `answer_stored_suggestion`
        (RES-PURPOSE-17), once per answer, when the model is built from the row: by
        FastAPI from the row a route returns, or by `PaginatedReservationResponse`
        from the rows of a page. Validating an answer, or a dump of one, once more
        sees the answered value, so it keeps a flag already true and logs nothing."""
        answered, withheld = answer_stored_suggestion(self.purpose_suggestion, self.id)
        if withheld:
            self.purpose_suggestion = answered
            self.purpose_suggestion_withheld = True
        return self

    @field_validator("device_ids", mode="before")
    @classmethod
    def coerce_device_ids(cls, v: Any) -> list[uuid.UUID]:
        if isinstance(v, list):
            return [uuid.UUID(str(item)) for item in v]
        return v


class OwnsActiveResponse(BaseModel):
    """Yes/no whether a user owns a currently-active reservation containing a device.

    Used by inventory's widened ACL helper so a reservation owner with no
    explicit `manage` grant on a device can still author and schedule
    configs against devices in their own active reservation (the iter-2
    precedent extended to write paths).
    """

    owns_active: bool


class HeldDevicesResponse(BaseModel):
    """The devices a user's live reservations hold (issue #1030).

    Body of the internal `GET /internal/held-devices`: every device id of the
    user's PENDING_PROVISION and ACTIVE reservations, deduplicated. Inventory
    reads it to grant a non-admin owner visibility of their own instance device.
    """

    device_ids: list[uuid.UUID]


class ReservationInternalStatus(BaseModel):
    """Minimal status payload for service-to-service callers (apply scheduler, etc.).

    Returns only what a background gate needs: status enum value, an `is_active`
    boolean that combines status with the time window, and the window itself.
    No PII; no device list.

    `purpose_classification_pending` is true while the end-of-reservation
    purpose classification is owed and the purpose sweep will still try it
    (purpose_classify_requested_at set, purpose_suggestion null, and
    purpose_classify_attempts below purpose_classify_max_attempts, issue #1067).
    The AI orchestrator's idle-conversation sweeper reads it so it keeps a
    transcript the classifier has yet to read (issue #1039).
    """

    id: uuid.UUID
    status: ReservationStatus
    is_active: bool
    start_time: datetime
    end_time: datetime
    purpose_classification_pending: bool

    model_config = {"from_attributes": True}


class ProvisionResultRequest(BaseModel):
    """Body of the execution service's provision-result callback (ADR 0004).

    device_ids are the inventory devices the dynamic instances materialized as;
    on success they are attached to the reservation before it activates. They are
    parsed as UUIDs (issue #1552): a malformed id is a 422 before anything runs, and
    every spelling of one id arrives as the same value, so the attach compares ids,
    never their spelling.
    """

    succeeded: bool
    device_ids: list[uuid.UUID] = Field(default_factory=list)
    error: str | None = None


class ProvisionResultResponse(BaseModel):
    """Outcome of a provision-result post.

    applied=False means the callback was a no-op: the reservation had already
    left PENDING_PROVISION (duplicate callback, timeout backstop, or a user
    cancel won the race) and was not re-transitioned.
    """

    reservation_id: uuid.UUID
    status: ReservationStatus
    applied: bool


class PaginatedReservationResponse(BaseModel):
    items: list[ReservationResponse]
    total: int
    skip: int
    limit: int


class UserBucket(BaseModel):
    user_id: uuid.UUID
    owner_name: str
    reservation_count: int
    hours: float


class DeviceBucket(BaseModel):
    """One device's row of the report's by_device breakdown.

    reservation_count and hours are INCLUSIVE as of issue #646 phase 3 (ADR
    0013): they cover the device's own reservations plus every reservation
    whose fork wiring merely passed through it (transit gear, e.g. a switch on
    a path). transit_reservations/transit_hours report the transit share
    alone; a purely reserved device (no transit) has both at 0. Both fields
    default to 0 so a client reading a report built with
    include_transit=False, or served by a backend that predates phase 3,
    still parses.
    """

    device_id: uuid.UUID
    reservation_count: int
    hours: float
    transit_reservations: int = 0
    transit_hours: float = 0.0
    # Inventory's current name, else the one the reservations kept (OPS-REPORT-25);
    # empty when neither is known.
    device_name: str = ""


class TopologyTypeBucket(BaseModel):
    topology_type: TopologyType
    reservation_count: int
    hours: float


class DayBucket(BaseModel):
    day: str  # ISO date, e.g. "2026-04-15"
    reservation_count: int
    hours: float


class GroupBucket(BaseModel):
    group_id: uuid.UUID | None  # None for users not in any group
    group_name: str
    reservation_count: int
    hours: float


class PurposeBucket(BaseModel):
    """One row of the report's by_purpose breakdown (issue #646 phase 1).

    purpose_category is the literal string "unclassified" for reservations
    with a null purpose_category, never a null value, so a client can group
    on the field without a null-handling special case.
    """

    purpose_category: str
    reservations: int
    device_hours: float


class UserPurposeBucket(BaseModel):
    """One (user, purpose_category) row of the report's by_user_purpose breakdown."""

    user_id: uuid.UUID
    purpose_category: str
    reservations: int
    device_hours: float
    owner_name: str = ""


class DevicePurposeBucket(BaseModel):
    """One (device, purpose_category) row of the report's by_device_purpose breakdown.

    reservations and device_hours are INCLUSIVE as of issue #646 phase 3 (ADR
    0013): a transit device (one that was never reserved in this row's
    reservations, only on a fork wiring path) inherits the reservation's
    confirmed category (or the literal "unclassified") exactly as a reserved
    device does, and is folded into these totals. transit_reservations/
    transit_device_hours report the transit share alone; both default to 0 so
    a report built with include_transit=False, or served by a backend that
    predates phase 3, still parses.
    """

    device_id: uuid.UUID
    purpose_category: str
    reservations: int
    device_hours: float
    transit_reservations: int = 0
    transit_device_hours: float = 0.0
    # As DeviceBucket.device_name.
    device_name: str = ""


class FleetDeviceBucket(BaseModel):
    device_id: uuid.UUID
    name: str
    # Inventory's current DeviceStatus (AVAILABLE/RESERVED/OFFLINE/MAINTENANCE),
    # carried as a plain string: the enum is owned by the inventory service and
    # reservations must not import another service's model.
    status: str
    reservation_count: int
    hours: float
    utilization_pct: float


class FleetSection(BaseModel):
    device_count: int
    idle_device_count: int
    window_hours: float
    total_reserved_hours: float
    utilization_pct: float
    devices: list[FleetDeviceBucket]


class ActivityReportRow(BaseModel):
    """One user, group, or device of the report's activity section (issue #1946,
    OPS-REPORT-18 to OPS-REPORT-21). Each figure is a sum over the row's reservations,
    never an average of ratios: `reserved_device_hours` R, `active_device_hours` A,
    `declared_long_running_device_hours` (the R of those with a declared long-running
    test), and `cancelled_device_hours` (shown as "Of which cancelled": the part of R
    that belongs to CANCELLED reservations, each counted up to the earlier of its
    booked end and its recorded cancel, possibly held without ever being activated;
    a part of R, never to be added to it). `id` is null only for the `Ungrouped`
    group."""

    id: uuid.UUID | None
    name: str
    active_device_hours: int
    reserved_device_hours: int
    declared_long_running_device_hours: int
    cancelled_device_hours: int


class ActivityReportSection(BaseModel):
    """The report's activity section: since when the ledger counts, the fixed scope
    sentence, and the rows by user, group, and device, each list in display-name order
    (code point order, then id), never by a figure (OPS-REPORT-21)."""

    since: datetime | None
    scope: str
    by_user: list[ActivityReportRow] = []
    by_group: list[ActivityReportRow] = []
    by_device: list[ActivityReportRow] = []


class UtilizationReport(BaseModel):
    window_start: datetime
    window_end: datetime
    total_hours: float
    total_reservations: int
    by_user: list[UserBucket]
    by_device: list[DeviceBucket]
    by_topology_type: list[TopologyTypeBucket] = []
    by_day: list[DayBucket] = []
    by_group: list[GroupBucket] = []
    # The runs created in the window that HERD's own health polls and device checks
    # did not start, and the health polls' own runs (OPS-REPORT-12); each None when
    # execution could not answer.
    execution_run_count: int | None = None
    health_poll_run_count: int | None = None
    # None when the inventory service could not be reached; the rest of the
    # report is still served (same degrade contract as execution_run_count).
    fleet: FleetSection | None = None
    # Lab purpose classification breakdowns (issue #646 phase 1). Honor the
    # same status_filter as by_user/by_device/by_topology_type/by_day.
    by_purpose: list[PurposeBucket] = []
    by_user_purpose: list[UserPurposeBucket] = []
    by_device_purpose: list[DevicePurposeBucket] = []
    # AI-suggested-but-unconfirmed rows (issue #646 phase 2, ADR 0013 point
    # 9): reservations with purpose_category still null but an AI suggestion
    # present (dismissed or not), keyed by the suggestion's top_category. A
    # row here is never also counted in by_purpose's "unclassified" bucket or
    # in any confirmed category total; once an admin (or the owner) confirms a
    # category, the row moves out of this list and into by_purpose under its
    # confirmed value, even if it still carries a suggestion.
    by_purpose_suggested: list[PurposeBucket] = []
    # Echoes the effective include_transit query param (issue #646 phase 3,
    # ADR 0013 D4): True means by_device/by_device_purpose are inclusive of
    # transit gear, False means the cabling call was skipped and their
    # transit_* fields are all zero (phase-1 semantics). Lets a consumer tell
    # which semantics a given report carries without re-reading the request.
    transit_included: bool = True
    # Reserved against active device-hours through HERD (issue #1946, OPS-REPORT-18).
    # Optional so a report built before the section existed still parses.
    activity: ActivityReportSection | None = None


class DeviceActivity(BaseModel):
    """One device of the reservation's current device set (RES-ACTIVITY-8): the hours
    of the measured window, the hours it was acted on through HERD, and the latest
    counted action in those hours."""

    device_id: uuid.UUID
    reserved_hours: int
    active_hours: int
    last_activity_at: datetime | None


class ReservationActivity(BaseModel):
    """`GET /{id}/activity` (issue #1944, RES-ACTIVITY-7, RES-ACTIVITY-8): reserved and
    active device-hours through HERD. No field names a user or ranks devices."""

    reservation_id: uuid.UUID
    # When the activity ledger began; null only without its start row.
    since: datetime | None
    measured: bool
    # The bounds of the measured window W; both null when `measured` is false.
    window_start: datetime | None
    window_end: datetime | None
    reserved_device_hours: int
    active_device_hours: int
    devices: list[DeviceActivity]
    long_running_declared_at: datetime | None
    long_running_note: str | None
    scope: str


class OwnerDeviceAccessResponse(BaseModel):
    """`GET /{id}/owner-device-access` (issue #2169, RES-PATCH-16): whether a device the
    caller adds to this reservation is judged for its owner (RES-PATCH-7), and against
    which device ids. `judged` false is answered alone, with no `device_ids`."""

    judged: bool
    device_ids: list[str] | None = None
