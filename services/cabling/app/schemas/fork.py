import uuid
from datetime import datetime
from typing import Any

from app.models.fork import CREATED_BY_MAX_LENGTH
from app.schemas._types import OptionalUUIDStr, UUIDStr, UUIDStrList
from app.schemas.topology import InvalidEdge
from app.services.canvas_shape import CanvasData
from herd_common.column_text import column_text
from herd_common.fork_canvas_origin import CanvasOrigin
from herd_common.fork_device_set import MAX_DEVICE_SET_NUMBER
from herd_common.fork_write_order import WriteOrder
from pydantic import AwareDatetime, BaseModel, Field


class NamesDeviceSet(BaseModel):
    """Carries the number of the device set the call was made for (TOPO-ORDER-3). A caller
    from before the number sends none."""

    device_set_number: int | None = Field(default=None, ge=0, le=MAX_DEVICE_SET_NUMBER)


class DeviceSetTold(BaseModel):
    """Body for PUT /internal/forks/{reservation_id}/device-set: the number of the device
    set an edit of the reservation is about to commit (TOPO-ORDER-3)."""

    device_set_number: int = Field(ge=0, le=MAX_DEVICE_SET_NUMBER)


# More than a reservation can hold: a booking makes at most 50.
MAX_INSTANCES = 200


class InstanceDevice(BaseModel):
    """One device a dynamic request of the reservation made, with what its node in the
    fork's canvas stores of it (TOPO-INST-1)."""

    id: uuid.UUID
    name: str | None = Field(default=None, max_length=255)
    topology_type: str | None = Field(default=None, max_length=50)
    connection_type: str | None = Field(default=None, max_length=50)
    template_name: str | None = Field(default=None, max_length=255)

    def as_drawn(self) -> dict:
        return self.model_dump(exclude={"id"}, exclude_none=True)


class ForkCreate(NamesDeviceSet):
    """Body for POST /internal/forks (fork-on-activation).

    member_device_ids (2026-09-04 fork endpoint-membership fix) is the reservation's
    device set, including materialized dynamic instances: the activation snapshot
    refuses (409) a parent canvas whose endpoint devices fall outside this set.
    Required, not optional, so a caller that omits it fails closed with 422 instead
    of a permissive snapshot. Reservations is the only caller.

    ``instances`` are those of the members a dynamic request made, which the fork draws,
    also a fork that exists (TOPO-INST-1). A caller that sends none changes nothing.
    """

    reservation_id: uuid.UUID
    parent_topology_id: uuid.UUID | None = None
    parent_version_id: uuid.UUID | None = None
    # Written to fork_connections.created_by and fork_l3_routes.created_by (#1803).
    created_by: column_text(CREATED_BY_MAX_LENGTH) | None = None
    member_device_ids: UUIDStrList
    instances: list[InstanceDevice] = Field(default_factory=list, max_length=MAX_INSTANCES)


class ForkCreateResponse(BaseModel):
    fork_id: UUIDStr
    version_number: int


class ForkConnectionResponse(BaseModel):
    """One row of the fork's wiring (issue #25 P3a, fork GET).

    The device ids and ports are nullable and ``hidden`` exists because of issue
    #1008: when the read is made on behalf of a non-admin user (reservations' owner
    read), an end on a device outside that user's visibility comes back with its
    device id and port null, ``physical_connection_id`` is null, and ``hidden`` is
    true, the same redaction pathfind applies to a hidden transit hop (issue #763).
    A service caller (execution) and an admin always get every value.
    """

    id: UUIDStr
    device_a_id: OptionalUUIDStr = None
    port_a: str | None = None
    device_b_id: OptionalUUIDStr = None
    port_b: str | None = None
    layer: str
    physical_connection_id: OptionalUUIDStr = None
    # The canvas edge id this hop was resolved from (issue #345 P3b); NULL when unknown
    # (rows predating the column, or a hop resolved without a known edge id). Additive.
    edge_key: str | None = None
    created_by: str
    created_at: datetime
    hidden: bool = False

    model_config = {"from_attributes": True}


