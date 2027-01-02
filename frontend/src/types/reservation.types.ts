import type { TopologyType } from "./device.types";
import type { CanvasData, ForkL3Route, InvalidRoute } from "./topology.types";

export type ReservationStatus =
  | "PENDING"
  | "PENDING_PROVISION"
  | "ACTIVE"
  | "COMPLETED"
  | "CANCELLED"
  | "FAILED";

// The reservations list sort allowlist (issue #844): mirrors the backend's
// ReservationSortField/ReservationSortDir Literal query params on GET /reservations/
// (services/reservations/app/routers/reservations.py) exactly. An unlisted value is a
// TypeScript error at the call site, matching the backend's 422 for an unlisted value
// at runtime.
export type ReservationSortField =
  | "start_time"
  | "end_time"
  | "status"
  | "purpose_category"
  | "user_id"
  | "created_at";

export type ReservationSortDir = "asc" | "desc";

// One requested dynamic (hypervisor-backed) instance; mirrors the backend
// DynamicRequestSpec (ADR 0004, issue #274). Listing the same template_id N
// times requests N instances of it; the backend deliberately does not dedupe.
export interface DynamicRequestSpec {
  template_id: string;
}

// AI purpose-classification distribution and metadata (issue #646 phase 2,
// ADR 0013 point 9). Shared by the interactive creation-pass preview
// (POST /ai/classify-purpose/preview) and the background end-of-reservation
// pass stored as Reservation.purpose_suggestion; `pass` is the only field
// that distinguishes which one produced a given value.
export interface PurposeDistributionEntry {
  category: string;
  probability: number;
}

export interface PurposeClassification {
  distribution: PurposeDistributionEntry[];
  top_category: string;
  pass: "creation" | "end";
  model: string;
  rationale: string;
  generated_at: string;
  signals_used: string[];
}

// A booked dynamic instance request; id is the execution-side request_id.
// Mirrors the backend DynamicRequestResponse.
export interface DynamicRequestResponse {
  id: string;
  template_id: string;
}

export interface Reservation {
  id: string;
  user_id: string;
  owner_name: string;
  device_ids: string[];
  topology_id: string | null;
  topology_type: TopologyType;
  purpose: string | null;
  start_time: string;
  end_time: string;
  status: ReservationStatus;
  // When the reservation entered COMPLETED, CANCELLED, or FAILED (#1938); null
  // while it is live, and on some rows that ended before it was recorded.
  // Optional here so fixtures and older responses stay valid.
  ended_at?: string | null;
  created_at: string;
  // The row's latest write. Always present in backend responses; optional here
  // so fixtures stay valid. Status polling dates a PENDING_PROVISION row's
  // provisioning from it (issue #1331, `reservationInFlightSince`).
  updated_at?: string;
  // Non-null only when an admin cancelled a reservation they do not own (#340).
  // Optional here so fixtures and pre-#340 cached responses stay valid.
  cancelled_by?: string | null;
  // The user behind the row's latest write (null until one is recorded). Always
  // present in backend responses; optional here so fixtures stay valid.
  modified_by?: string | null;
  // Always present in backend responses (defaults to []); optional here so
  // fixtures and cached responses that predate dynamic requests stay valid.
  dynamic_requests?: DynamicRequestResponse[];
  // Lab purpose classification (issue #646 phase 1). A plain string column
  // validated at write time against the server's configurable category list
  // (GET /reservations/purpose-categories); null means unclassified. Optional
  // here so fixtures and cached responses that predate the feature stay valid.
  purpose_category?: string | null;
  purpose_category_set_at?: string | null;
  // AI purpose suggestion (issue #646 phase 2, ADR 0013 points 8-9). Null
  // when no pass has produced one yet. `purpose_suggestion_dismissed_at` is
  // set only by the admin review page's Dismiss action; a dismissed
  // suggestion stays on the reservation (ai_suggested state persists) but
  // is excluded from the review queue. Optional so fixtures and cached
  // responses that predate the feature stay valid.
  purpose_suggestion?: PurposeClassification | null;
  // True when the stored suggestion nests too deeply to answer and
  // `purpose_suggestion` leaves out the top-level keys that do (RES-PURPOSE-17):
  // any of its fields can then be missing. Optional so fixtures and cached
  // responses from before issue #1904 stay valid.
  purpose_suggestion_withheld?: boolean;
  purpose_suggested_at?: string | null;
  purpose_suggestion_dismissed_at?: string | null;
  // The holder's long-running test declaration (issue #1943, RES-LONGRUN-6): when
  // it was first declared and the holder's note, both null when not declared.
  // Always present in backend responses; optional so fixtures and cached
  // responses from before the feature stay valid.
  long_running_declared_at?: string | null;
  long_running_note?: string | null;
  // Reserved and active device-hours through HERD (issue #1946, RES-ACTIVITY-11):
  // filled only on the items GET /reservations/ lists, null on every other answer
  // (the calendar included). Optional so fixtures and older responses stay valid.
  activity?: ReservationActivitySummary | null;
  // Why cabling refused to set up this reservation's wiring when it started,
  // or null when nothing was refused. Read only through `shownWiringRefusal`
  // in src/lib/wiringRefusal.ts, which checks every field it renders.
  // Optional so fixtures and older servers' answers stay valid.
  wiring_refusal?: WiringRefusal | null;
  // The name each device had when it joined the reservation, by device id (issue
  // #2150, RES-VIEW-10): empty until the reservation has ended and on another
  // user's reservation (admins excepted), and without an entry for a device whose
  // name is not known. Read through `useDeviceNames`' `kept`. Optional so fixtures
  // and older servers' answers stay valid.
  device_names?: Record<string, string>;
  // When each device joined the reservation, by device id (issue #2320, RES-VIEW-11):
  // only while it is ACTIVE, else `{}`, and empty on another user's reservation as
  // `device_names` is. Optional for the same reason; a Commit takes a missing time as
  // not known.
  device_added_at?: Record<string, string>;
}

// A port of the reservation's own devices that another active booking holds.
export interface WiringRefusalPort {
  device_id: string;
  port: string;
}

// The refusal behind an ACTIVE reservation with no wiring. `ports` names only
// ports on the reservation's own devices; `other_ports` counts held ports on
// equipment in between, which are never named. While `retrying` is true the
// server keeps trying, and the field turns null once it succeeds.
export interface WiringRefusal {
  reason: "port_claimed" | "device_not_in_reservation" | "topology_gone" | "other";
  retrying: boolean;
  ports: WiringRefusalPort[];
  other_ports: number;
  refused_at: string;
}

// The figures the reservations list carries on each item (issue #1946). Both
// figures are 0 when `measured` is false.
export interface ReservationActivitySummary {
  since: string | null;
  measured: boolean;
  reserved_device_hours: number;
  active_device_hours: number;
  scope: string;
}

// GET /reservations/{id}/owner-device-access (issue #2169, RES-PATCH-16): the
// device ids an admin's add to this reservation is judged against. `judged`
// false comes alone, with no `device_ids`.
export interface OwnerDeviceAccessResponse {
  judged: boolean;
  device_ids?: string[] | null;
}

// One device of GET /reservations/{id}/activity (issue #1944, RES-ACTIVITY-8).
export interface DeviceActivity {
  device_id: string;
  reserved_hours: number;
  active_hours: number;
  last_activity_at: string | null;
}

// GET /reservations/{id}/activity: the owner or an admin only (RES-ACTIVITY-8).
export interface ReservationActivity {
  reservation_id: string;
  since: string | null;
  measured: boolean;
  window_start: string | null;
  window_end: string | null;
  reserved_device_hours: number;
  active_device_hours: number;
  devices: DeviceActivity[];
  long_running_declared_at: string | null;
  long_running_note: string | null;
  scope: string;
}