class ForkVersionSummary(BaseModel):
    """A fork_versions row without its canvas payload (the version list)."""

    id: UUIDStr
    fork_id: UUIDStr
    version_number: int
    restored_from_id: OptionalUUIDStr = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ForkVersionDetailResponse(BaseModel):
    """GET /internal/forks/{reservation_id}/versions/{version_id}: one version, full.

    ForkVersionSummary's fields plus the canvas payload the summary omits (issue
    #622); the read side of preview/diff in the fork history panel.
    """

    id: UUIDStr
    fork_id: UUIDStr
    version_number: int
    restored_from_id: OptionalUUIDStr = None
    created_at: datetime
    canvas_data: dict[str, Any] | None = None


class ForkRestoreResponse(BaseModel):
    """POST .../versions/{version_id}/restore result (issue #622, restore-to-draft).

    ForkCanvasUpdateResponse's exact shape (the restored draft's route validation)
    plus draft_restored_from_id, the marker the restore just set. Restore-to-draft
    NEVER appends a fork_versions row: a version means something was reconciled
    (the canvas PUT below never appends one either), and the standing wiring-heal
    reconciler (ADR 0007 Decision 2) relies on cabling's latest fork_version only
    outrunning the ledger when a save's staging was missed. Restore instead only
    replaces the fork's draft canvas_data and sets draft_restored_from_id on the
    fork row; the NEXT save carries that marker onto the ForkVersion it appends as
    that version's own restored_from_id and clears it (see save_fork_internal). It
    never touches fork_connections, the wiring ledger, or the outbox (ADR 0006
    addendum, 2026-08-28, revised after PR #623 review). Nothing is wired until the
    caller runs the existing save.
    """

    id: UUIDStr
    valid: bool
    invalid_edges: list[InvalidEdge]
    draft_restored_from_id: OptionalUUIDStr = None


class ForkL3RouteResponse(BaseModel):
    """One resolved Layer 3 route (ADR 0014 phase 1, issue #34, GET /internal/forks).

    Deliberately thinner than the row: no id, fork_id, created_by, or created_at,
    matching what execution's future consumer and the reservations forward need
    (device_id plus the route's own fields).
    """

    device_id: UUIDStr
    destination: str
    next_hop: str | None = None
    interface: str
    virtual_router: str | None = None
    # The inventory config version this route's save-time L3 validation actually
    # judged it against (S6 review fix, round 2); null for a row written by the
    # tolerant activation path (fork_service.create_fork), which never validates.
    # Additive; phase 3 compares this to the switch's current config version.
    validated_config_version_id: OptionalUUIDStr = None

    model_config = {"from_attributes": True}


class ForkDetailResponse(BaseModel):
    """GET /internal/forks/{reservation_id}: fork metadata, canvas, wiring, versions."""

    id: UUIDStr
    reservation_id: UUIDStr
    parent_topology_id: OptionalUUIDStr = None
    parent_version_id: OptionalUUIDStr = None
    status: str
    canvas_data: dict[str, Any] | None = None
    # The version the draft was last restored from, still unsaved (issue #622); null
    # once a save consumes it, or when the draft was never restored. Lets the
    # frontend label the draft "restored from version N, unsaved".
    draft_restored_from_id: OptionalUUIDStr = None
    # The version `canvas_data` was made from, which a Commit of it names (TOPO-ORDER-4).
    draft_from_version: int
    created_at: datetime
    updated_at: datetime
    connections: list[ForkConnectionResponse]
    # Always true: each connection's `edge_key` is the key of the line it serves now
    # (TOPO-FORK-27, issue #2283). Execution pairs a line's hops by it, and applies nothing
    # from an answer that does not say so, which is one of a cabling from before that rule.
    wires_keyed_by_line: bool
    versions: list[ForkVersionSummary]
    # ADR 0014 phase 1 (issue #34): the fork's resolved Layer 3 routing intent,
    # sorted by (device_id, route_key). Additive; reservations' user-facing
    # GET /{id}/fork forwards this JSON body verbatim.
    l3_routes: list[ForkL3RouteResponse] = Field(default_factory=list)


class ForkWriteLimits(BaseModel):
    """What orders a write of a fork's canvas, bounds it in time, and says what it was made
    from (TOPO-ORDER-1, TOPO-ORDER-2, TOPO-ORDER-4). Each may be left out: a write with no
    order is taken after whatever is stored, one with no `apply_by` has no time limit, and a
    save with no `made_from` is not compared with a newer version.
    """

    write_order: WriteOrder | None = None
    # The moment the write's commit must start by. A time of day and not a number of
    # seconds: a process that was stopped before it read the request would start counting
    # only when it went on.
    apply_by: AwareDatetime | None = None
    made_from: CanvasOrigin | None = None


class ForkRestoreRequest(ForkWriteLimits):
    """Optional body for POST /internal/forks/{reservation_id}/versions/{id}/restore."""


class ForkCanvasUpdate(ForkWriteLimits):
    """Body for PUT /internal/forks/{reservation_id}/canvas (loose draft edit)."""

    canvas_data: CanvasData


class ForkCanvasUpdateResponse(BaseModel):
    """Loose-edit result: the stored draft's route validation, no reconcile.

    A canvas PUT after a restore leaves the fork's draft_restored_from_id marker in
    place (the user is still editing the restored draft; only a save consumes it),
    so this response deliberately does not echo the marker: GET the fork detail to
    read it.
    """

    id: UUIDStr
    valid: bool
    invalid_edges: list[InvalidEdge]


class ForkSaveRequest(ForkWriteLimits, NamesDeviceSet):
    """Body for POST /internal/forks/{reservation_id}/save (reconcile-on-save).

    member_device_ids (2026-09-04 fork endpoint-membership fix) is the reservation's
    device set, including materialized dynamic instances: save_fork refuses (409) a
    submitted canvas whose endpoint devices fall outside this set. Required, not
    optional, so a caller that omits it fails closed with 422 instead of a
    permissive save; admins get the same check (PATCH-add is the way to bring a
    device into the reservation). Reservations is the only caller.
    """

    canvas_data: CanvasData
    # Written to fork_connections.created_by and fork_l3_routes.created_by (#1803).
    created_by: column_text(CREATED_BY_MAX_LENGTH) | None = None
    member_device_ids: UUIDStrList


class ForkConnectionDelta(BaseModel):
    """One released or built wire in a save result (issue #25 P3a, ADR 0006).

    Carries the canonical connection identity plus the nullable backing
    physical_connection_id (ADR 0007 Decision 3): reservations relays this shape
    verbatim into the reservation.wiring_changed event so execution can apply the
    recorded hop verbatim (Decision 5). physical_connection_id is additive; a caller
    that only reads the five identity fields is unaffected.
    """

    device_a_id: UUIDStr
    port_a: str
    device_b_id: UUIDStr
    port_b: str
    layer: str
    physical_connection_id: OptionalUUIDStr = None
    # The canvas edge id this hop was resolved from (issue #345 P3b); NULL means
    # ungrouped. Relayed verbatim so the consumer can group the hops of one edge.
    edge_key: str | None = None


class SkippedConstrainedEdgeResponse(BaseModel):
    """A port-constrained canvas edge the save built nothing for (issue #1007).

    No physical path leaves the source device on ``source_port_name`` and arrives on
    ``target_port_name`` (a None port means that side was unconstrained), and the
    resolver never falls back to other ports (issue #531).
    """

    edge_id: str | None
    source_device_id: UUIDStr
    target_device_id: UUIDStr
    source_port_name: str | None
    target_port_name: str | None


class ForkSaveResponse(BaseModel):
    """POST .../save result: the version appended and the release/build delta."""

    fork_id: UUIDStr
    version_number: int
    released: list[ForkConnectionDelta]
    built: list[ForkConnectionDelta]
    unchanged_count: int
    # ADR 0012 phase 1 (issue #22): count of device-to-element attachment edges the
    # resolver skipped explicitly (never a hop, so never in released/built). Additive
    # field, defaulted to 0 so existing clients are unaffected.
    element_attachments_skipped: int = 0
    # ADR 0014 phase 1 (issue #34): counts from the same save's Layer 3
    # routing-intent set reconcile (fork_l3_routes), additive and defaulted to 0.
    l3_routes_built: int = 0
    l3_routes_released: int = 0
    # Issue #1007: port-constrained edges no path satisfies, in canvas edge order.
    # Additive, defaulted to empty; the save still answers 200 (the no-fallback rule
    # of issue #531 stands), and this list is how the caller learns what was dropped.
    constrained_edges_skipped: list[SkippedConstrainedEdgeResponse] = []