// Body of PUT /reservations/{id}/long-running (issue #1943). A null note clears
// the note and keeps the declaration.
export interface LongRunningDeclaration {
  note: string | null;
}

export interface ReservationCreate {
  // May be empty for a dynamic-only booking; the backend requires at least
  // one device or one dynamic request across the two fields.
  device_ids: string[];
  topology_id?: string;
  // The topology's `revision` as the page read it: the server books only that one, and
  // answers any other with a 409 `topology_changed` (RES-TOPO-7).
  topology_revision?: number;
  purpose?: string;
  start_time: string;
  end_time: string;
  // Send only when non-empty; the backend defaults an absent field to [].
  // Capped at 50 entries server-side (tighter than the 200-device cap).
  dynamic_requests?: DynamicRequestSpec[];
  // Optional purpose classification (issue #646 phase 1); null or omitted
  // means unclassified.
  purpose_category?: string | null;
}

// GET /reservations/purpose-categories: the server-configured taxonomy
// (default list, or its PURPOSE_CATEGORIES env override). Never hardcode this
// list for validation or rendering; it can change without a frontend deploy.
export interface PurposeCategoriesResponse {
  categories: string[];
}

export interface ReservationUpdate {
  end_time?: string;
  purpose?: string;
  device_ids?: string[];
}

// POST /reservations/availability (issue #1939, RES-AVAIL-1 to RES-AVAIL-7):
// may these devices be booked over the half-open window [start_time, end_time)?
// The answer is advice; a create or PATCH remains the judge.
export interface AvailabilityRequest {
  device_ids: string[];
  start_time: string;
  end_time: string;
  exclude_reservation_id?: string;
}

// One span a device is held, back-to-back bookings joined, not clipped by the
// window asked about. An admin's answer also names the holding reservations
// (`reservation_ids`); the UI never reads or shows them (RES-AVAIL-5).
export interface BusyRun {
  start_time: string;
  end_time: string;
}

export interface DeviceAvailability {
  device_id: string;
  exclusive: boolean;
  free: boolean;
  // The end of the last run when busy (it may be after the window), else null.
  free_at: string | null;
  // True when the device may stay held past free_at (RES-AVAIL-2).
  free_at_is_lower_bound: boolean;
  busy: BusyRun[];
}

export interface AvailabilityResponse {
  start_time: string;
  end_time: string;
  devices: DeviceAvailability[];
}

// POST /ai/classify-purpose/preview request body (issue #646 phase 2). Sent
// from the create-reservation modal; every optional signal is null rather
// than omitted when unavailable, matching the fixed contract.
export interface PurposePreviewRequest {
  categories: string[];
  purpose: string | null;
  topology_id: string | null;
  device_ids: string[] | null;
  dynamic_requests: { template_id: string; count: number }[] | null;
}

// GET /reservations/admin/purpose-review item and list envelope (issue #646
// phase 2, ADR 0013 point 10). Admin-only; rows are reservations that carry a
// suggestion still awaiting accept/dismiss.
export interface PurposeReviewItem {
  reservation_id: string;
  user_id: string;
  purpose: string | null;
  start_time: string;
  end_time: string;
  status: ReservationStatus;
  purpose_category: string | null;
  purpose_suggestion: PurposeClassification | null;
  // RES-PURPOSE-17: true when `purpose_suggestion` leaves out the top-level keys
  // that nest too deeply to answer, so any of its fields can be missing.
  // Optional so fixtures from before issue #1904 stay valid.
  purpose_suggestion_withheld?: boolean;
  purpose_suggested_at: string | null;
  device_count: number;
}

export interface PurposeReviewResponse {
  items: PurposeReviewItem[];
  total: number;
  skip: number;
  limit: number;
}

// POST /reservations/admin/purpose/backfill response.
export interface PurposeBackfillResponse {
  marked: number;
}

export interface CalendarQueryParams {
  range_start: string;
  range_end: string;
  status?: ReservationStatus[];
  device_id?: string;
}

// Fork status mirrors the cabling ReservationFork.status column (ADR 0006).
// ACTIVE forks are editable; ARCHIVED forks are the frozen as-built record and
// refuse every mutation server-side.
export type ForkStatus = "ACTIVE" | "ARCHIVED";

// One row of a fork's reconciled wiring, from GET /reservations/{id}/fork.
// Issue #1008: for a non-admin, an end on a device outside the caller's
// visibility comes back with its device id and port null, the cable id null,
// and `hidden` true (pathfind's transit-hop redaction). No component reads
// these rows today; a future reader must render a hidden end as hidden.
export interface ForkConnection {
  id: string;
  device_a_id: string | null;
  port_a: string | null;
  device_b_id: string | null;
  port_b: string | null;
  layer: string;
  physical_connection_id: string | null;
  edge_key?: string | null;
  created_by: string;
  created_at: string;
  hidden: boolean;
}

// A fork_versions row without its canvas payload; the History list in live-edit
// mode renders these instead of the parent topology's TopologyVersion rows.
export interface ForkVersionSummary {
  id: string;
  fork_id: string;
  version_number: number;
  restored_from_id: string | null;
  created_at: string;
}

// GET /reservations/{id}/fork/versions/{version_id}: one historical version's
// full canvas snapshot (issue #622). Same fields as ForkVersionSummary plus the
// canvas payload, used for read-only preview and the client-side diff.
export interface ForkVersionDetail extends ForkVersionSummary {
  canvas_data: CanvasData | null;
}

// GET /reservations/{id}/fork: the editable/as-built fork for a reservation.
// draft_restored_from_id (issue #622 contract revision, 2026-08-28): non-null
// only while the draft canvas holds a restored-but-unsaved snapshot (set by
// POST .../restore, cleared the moment the next Save appends the version that
// carries restored_from_id instead). Restore never appends a version itself;
// this field is how the UI shows "unsaved restore" in the meantime.
export interface ReservationFork {
  id: string;
  reservation_id: string;
  parent_topology_id: string | null;
  parent_version_id: string | null;
  status: ForkStatus;
  canvas_data: CanvasData | null;
  created_at: string;
  updated_at: string;
  connections: ForkConnection[];
  versions: ForkVersionSummary[];
  draft_restored_from_id: string | null;
  // The version the draft was made from, which a Commit of it names (TOPO-ORDER-4).
  draft_from_version: number;
  // ADR 0014 phase 1 (issue #34): the fork's resolved Layer 3 routes, sorted by
  // device and route. No component reads them yet (issue #1322 added the field
  // so the type matches what cabling sends).
  l3_routes: ForkL3Route[];
}

// PUT /reservations/{id}/fork/canvas: the loose-draft store result (no version,
// no reconcile). Carries only route-shape validation so the editor can flag
// unreachable edges; the draft stores regardless.
export interface ForkCanvasDraftResult {
  id: string;
  valid: boolean;
  invalid_edges: unknown[];
}

// POST /reservations/{id}/fork/versions/{version_id}/restore: restore-to-draft
// (ADR 0006 addendum, issue #622; contract revised 2026-08-28: restore is a
// SAVE-less draft replace, so it appends no fork_versions row). ForkCanvasUpdateResponse-shaped
// (id, valid, invalid_edges: the restored draft's route validation) plus
// draft_restored_from_id, the id of the version that was restored (mirrors
// ReservationFork.draft_restored_from_id, which the fork refetch this
// triggers will now also carry). The "restored" marker
// (ForkVersionSummary.restored_from_id) appears only once the user runs Save,
// on the NEW version that save creates. Restore never wires anything; the
// caller re-fetches the version's own canvas_data
// (GET .../versions/{version_id}) to load the restored draft, since this
// response does not carry the canvas payload itself.
export interface ForkVersionRestoreResult extends ForkCanvasDraftResult {
  draft_restored_from_id: string;
}