class ForkValidateRequest(BaseModel):
    """Body for POST /internal/forks/{reservation_id}/validate (issue #2240).

    ``member_device_ids`` is the device set the reservation would hold after the edit
    being judged. Required, as on create and save. Reservations is the only caller.
    """

    member_device_ids: UUIDStrList


class ForkPruneRequest(NamesDeviceSet):
    """Body for POST /internal/forks/{reservation_id}/prune-devices (issue #459).

    The device ids removed from the reservation whose fork wiring must release.
    """

    device_ids: list[uuid.UUID]


class ForkPruneResponse(BaseModel):
    """POST .../prune-devices result: the released delta and whether a version landed.

    ``changed`` False means nothing was left to release (an idempotent replay, or the
    devices carried no saved wiring); ``version_number`` is then the current latest
    version, unbumped, and the caller must stage no wiring_changed for it.
    """

    fork_id: UUIDStr
    version_number: int
    changed: bool
    released: list[ForkConnectionDelta]


class ForkArchiveResponse(BaseModel):
    """POST .../archive result: the frozen fork's identity and ARCHIVED status."""

    fork_id: UUIDStr
    reservation_id: UUIDStr
    status: str


class ActiveForkEntry(BaseModel):
    """One ACTIVE fork's reservation_id and its latest fork_version (ADR 0007).

    Added for the P3b sweeper heal (ADR 0007 Decision 2): reservations compares each
    ACTIVE fork's latest fork_version against its wiring ledger to find a save whose
    reservation.wiring_changed staging was missed. Purely additive alongside the
    existing reservation_ids list, which the archive reconciler still reads.

    `latest_saved_at` (issue #2107) is the latest `created_at` among the fork's
    versions, None for a fork with no version row. Execution's wiring lag sweep
    measures from it how long a version it has not applied has been stored.
    """

    reservation_id: UUIDStr
    latest_fork_version: int
    latest_saved_at: datetime | None = None


class ActiveForkListResponse(BaseModel):
    """GET /internal/forks: ACTIVE forks, paginated.

    Two aligned views of the same ORDER-stable page (issue #25 P3a, ADR 0006
    Decision 5; ADR 0007 Decision 2): reservation_ids feeds the standing archive
    reconciler, and forks pairs each of those reservation_ids with its latest
    fork_version for the P3b wiring-staging heal. Both plus the page bounds and the
    unpaginated total.
    """

    reservation_ids: UUIDStrList
    forks: list[ActiveForkEntry]
    total: int
    skip: int
    limit: int


class ForkDevicesBatchRequest(BaseModel):
    """Body for POST /internal/forks/devices/batch (issue #646 phase 3).

    1 to 500 reservation ids, mirroring ConnectionBulkCreate's cap idiom
    (services/cabling/app/schemas/connection.py).
    """

    reservation_ids: UUIDStrList = Field(min_length=1, max_length=500)


class ForkByDeviceResponse(BaseModel):
    """GET /internal/forks/by-device/{device_id} result (issue #900).

    Sorted distinct reservation ids of every non-archived fork whose
    fork_connections reference the device on either end of any hop. Empty when
    none do (also for a device id cabling has never seen).

    Since issue #940 the same answer also says whether plain `Connection` rows
    still name the device: `connection_count` is the true total (a loopback row
    counts once) and `connection_ids` a sorted sample capped at
    `CONNECTION_ID_SAMPLE_LIMIT`, so the count can exceed the list length.
    """

    reservation_ids: UUIDStrList = Field(default_factory=list)
    connection_count: int = 0
    connection_ids: UUIDStrList = Field(default_factory=list)


class ForkDevicesBatchResponse(BaseModel):
    """POST .../devices/batch result: sorted distinct device ids per reservation.

    Keyed by reservation_id (as a string, since a JSON object key cannot be a
    UUID); a reservation with no fork row is absent from the map rather than
    mapped to an empty list, so the caller can tell "no path data" from "a path
    that touched zero devices" (which cannot happen, since a fork_connections row
    always has two device ids). Both ACTIVE and ARCHIVED forks are included: a
    terminal reservation's transit gear is still real history for reporting.
    """

    devices: dict[str, UUIDStrList] = Field(default_factory=dict)