// One released or built wire in a save result (canonical connection identity).
export interface ForkConnectionDelta {
  device_a_id: string;
  port_a: string;
  device_b_id: string;
  port_b: string;
  layer: string;
  // The cable this hop rides (null when none backs it), and the canvas edge id
  // the hop was resolved from (null: ungrouped).
  physical_connection_id: string | null;
  edge_key: string | null;
}

/**
 * `write_order` of a fork's draft PUT, save, and restore: the place of one canvas among
 * those one page load sends to the fork (TOPO-ORDER-1).
 */
export interface ForkWriteOrder {
  session_id: string;
  number: number;
}

/**
 * `made_from` of a fork's draft PUT, save, and restore: the newest version whose wiring the
 * person had in view, and the id of the canvas they edit (TOPO-ORDER-4).
 */
export interface ForkCanvasOrigin {
  version: number;
  canvas_id?: string;
}

// POST /reservations/{id}/fork/save: the reconcile result. The parent topology's
// history is untouched; the released/built delta and the new fork version are the
// only durable effects.
export interface ForkSaveResult {
  fork_id: string;
  version_number: number;
  released: ForkConnectionDelta[];
  built: ForkConnectionDelta[];
  unchanged_count: number;
  // ADR 0012 phase 1: count of device-to-element edges the resolver skipped
  // explicitly (declarative attachments never become a wiring hop). Optional
  // since the backend defaults it to 0 and older responses may omit it.
  element_attachments_skipped?: number;
  // ADR 0014 phase 1 (issue #34): the routing-intent reconcile's counts, as
  // cabling's ForkSaveResponse names them (int, defaulted to 0). Optional
  // since an older response may omit them; a missing count reads as 0
  // (issue #1321).
  l3_routes_built?: number;
  l3_routes_released?: number;
  // Issue #1007: port-constrained edges the save built nothing for (no cable
  // path leaves and arrives on the chosen ports, and the save never falls back
  // to other ports). Optional since older responses omit it.
  constrained_edges_skipped?: ForkSkippedConstrainedEdge[];
}

// One canvas line the fork save could not wire on its chosen ports (issue
// #1007). A null port means that side carried no chosen port.
export interface ForkSkippedConstrainedEdge {
  edge_id: string | null;
  source_device_id: string;
  target_device_id: string;
  source_port_name: string | null;
  target_port_name: string | null;
}

// One port already claimed by another ACTIVE reservation, from a save 409.
// The holder's purpose (one bounded line, null when it has none), owner name,
// and booked window come only for a holder the caller may see (an admin sees
// every one; a non-admin one they own or all of whose devices are visible to
// them, RES-FORK-24, issues #2068 and #2153); they come together or not at all.
export interface ForkPortConflict {
  reservation_id: string;
  device_id: string;
  port: string;
  purpose?: string | null;
  owner_name?: string;
  start_time?: string;
  end_time?: string;
}

// The structured detail of a cross-reservation port-claim 409 (ADR 0006
// Decision 4), relayed verbatim through reservations from cabling. Cabling
// always sends `message`; `forkConflictDetail` also accepts a body without it
// (the dialog then shows its own sentence) and refuses one where it is not a
// string (issue #1406).
export interface ForkConflictDetail {
  message?: string;
  conflicts: ForkPortConflict[];
}

// The structured detail of a fork endpoint-membership 409 (issue #701): a save
// or create whose canvas names a device outside the reservation's device set,
// relayed verbatim through reservations from cabling.
export interface ForkDeviceNotMemberDetail {
  error: "fork_device_not_member";
  device_ids: string[];
}

/** A line a save would release, by its two devices and the ports it was drawn on; null for a
 * port nobody chose. */
export interface ForkLineToRelease {
  device_a_id: string;
  port_a: string | null;
  device_b_id: string;
  port_b: string | null;
}

/**
 * The 409 of a save made from an older version than the newest (TOPO-ORDER-4): nothing was
 * stored. It names the newest version, and what the save would release of it.
 */
export interface ForkVersionChangedDetail {
  error: "fork_version_changed";
  message: string;
  current_version: number;
  current_version_id: string;
  released_lines: ForkLineToRelease[];
  released_routes: { device_id: string; destination: string }[];
}

// ADR 0014 phase 1/2 (issue #34): the structured fork-save 409 a save's L3
// gate refuses with (services/cabling/app/services/fork_save_service.py
// `gate_l3_intent`), relayed verbatim through reservations.
export interface ForkL3IntentInvalidDetail {
  error: "l3_intent_invalid";
  invalid_routes: InvalidRoute[];
}

// The structured fork-save 422 a malformed `data.l3` shape refuses with
// (services/cabling/app/routes/forks.py `save_fork_internal`), relayed
// verbatim through reservations. Distinct from ForkL3IntentInvalidDetail:
// this means the canvas carried a shape the server refused outright (which
// the Routing panel should make impossible to produce), not a validation
// judgment against otherwise well-formed routes.
export interface ForkL3IntentMalformedDetail {
  error: "l3_intent_malformed";
  node_id: string;
  message: string;
}

// ADR 0014 Decision 5 (issue #34): the structured 503 the L3 validation pass
// fails closed with on an inventory outage, from either the fork save's own
// gate or the plain-topology validate route (review fix F9 consolidates the
// two previously-inline checks in TopologyEditorPage.tsx onto one narrower).
export interface ForkL3ConfigUnavailableDetail {
  error: "l3_config_unavailable";
}

// ADR 0014 phase 2 addendum (issue #34): the structured 422 a reservation
// create returns when the fork gate refuses routing intent
// (services/reservations/app/routers/reservations.py, `TopologyRoutingIntentInvalid`).
export interface TopologyRoutingIntentInvalidDetail {
  error: "topology_routing_intent_invalid";
  invalid_routes: InvalidRoute[];
  message: string;
}

// --- Layered per-connection wiring status (ADR 0007 / ADR 0009) -------------
// After a fork save reconciles the intended wiring, execution applies each layer
// connection-by-connection and records the applied state in its wiring ledgers
// (l1_connection_assignments, l2_port_assignments, route_assignments). These
// types mirror the execution-side WiringStatusResponse / WiringRetryResponse
// that reservations proxies at GET /reservations/{id}/wiring-status and
// POST /reservations/{id}/wiring/retry.

export type WiringConnectionState = "ACTIVE" | "RELEASED" | "FAILED";

export type WiringLayer = "l1" | "l2" | "l3";

// One wiring-ledger row and its applied state. Layered since ADR 0009 phase 8:
// `layer` is "l1" for a switch cross-connect (port_a/port_b populated), "l2"
// for a VLAN membership (port/vlan populated), or "l3" for a per-switch route
// pin (route_count populated). `layer` is optional only for tolerance of a
// pre-phase-8 backend during a rolling deploy; treat an absent layer as "l1".
// `intended` (ADR 0009, issue #369) is the direction the row's last write was
// attempting (ACTIVE build vs RELEASED teardown), so a FAILED release after the
// reservation ends is distinguishable from a FAILED build.
// `retryable` is true only for a FAILED row whose failure is a transient driver
// error (hardware-retryable); a FAILED row with retryable=false is an
// unresolvable/not-a-simple-chain intent whose recovery is a fork re-save
// (ADR 0007 Decision 5/6), not a hardware retry, and once the reservation has ended an
// admin's re-drive or settle.
export interface WiringConnectionStatus {
  id: string;
  switch_device_id: string;
  // The switch's name (issue #2139): null when the server could not read it, absent
  // from a server older than the field. Shown through `wiringSwitchLabel`.
  switch_name?: string | null;
  layer?: WiringLayer;
  // L1 cross-connect fields (present for layer "l1").
  port_a?: string | null;
  port_b?: string | null;
  physical_connection_id?: string | null;
  // L2 membership fields (present for layer "l2").
  port?: string | null;
  vlan_assignment_id?: string | null;
  vlan?: number | null;
  // L3 route-pin summary field (present for layer "l3").
  route_count?: number | null;
  status: WiringConnectionState;
  intended?: "ACTIVE" | "RELEASED";
  attempts: number;
  last_error: string | null;
  retryable: boolean;
  // True while HERD is asking the switch for this row's change, in the direction of
  // `intended`: the row is FAILED until the switch has answered, and has not failed. Absent
  // from a server older than the field.
  in_progress?: boolean;
  created_at: string | null;
  released_at: string | null;
  // True for a RELEASED row an admin settled by hand after the reservation ended: HERD
  // drove no removal, and `last_error` says who settled it and why. Absent from a server
  // older than the field.
  settled_by_hand?: boolean;
  // What an admin sends back to settle this FAILED row through execution's API; null on any
  // other row. The page has no control for it.
  settle_token?: string | null;
}

// GET /reservations/{id}/wiring-status: the reservation's layered applied
// wiring state plus its wiring-state markers. A reservation with no rows and no
// state row is the empty/pre-apply case (physical-only pre-P3b, dynamic-only, or
// no fork edits): an empty connections list, null version, not frozen.
export interface WiringStatusResponse {
  reservation_id: string;
  last_applied_fork_version: number | null;
  frozen: boolean;
  connections: WiringConnectionStatus[];
}

// The outcome of reattempting (or classifying) one FAILED connection on retry.
// "reconnected" a build succeeded, "released" a release succeeded, "superseded" a
// release a newer build already made redundant (no driver call), "still_failed" a
// reattempt failed again, "not_retryable" a pinned unresolvable intent (recovery is a
// re-save), "frozen" a build refused on an ended reservation (release-direction rows
// still retry; ADR 0009 phase 3, issue #369), "in_progress" the background retry
// channel holds this row's drive claim, so this call drove nothing for it and the
// row is neither fixed nor failed yet (issue #817).
export type WiringRetryOutcomeKind =
  | "reconnected"
  | "released"
  | "superseded"
  | "still_failed"
  | "not_retryable"
  | "frozen"
  | "in_progress";

// Layered since ADR 0009 phases 4-5 (issue #416): `layer` is "l1" for a cross-connect row
// (port_a/port_b/physical_connection_id populated), "l2" for a VLAN membership row
// (port/vlan_assignment_id/vlan populated, port_a/port_b null), or "l3" for a per-switch
// route pin (route_count populated, no port fields). The layer-specific fields are nullable
// so a row omits the ones that do not apply; the outcome vocabulary is unchanged.
export interface WiringRetryOutcome {
  id: string;
  switch_device_id: string;
  layer: "l1" | "l2" | "l3";
  // L1 cross-connect fields (present for layer "l1").
  port_a: string | null;
  port_b: string | null;
  physical_connection_id: string | null;
  // L2 membership fields (present for layer "l2").
  port?: string | null;
  vlan_assignment_id?: string | null;
  vlan?: number | null;
  // L3 route-pin summary field (present for layer "l3").
  route_count?: number | null;
  outcome: WiringRetryOutcomeKind;
  status: WiringConnectionState;
  attempts: number;
  last_error: string | null;
}

// POST /reservations/{id}/wiring/retry: per-connection outcomes of a manual
// retry of every hardware-retryable FAILED row of one reservation.
export interface WiringRetryResponse {
  reservation_id: string;
  results: WiringRetryOutcome[];
}

// POST /reservations/admin/purpose-review/{id}/classify response (issue #808,
// UI in issue #822). The endpoint answers 200 for every classifier outcome;
// `outcome` says whether the attempt produced a suggestion. The disabled
// feature (503) and the two 409 refusals arrive as errors, not as outcomes.
export type PurposeClassifyOutcome =
  | "ok"
  | "timeout"
  | "transient"
  | "failed"
  | "unusable"
  | "forbidden";

export interface PurposeClassifyResponse {
  reservation_id: string;
  outcome: PurposeClassifyOutcome;
  purpose_suggestion: PurposeClassification | null;
}
