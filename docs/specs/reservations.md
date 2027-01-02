# Reservations specification

| | |
|---|---|
| Area prefix | `RES` (used in rule identifiers, for example `RES-CREATE-1`) |
| Last full review | 2026-10-05 |
| Owning services | reservations (`services/reservations/`) |
| Other services involved | inventory (device and template data, device status), cabling (topology validation, the per-reservation fork), execution (consumes events, posts the provision result, owns wiring status, produces the `device.activity` events the activity ledger counts), ai-orchestrator (purpose classification), auth (JWT only), notifications and integration (consume events) |
| Design records | [ADR 0001](../design/0001-editable-reservation-topologies.md), [ADR 0004](../design/0004-dynamic-resources.md), [ADR 0006](../design/0006-fork-reconcile-and-as-built.md), [ADR 0007](../design/0007-connection-driven-reconcile.md), [ADR 0009](../design/0009-l2-l3-connection-driven-reconcile.md), [ADR 0013](../design/0013-lab-purpose-classification.md) |
| Related guides | [USER_GUIDE.md](../USER_GUIDE.md) (Reservations), [ROLES.md](../ROLES.md), [ARCHITECTURE.md](../ARCHITECTURE.md) (Reservation state machine), [ENV_VARS.md](../ENV_VARS.md), [AI_PURPOSE_CLASSIFICATION.md](../AI_PURPOSE_CLASSIFICATION.md) |

All API paths below are the reservations service's own paths. Through the gateway they
are prefixed with `/api/reservations` (for example `POST /api/reservations/`).

## 1. Purpose

A reservation books lab equipment for a time window so two people never drive the same
exclusive device at once. The reservations service holds the booking, refuses
overlapping bookings of exclusive devices, moves each booking through its lifecycle
(scheduled, provisioning, active, finished), keeps inventory's device status in step
with who holds what, and announces every lifecycle change as an event that execution,
notifications, and integration act on. It does not wire hardware, create virtual
instances, or store topology content itself: it asks other services to, and records the
outcome.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). Ownership rules beyond role are
numbered rules in section 8; section 5 names the caller condition for each route.

| Actor | May | May not |
|---|---|---|
| User | Create reservations on devices they can see; list, read, edit, cancel, and release their own; set the purpose category on their own; declare and clear a long-running test on their own `PENDING` or `ACTIVE` reservation; read the calendar (filtered to reservations whose every device they can see); read and edit the fork of their own ACTIVE reservation; read the activity through HERD of their own reservation | See, edit, cancel, or release another user's reservation; list all reservations; use the purpose review surface |
| Admin | Everything a user may, on devices without the visibility filter; list every reservation (`all=true`); edit, cancel, and release any reservation (issue #2164), adding to another user's only devices that user can see unless they are an active admin or superadmin (RES-PATCH-7); set any reservation's purpose category; read and edit any reservation's fork and wiring, through the API and the user interface; read any reservation's activity through HERD; review, accept, dismiss, backfill, and trigger purpose suggestions; read utilization reports | Read one other user's reservation through `GET /{id}` (404, RES-VIEW-2; the user interface reads it through the list instead, RES-VIEW-4), declare or clear its long-running test (404, RES-LONGRUN-1), or use the AI Assistant on it (AI-CONV-1) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Read a reservation's status, list reservations by device or topology, ask whether a user holds a device now, list a device's current holders, post a provision result (section 7) | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Reservation | One booking: owner, window `[start_time, end_time)`, status, purpose text, optional purpose category, optional parent topology | reservations | `reservations` table (`Reservation` in `services/reservations/app/models/reservation.py`) |
| Device membership | One device booked by one reservation. `device_id` is a bare inventory id, no foreign key; `device_name` is the name the device had when it joined, null when not known (RES-CREATE-24) | reservations | `reservation_devices` (`ReservationDevice`, `device_name` from migration 0026) |
| Dynamic request | One requested hypervisor-backed instance. Its `id` is the request id execution keys idempotent creation on; `template_id` is a bare inventory template id | reservations | `reservation_dynamic_requests` (`ReservationDynamicRequest`) |
| Topology type | `PHYSICAL` or `CLOUD`, derived from the booked devices | reservations (copied from inventory) | `reservations.topology_type` |
| Parent topology | The topology the booking was made from. `topology_id` is a bare cabling id, no foreign key | cabling | `reservations.topology_id` |
| Exclusive device | A device only one reservation may hold at a time. Read from inventory's `exclusive` flag on every call; a device whose record lacks the flag counts as exclusive | inventory | inventory |
| Device status | `AVAILABLE` or `RESERVED` (among others) on the inventory device; reservations writes it to mirror holds | inventory | inventory |
| Fork | The reservation's editable copy of its parent topology, keyed by the reservation id | cabling | cabling's fork tables |
| Fork wiring ledger | The last fork version for which this service staged a `reservation.wiring_changed` event | reservations | `fork_wiring_ledger` (`ForkWiringLedger`) |
| Outbox event | A lifecycle event written in the same transaction as the state change, published to NATS later | reservations | `outbox` (`OutboxEvent`) |
| Purpose suggestion | The AI orchestrator's classification of a finished reservation, stored verbatim and reviewed by an admin | reservations (produced by ai-orchestrator) | `reservations.purpose_suggestion` |
| Pending prune marker | Device ids removed from an ACTIVE reservation, and not added again since (RES-FORK-27), whose fork wiring release has not yet converged; SQL NULL when nothing is pending, otherwise a non-empty list (RES-FORK-20) | reservations | `reservations.pending_fork_prune_device_ids` |
| Pending prune attempt stamp | When the pending-prune reconciler last took the row in a batch, written before it handles the row; no one else writes it, and it is never cleared. The batch is ordered by it, never-stamped rows first (RES-FORK-17). Null on rows never taken, including every row that predates migration 0020 | reservations | `reservations.pending_fork_prune_attempted_at` |
| Owed release | A device whose status inventory has still to confirm: mostly one whose hold a reservation has ended, and one a reservation has that the sweep found `AVAILABLE` (RES-HOLD-15). One row for each reservation and device, with when it came to be owed, when the sweep last tried it, and how many of the sweep's tries inventory refused. Written in the transaction that ends the hold, or by the sweep, and deleted once inventory has confirmed the status (RES-HOLD-12) | reservations | `owed_releases` (`OwedRelease`, migration 0028) |
| Status write number | The number of the last device status write handed out, one row. Every write of a device's status carries the next one, and inventory changes nothing for a write that comes after one with a higher number (RES-HOLD-14) | reservations | `status_write_counter` (`StatusWriteCounter`, migration 0029) |
| Booked topology version | The version of its topology a booking that starts at once and names a revision was judged by, which its fork is made from whichever step makes it; NULL for every other booking, whose fork is made from the topology as stored then (RES-TOPO-9) | reservations (from cabling's validate answer) | `reservations.booked_topology_version_id` (migration 0030) |
| Device set number | The number of the reservation's device set: it goes up with every change of the set, so a number names one set, and every call to cabling that depends on the set carries it (RES-FORK-28). 0 on every row that predates migration 0027 | reservations | `reservations.device_set_number` |
| Long-running declaration | The holder's statement that the reservation is running a long unattended test: when it was first declared and an optional note of at most 200 characters, both null when not declared (RES-LONGRUN-3). Written only by the holder's two routes (section 5); nothing else writes it, and no other logic (the sweep, holds, expiry) reads it | reservations | `reservations.long_running_declared_at`, `reservations.long_running_note` |
| Activity ledger | One row per (reservation, device, UTC hour) in which at least one counted `device.activity` event was attributed to the reservation, with the earliest (`first_at`) and the latest (`last_at`) event of that hour; no counter (RES-ACTIVITY-5). `reservation_id` is a foreign key to `reservations.id` in this schema, ON DELETE CASCADE; `device_id` a bare inventory id | reservations (written from the `device.activity` events of execution and inventory, and from the fork saves this service relays) | `device_activity_hours` (`DeviceActivityHour`, migration 0024) |
| Activity ledger start | One row, id 1, the instant the ledger began: the time migration 0024 ran, or the time `create_all` built the table on a fresh install. Every activity answer gives it as `since` | reservations | `activity_ledger_start` (`ActivityLedgerStart`) |
| Provision clock | When the row last entered `PENDING_PROVISION`, written in the same statement as each entry (the create path's insert, the sweep's claim) and never cleared; the two provisioning backstops measure their timeout from it. Null on rows that predate migration 0017, which fall back to `updated_at` | reservations | `reservations.provision_started_at` |
| Real end | When the row entered `COMPLETED`, `CANCELLED`, or `FAILED`, written by the status compare-and-swap that made the transition, with the clock its caller read before it (RES-STATUS-4); earlier than `end_time` for an early release or cancel. Null on every live row. Migration 0023 filled it for rows already ended from `purpose_classify_requested_at` (never earlier than the real end) and left it null on ended rows without that stamp. Returned as `ended_at` in every `ReservationResponse`; the utilization report counts a reservation up to it (`operations-and-observability.md` OPS-REPORT-2) | reservations | `reservations.ended_at` |
| Wiring refusal | Cabling's last refusal of an `ACTIVE` reservation's fork create: a fixed reason (`port_claimed`, `device_not_in_reservation`, `topology_gone`, `other`), for a port claim the validated conflicting ports (at most 50, the rest counted), and when that value last changed; never cabling's message or the other booking's id. SQL NULL in both when there is none; cleared when the fork is created or the sweep sees it (RES-FORK-21). Answered as `wiring_refusal` to the owner and admins only | reservations (from cabling's fork-create answer) | `reservations.wiring_refusal`, `reservations.wiring_refused_at` (migration 0025) |

## 4. State model

**Statuses.**

- `PENDING`: scheduled for a future start; holds nothing in inventory (RES-HOLD-1).
- `PENDING_PROVISION`: provisioning in flight; holds its exclusive devices.
- `ACTIVE`: live; holds its exclusive devices.
- `COMPLETED`: ended at its end time or released early. Terminal, holds nothing.
- `CANCELLED`: cancelled by the owner or an admin. Terminal, holds nothing.
- `FAILED`: provisioning failed, timed out, or the window elapsed before activation.
  Terminal, holds nothing.

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `PENDING` | `POST /` | `start_time` more than `RESERVATION_START_GRACE_SECONDS` ahead | nothing | RES-CREATE-12 |
| (none) | `ACTIVE` | `POST /` | starts now; no exclusive device; no dynamic request | `reservation.created` | RES-CREATE-13 |
| (none) | `PENDING_PROVISION` | `POST /` | starts now; at least one exclusive device or dynamic request | `reservation.provision_requested` when there is no exclusive device, else nothing | RES-CREATE-14, RES-DYN-4 |
| `PENDING_PROVISION` | `ACTIVE` | `POST /` after the inventory flip | no dynamic request | `reservation.created` | RES-CREATE-14 |
| `PENDING_PROVISION` | `PENDING_PROVISION` | `POST /` after the inventory flip; scheduled activation after the flip | dynamic requests present | `reservation.provision_requested` | RES-DYN-4, RES-DYN-5 |
| `PENDING_PROVISION` | `FAILED` | `POST /` | the inventory flip exhausted its attempts | `reservation.failed`; `ended_at` is the request's clock | RES-CREATE-15, RES-STATUS-4 |
| `PENDING` | `PENDING_PROVISION` | expiration sweep (claim) | `start_time <= now < end_time` | nothing | RES-SWEEP-1, RES-STATUS-3 |
| `PENDING_PROVISION` | `ACTIVE` | scheduled activation after the inventory flip | no dynamic request | `reservation.created` | RES-SWEEP-1 |
| `PENDING_PROVISION` | `PENDING` | scheduled activation | the inventory flip exhausted its attempts | nothing | RES-SWEEP-2 |
| `PENDING` | `FAILED` | expiration sweep | `end_time <= now` | `reservation.failed`; `ended_at` is the cycle's `now` | RES-SWEEP-3, RES-STATUS-4 |
| `PENDING_PROVISION` | `ACTIVE` | `POST /internal/{id}/provision-result` | succeeded | `reservation.created` | RES-DYN-6, RES-DYN-7 |
| `PENDING_PROVISION` | `FAILED` | `POST /internal/{id}/provision-result` | failed | `reservation.failed`; `ended_at` is the callback's clock | RES-DYN-6, RES-DYN-8, RES-STATUS-4 |
| `PENDING_PROVISION` | `FAILED` | expiration sweep (dynamic timeout backstop) | dynamic requests; nothing heard of its instances for `PROVISION_TIMEOUT_SECONDS`, or `end_time <= now` | `reservation.failed`; `ended_at` is the cycle's `now` | RES-SWEEP-6, RES-SWEEP-8, RES-PROGRESS-5, RES-STATUS-4 |
| `PENDING_PROVISION` | `PENDING` | expiration sweep (restart backstop) | no dynamic request; `provision_started_at` (else `updated_at`) older than `PROVISION_TIMEOUT_SECONDS` | nothing (the row's exclusive devices are released, holder-aware) | RES-SWEEP-7, RES-SWEEP-8 |
| `ACTIVE` | `COMPLETED` | expiration sweep (auto-complete) | `end_time <= now` | `reservation.completed`; `ended_at` is the cycle's `now` | RES-SWEEP-4, RES-STATUS-4 |
| `ACTIVE` | `COMPLETED` | `PUT /{id}/release` | owner or admin | `reservation.completed`; `ended_at` is the request's clock | RES-RELEASE-3, RES-RELEASE-4, RES-STATUS-4 |
| `PENDING`, `PENDING_PROVISION`, `ACTIVE` | `CANCELLED` | `DELETE /{id}` | owner or admin | `reservation.cancelled`; `ended_at` is the request's clock | RES-CANCEL-3, RES-CANCEL-4, RES-CANCEL-5, RES-STATUS-4 |

These seven rows are every transition into a terminal status, and the only writers of
`ended_at`; no other transition writes it (RES-STATUS-4).

**Concurrency.** Every transition except the sweep's `PENDING` to `PENDING_PROVISION`
claim is a compare-and-swap through `_claim_status_transition` (RES-STATUS-1). The
sweep's claim relies on a row lock instead (RES-STATUS-3). The four booking writers (a
create, a PATCH that adds a device, a PATCH that extends the end time, and the provision
result of a dynamic booking attaching its materialized instance devices) take the
devices' advisory locks in one sorted pass before their conflict check and before any
reservation row lock of their own, and hold them to their commit (RES-CONFLICT-4,
RES-DYN-11); no other writer creates or widens a hold. Every PATCH that sets the end time or changes
the device set, widening or not, locks its own row (`FOR UPDATE`) and re-reads it before
it writes, so every write of `end_time` or of the device set is made against the row
as confirmed under its lock (RES-PATCH-15).

**Rules.**

- **RES-CREATE-12.** A booking whose start is more than the grace ahead skips the
  current-status check and is created `PENDING`, with no inventory write, no fork, and
  no event. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_future_is_pending_and_defers_provisioning`, `test_create_reservation_future_skips_now_availability_check`)
- **RES-CREATE-13.** A booking that starts now with no exclusive device and no dynamic
  request is created `ACTIVE` directly, with `reservation.created` in the same
  transaction and no inventory write. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_non_exclusive_skips_pending_provision`)
- **RES-CREATE-14.** Otherwise a booking that starts now is committed
  `PENDING_PROVISION` first, then its exclusive devices are set `RESERVED` in one
  status batch (RES-HOLD-10) with three attempts (0.5 s initial delay, doubling, 5 s
  cap), then it moves to `ACTIVE` with `reservation.created` in that transaction. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_claim_provision_transition`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_exclusive_enqueues_created_event_in_txn`)
- **RES-CREATE-15.** When the inventory flip exhausts its attempts, the reservation
  moves to `FAILED`, with the create's clock as `ended_at` (RES-STATUS-4), with
  `reservation.failed` and the purpose marker in that
  transaction, and the caller gets 503. The release of the whole batch is stored
  as owed in that transaction and tried once (RES-HOLD-11, RES-HOLD-12), whatever the
  attempts were answered, so no device is
  left `RESERVED`; it changes nothing for a device that is not. No fork archive is
  requested (the row never had a fork). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `reserve_devices`, `_fail_create_after_its_flip`, `_release_exclusive_devices_best_effort`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_fails_when_inventory_exhausts_retries`, `test_create_reservation_flip_failure_releases_the_whole_batch`); `services/reservations/tests/test_device_status_batch_client.py` (`test_a_failed_flip_leaves_zero_devices_reserved`, `test_a_device_gone_before_the_flip_fails_the_whole_batch`, `test_a_path_that_holds_nothing_leaves_its_devices_free`); `tests/integration/test_provisioning_failed.py` (`test_provisioning_failure_lands_failed_and_leaves_no_device_reserved`); `services/reservations/tests/test_purpose_classify_marker.py` (`test_create_flip_failure_stamps_marker`, `test_create_flip_failure_revert_skips_a_device_another_live_row_holds`); `services/reservations/tests/test_owed_release.py` (`test_the_device_is_released_once_inventory_answers_again`, `test_a_create_that_could_not_reserve_leaves_its_device_free`)
- **RES-CREATE-16.** A create whose status compare-and-swap loses to a concurrent
  cancel during the flip stages no event, creates no fork, takes nothing back, and returns
  the row as the cancel left it. The cancel owes the devices, and its write of their status
  is the newer one, so the create's changes nothing if it arrives after it (RES-HOLD-14). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_lost_activation_race`, `write_device_statuses`) \
  Pinned by: `services/reservations/tests/test_reservation_status_cas.py` (`test_create_loses_to_cancel_during_flip_stays_cancelled`, `test_a_lost_create_writes_nothing_to_a_device_a_newer_booking_holds`); `services/reservations/tests/test_reservation_status_cas_live_pg.py` (`test_create_versus_cancel_mid_flip_never_leaves_a_zombie_active`); `services/reservations/tests/test_device_status_batch_client.py` (`test_a_path_that_holds_nothing_leaves_its_devices_free`, `test_a_lost_write_never_frees_a_device_another_booking_then_holds`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_a_release_stands_over_a_hold_that_was_sent_before_it`)
- **RES-DYN-4.** A booking with dynamic requests that starts now never goes straight to
  `ACTIVE`: it stays `PENDING_PROVISION`, stages `reservation.provision_requested`
  (after the exclusive-device flip when there is one, else in the create transaction),
  and stages no `reservation.created` and creates no fork yet. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_provision_requested_event`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_lands_pending_provision`, `test_dynamic_booking_stages_provision_requested_payload_exactly`, `test_dynamic_booking_no_created_event_no_fork`)
- **RES-DYN-5.** A scheduled booking with dynamic requests is handled the same way at
  activation: flip, then stage `reservation.provision_requested`, staying
  `PENDING_PROVISION`. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_activate_pending_reservation`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_scheduled_dynamic_claim_gates_activation`)
- **RES-DYN-6.** The provision-result callback applies only while the reservation is
  `PENDING_PROVISION`; any other status answers 200 with `applied: false` and changes
  nothing. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_callback_repeat_success_is_noop`, `test_callback_after_cancel_does_not_retransition`, `test_callback_after_failed_does_not_resurrect`)
- **RES-DYN-7.** A successful callback attaches the reported `device_ids` (skipping ones
  already booked), moves to `ACTIVE` with `reservation.created` in that transaction, then
  creates the fork best-effort, once the reported devices passed the booking gate
  (RES-DYN-11). The ids are parsed by pydantic's UUID type and compared
  as UUIDs, never by spelling: two spellings of one id that it accepts (case, braces,
  `urn:uuid:`, 32 hex digits without dashes), or a spelling of an id already booked,
  attach it once (issue #1552). A callback, success or failure, whose `device_ids` is not
  a list of UUIDs that parser accepts is refused with 422 before anything runs; that
  includes spellings only the stdlib `uuid.UUID` accepts (a `uuid:` or bare `urn:`
  prefix, braces around 32 hex digits or inside `urn:uuid:`, dashes in other places).
  The row keeps its status and devices, nothing is staged, and the provisioning timeout
  backstop owns it (RES-SWEEP-6). \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ProvisionResultRequest`); `services/reservations/app/services/reservation_service.py` (`apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_callback_success_activates_and_attaches_devices`, `test_dynamic_only_callback_success_attaches_instances`, `test_callback_success_with_repeated_device_ids_attaches_each_once`, `test_callback_success_attaches_each_spelling_of_one_id_once`, `test_callback_success_attaches_every_spelling_together_once`, `test_callback_with_a_malformed_device_id_is_422_and_changes_nothing`)
- **RES-DYN-11.** Attaching is a booking write (RES-CONFLICT-4, issue #1964). Before its
  status claim, a successful callback that reports devices reads, through inventory's
  internal per-device route, which of them are exclusive and each one's `request_id`
  (`_judged_as_system`; a device it cannot read, gone included, or whose answer carries
  a `request_id` that is neither null nor a UUID string, is judged exclusive with no
  request id) and passes `_claim_device_windows` with the reported devices over the
  reservation's whole window, the reservation excluded, and those request ids: the
  device locks first, then the row lock of the status claim. When another reservation
  in RES-CONFLICT-1's statuses holds a reported exclusive device over an overlapping
  window, in the ledger or because the device's `request_id` names one of that
  reservation's dynamic requests (RES-CONFLICT-9), the callback takes RES-DYN-8's
  branch instead of attaching: `FAILED` with the
  callback's clock as `ended_at`, `reservation.failed` and the purpose marker in that
  transaction (so execution tears the instances down), the fork archived, the exclusive
  devices released (RES-HOLD-16); it logs `reservation_provision_result_conflict` at
  ERROR with the reservation, the refused device ids, and the holding reservation ids,
  and answers 200 `{reservation_id, status: "FAILED", applied: true}`. Neither the row
  nor `reservation.failed` carries a failure reason. Under RES-CONFLICT-9 no writer
  can commit a ledger hold of an instance device once it exists, so the ledger case is
  the backstop for a hold committed before that rule shipped. A failed callback, or a
  successful one that reports no device, reads and locks nothing. A status claim lost
  after the gate rolls back, so its session holds no advisory lock when it answers. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`apply_provision_result`, `_judged_as_system`, `_claim_device_windows`) \
  Pinned by: `services/reservations/tests/test_instance_device_holds.py` (`test_a_result_whose_device_another_booking_holds_fails_the_booking`, `test_a_result_reporting_another_live_bookings_instance_device_fails`, `test_a_result_whose_instance_device_names_no_other_live_overlapping_booking_activates`, `test_a_result_device_answered_with_a_malformed_request_id_is_unread`, `test_a_result_with_no_overlapping_holder_activates`, `test_a_device_the_result_cannot_read_is_judged_exclusive`, `test_the_result_locks_its_devices_once_before_its_status_claim`, `test_a_result_that_attaches_nothing_reads_and_locks_nothing`, `test_a_result_that_loses_its_status_claim_after_the_gate_keeps_nothing`); `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_a_result_fails_its_booking_over_a_hold_committed_before_the_rule`, `test_a_create_waits_on_the_results_device_lock_and_is_refused`, `test_a_result_that_loses_its_claim_holds_no_device_lock`)
- **RES-DYN-8.** A failed callback moves to `FAILED`, with the callback's clock as
  `ended_at` (RES-STATUS-4), with `reservation.failed` and the
  purpose marker in that transaction, then archives the fork and releases the exclusive
  devices (RES-HOLD-16). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_callback_failure_fails_and_stages_failed_event`); `services/reservations/tests/test_fork_archive_reconcile.py` (`test_provision_result_failed_archives_fork`)
- **RES-DYN-9.** A callback and the timeout backstop racing for one row produce one
  winner; the loser stages nothing. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_claim_provision_transition`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_success_callback_loses_race_to_backstop_is_clean_noop`, `test_backstop_loses_race_to_success_callback_is_clean_noop`)
- **RES-SWEEP-1.** A `PENDING` row with `start_time <= now < end_time` is claimed to
  `PENDING_PROVISION` and then activated exactly as a start-now booking (flip, then
  `ACTIVE` with `reservation.created`, then fork). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`, `_activate_pending_reservation`) \
  Pinned by: `services/reservations/tests/test_expiration.py` (`test_expiration_activates_pending`, `test_activation_emits_created_not_completed`); `services/reservations/tests/test_expiration_hold_invariant.py` (`test_pending_row_still_inside_its_window_is_still_activated`)
- **RES-SWEEP-2.** When the activation flip exhausts its three attempts, the row goes
  back to `PENDING` by compare-and-swap, which stores the release of its devices as owed,
  and the exclusive ones are released (RES-HOLD-12); a later tick retries the row. It is never failed for this. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_activate_pending_reservation`) \
  Pinned by: `services/reservations/tests/test_expiration.py` (`test_activation_inventory_failure_stays_pending`); `services/reservations/tests/test_expiration_hold_invariant.py` (`test_failed_successor_flip_releases_the_device_its_predecessor_skipped`, `test_failed_successor_flip_does_not_release_a_device_a_third_row_holds`)
- **RES-SWEEP-3.** A `PENDING` row whose `end_time` has passed is moved to `FAILED` by
  compare-and-swap, with the cycle's `now` as `ended_at` (RES-STATUS-4), with
  `reservation.failed` and the purpose marker, logging
  `reservation_window_elapsed`; it is never activated, and no inventory or fork call is
  made. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`) \
  Pinned by: `services/reservations/tests/test_expiration_hold_invariant.py` (`test_expired_pending_row_is_failed_not_activated`, `test_expired_pending_row_logs_fixed_action`)
- **RES-SWEEP-4.** An `ACTIVE` row with `end_time <= now` is moved to `COMPLETED` by
  compare-and-swap, with the cycle's `now` as `ended_at` (RES-STATUS-4), with
  `reservation.completed` and the purpose marker; a row a
  concurrent release or cancel already ended is skipped. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_complete_expired_rows`) \
  Pinned by: `services/reservations/tests/test_expiration.py` (`test_expiration_completes_expired_active`, `test_expiration_stages_one_completed_event_per_reservation`); `services/reservations/tests/test_expiration_status_cas.py` (`test_auto_complete_loses_to_a_concurrent_release_is_a_noop`)
- **RES-SWEEP-6.** A `PENDING_PROVISION` row with dynamic requests is moved to `FAILED` by
  compare-and-swap, with the cycle's `now` as `ended_at` (RES-STATUS-4), with
  `reservation.failed`, the purpose marker and the reason (RES-PROGRESS-5), then
  its devices are released and its fork archived, once its wait is over. It is over when:
  the row's `end_time` has passed; or nothing was heard of it for
  `PROVISION_TIMEOUT_SECONDS` (default 900) in which this service could hear
  (RES-PROGRESS-4); or nothing was heard for that long and it began to wait more than
  `PROVISION_QUEUE_LIMIT_SECONDS` (default 86400) before that, whether this service could
  hear or not. So the timeout measures silence, not the time since the booking (issue
  #2584): a row is measured from the last sign recorded on it (RES-PROGRESS-1,
  RES-PROGRESS-2) and, until the first one, from `provision_started_at`, which every
  transition into `PENDING_PROVISION` writes in the same statement (the create path's
  insert, the sweep's claim), so a later write to the row, for example a
  purpose-category PATCH, does not restart it. A sign from before that moment does not
  count. A row with no stamp (it predates migration 0017) is measured from `updated_at`.
  The compare-and-swap judges all of this again (RES-PROGRESS-3). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_fail_timed_out_provisions`, `_run_expiration_cycle`); `services/reservations/app/services/provision_progress.py` (`overdue`, `last_heard`, `waiting_since`); `services/reservations/app/services/reservation_service.py` (`create_reservation`); `services/reservations/app/models/reservation.py` (`provision_started_at`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_the_sweep_judges_the_silence`, `test_a_wait_ends_with_the_reservations_own_time`, `test_a_sign_from_before_the_row_began_to_wait_is_not_its_silence`); `tests/integration/test_provision_progress.py` (`test_a_booking_that_takes_longer_than_the_timeout_finishes`, `test_bookings_that_wait_behind_others_longer_than_the_timeout_finish`, `test_execution_stopped_partway_ends_the_reservations_and_their_instances`); `services/reservations/tests/test_dynamic_requests.py` (`test_timeout_backstop_fails_stuck_dynamic_reservation`, `test_timeout_backstop_leaves_fresh_dynamic_reservation`); `services/reservations/tests/test_fork_archive_reconcile.py` (`test_timeout_backstop_failed_archives_fork`); `services/reservations/tests/test_provision_clock.py` (`test_purpose_category_patch_does_not_move_the_backstop_deadline`, `test_backstop_reads_provision_started_at_not_updated_at`, `test_backstop_falls_back_to_updated_at_when_unstamped`, `test_create_stamps_provision_started_at_when_it_enters_pending_provision`, `test_create_leaves_provision_started_at_null_for_pending_and_active`, `test_sweep_claim_stamps_provision_started_at`, `test_every_entry_into_pending_provision_stamps_provision_started_at`, `test_cas_into_pending_provision_is_only_the_self_transition_guard`)
- **RES-SWEEP-7.** A physical-only `PENDING_PROVISION` row that entered that status more than
  `PROVISION_TIMEOUT_SECONDS` ago (`provision_started_at`, else `updated_at`; no sign of
  work changes it) is moved back to `PENDING` by compare-and-swap, so a later tick re-activates
  it; nothing is torn down. Physical-only is judged by the row's own dynamic requests:
  another reservation's request does not hide it. The compare-and-swap stores the release of
  the row's devices as owed (RES-HOLD-1: a `PENDING`
  row holds nothing, and a later cancel or elapsed-window failure writes no inventory
  status), and the writer that won it tries the release after the commit and before the
  tick's claimed rows activate; a device
  a live row holds stays `RESERVED`. A later claim re-flips the devices. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_revert_stranded_rows`, `_run_expiration_cycle`); `services/reservations/app/services/reservation_service.py` (`_release_exclusive_devices_best_effort`, `release_owed_devices`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_a_physical_row_is_measured_from_its_claim_whatever_is_heard`); `services/reservations/tests/test_dynamic_requests.py` (`test_restart_backstop_reverts_stranded_physical_reservation`, `test_restart_backstop_reclaims_and_reactivates_across_cycles`, `test_restart_backstop_skips_row_activated_concurrently`); `services/reservations/tests/test_restart_backstop_release.py` (`test_restart_backstop_revert_releases_the_rows_devices`, `test_restart_backstop_revert_then_elapsed_window_releases_exactly_once`, `test_restart_backstop_revert_then_cancel_leaves_nothing_reserved`, `test_restart_backstop_release_skips_a_device_another_live_row_holds`, `test_restart_backstop_lost_cas_releases_nothing`, `test_restart_backstop_judges_each_row_by_its_own_dynamic_requests`, `test_restart_backstop_leaves_a_dynamic_row_that_appears_after_the_dynamic_select`)
- **RES-SWEEP-8.** `PROVISION_TIMEOUT_SECONDS=0` disables both provisioning backstops; a row
  with dynamic requests whose `end_time` has passed is failed all the same (RES-SWEEP-6). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`); `services/reservations/app/services/provision_progress.py` (`overdue`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_a_wait_ends_with_the_reservations_own_time`); `services/reservations/tests/test_dynamic_requests.py` (`test_timeout_backstop_disabled_when_zero`, `test_restart_backstop_disabled_when_timeout_zero`)
- **RES-CANCEL-3.** Cancel on `COMPLETED`, `CANCELLED`, or `FAILED` answers 204 and
  changes nothing: no event, no inventory write. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`cancel_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_cancel_failed_is_terminal_no_release_no_event`); `services/reservations/tests/test_reservations.py` (`test_cancel_already_cancelled`)
- **RES-CANCEL-4.** Cancel compare-and-swaps from the exact status it read; when the row
  moved, it re-reads and tries again, three attempts in all, then logs
  `reservation_cancel_cas_exhausted` and stages nothing. A row that went terminal
  meanwhile is a clean no-op. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`cancel_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_status_cas.py` (`test_cancel_retries_with_the_fresh_status_when_the_row_moved_forward`, `test_cancel_cas_exhaustion_warns_with_fixed_action_and_stages_nothing`, `test_cancel_loses_to_any_terminal_winner_is_a_noop`, `test_cancel_loses_to_a_non_terminal_winner_retries_and_cancels`)
- **RES-CANCEL-5.** A winning cancel writes the request's clock, read before its first
  attempt, as `ended_at` (RES-STATUS-4), stages `reservation.cancelled` whose `user_id` is
  the owner (also on an admin cancel), stamps the purpose marker, then requests a fork
  archive (a no-op for a `PENDING` row, which has no fork), then releases the devices it
  owes, which is none for a row that left `PENDING` (RES-HOLD-12, RES-HOLD-16). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`cancel_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_admin_cancel_any_records_canceller`); `services/reservations/tests/test_purpose_classify_marker.py` (`test_cancel_reservation_stamps_marker`); `services/reservations/tests/test_fork_archive_reconcile.py` (`test_cancel_reservation_archives_fork`); `services/reservations/tests/test_reservation_ended_at.py` (`test_site_cancel_that_loses_its_first_attempt_stores_the_clock_read_before_it`)
- **RES-RELEASE-3.** Release on any status other than `ACTIVE` answers 200 with the
  reservation unchanged. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_release_non_active_reservation`, `test_release_pending_reservation`)
- **RES-RELEASE-4.** A winning release compare-and-swaps `ACTIVE` to `COMPLETED` with
  the request's clock as `ended_at` (RES-STATUS-4), stages
  `reservation.completed` and the purpose marker in that transaction, then archives the
  fork and releases the devices (RES-HOLD-16); a release that loses to a cancel or auto-complete is a
  no-op. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_status_cas.py` (`test_release_win_completes_stages_one_event_and_releases`, `test_release_loses_to_a_concurrent_cancel_is_a_noop`); `services/reservations/tests/test_reservation_status_cas_live_pg.py` (`test_auto_complete_versus_release_stages_exactly_one_terminal_event`)
- **RES-STATUS-1.** A status write is a conditional `UPDATE ... WHERE id = :id AND
  status IN (:expected)` that matches only the statuses its caller expects to leave and
  reports whether it won; only the winner stages an event, calls cabling, or writes
  inventory for the transition it claimed. The loser stages no event and calls no
  cabling, and writes no inventory after it has lost (RES-CREATE-16, RES-STATUS-2). A claim into a terminal status writes the real end in the same
  UPDATE (RES-STATUS-4). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_claim_status_transition`, `_claim_provision_transition`) \
  Pinned by: `services/reservations/tests/test_reservation_status_cas.py` (`test_claim_status_transition_matches_only_expected_statuses`, `test_claim_provision_transition_is_the_pending_provision_wrapper`); `services/reservations/tests/test_dynamic_requests.py` (`test_claim_provision_transition_is_single_winner`)
- **RES-STATUS-2.** A scheduled activation that loses to a cancel during its flip
  stages nothing and takes nothing back, as a create does (RES-CREATE-16). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_activate_pending_reservation`) \
  Pinned by: `services/reservations/tests/test_expiration_status_cas.py` (`test_scheduled_activation_loses_to_cancel_during_flip`)
- **RES-STATUS-3.** The sweep claims due `PENDING` rows with `SELECT ... FOR UPDATE SKIP
  LOCKED` and sets `PENDING_PROVISION` through the ORM, not through
  `_claim_status_transition`; safety against a concurrent cancel rests on the Postgres
  row lock. When the claim holds the row first, a concurrent cancel blocks on it, then
  re-reads and cancels from `PENDING_PROVISION` (releasing the devices) and the
  activation that follows does nothing; when the cancel holds it first, SKIP LOCKED
  leaves the row out. Either way the row ends `CANCELLED` with one
  `reservation.cancelled` and no `reservation.created`. On SQLite the lock is a no-op. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_due_pending_stmt`, `_claim_due_pending_rows`) \
  Pinned by: `services/reservations/tests/test_sweep_claim_cancel_race_live_pg.py` (`test_claim_holds_the_row_first_cancel_blocks_then_cancels_from_provision`, `test_cancel_holds_the_row_first_claim_skips_it`)
- **RES-STATUS-4.** A reservation records its real end (issue #1938). A claim into
  `COMPLETED`, `CANCELLED`, or `FAILED` through `_claim_status_transition` (or its
  `_claim_provision_transition` wrapper) must pass `ended_at`, and the same conditional
  UPDATE that writes the status writes it; a claim into `PENDING`,
  `PENDING_PROVISION`, or `ACTIVE` must not pass it and writes none. Either mistake
  raises `ValueError` (`a transition into a terminal status needs ended_at`, `only a
  transition into a terminal status takes ended_at`) before any statement is sent.
  Nothing else writes the column, so a live row reads null, a lost claim writes
  nothing, and a terminal row, which no claim matches again, keeps the value its
  winning transition wrote. The time is the clock the caller read before its claim, so
  it is never later than the transition: the request's clock for a release and a cancel
  (a cancel reads it once, before its first attempt), the create's clock for its
  inventory-flip failure, the callback's clock for a failed provision result, and the
  cycle's `now` for the sweep's auto-complete, its elapsed-window failure, and its
  dynamic timeout failure, the instant those rows were selected against, so a
  completion records a time at or after `end_time`. A cancel before the window opens
  records a time before `start_time`. That no other code writes the column is checked
  by an AST scan of `services/reservations/app/` only, which classifies every call of
  the two helpers however it is spelled and fails on a terminal claim without a time,
  a live claim with one, any other use of a helper's name, and a write of the column
  in one of the forms its docstring lists (`_EndedAtScan`); the same docstring lists
  what it cannot see, such as a column name built at run time or a row list built in
  another function. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_claim_status_transition`, `_claim_provision_transition`, `_fail_create_after_its_flip`, `apply_provision_result`, `cancel_reservation`, `release_reservation`); `services/reservations/app/tasks/expiration.py` (`_complete_expired_rows`, `_run_expiration_cycle`); `services/reservations/app/models/reservation.py` (`ended_at`); `services/reservations/app/schemas/reservation.py` (`ReservationResponse`) \
  Pinned by: `services/reservations/tests/test_reservation_ended_at.py` (`test_a_claim_into_each_terminal_status_writes_the_time_it_is_given`, `test_a_claim_into_a_terminal_status_without_a_time_is_refused_before_any_statement`, `test_a_claim_into_a_live_status_with_a_time_is_refused_before_any_statement`, `test_a_claim_into_a_live_status_leaves_ended_at_null`, `test_a_lost_claim_keeps_the_winners_time`, `test_the_provision_wrapper_passes_the_time_through_and_refuses_the_same_mistakes`, `test_site_create_flip_failure_stores_the_create_clock`, `test_site_provision_result_failure_stores_the_callback_clock`, `test_site_cancel_from_each_live_status_stores_the_request_clock`, `test_site_cancel_that_loses_its_first_attempt_stores_the_clock_read_before_it`, `test_site_cancel_of_a_row_that_has_not_started_stores_a_time_before_its_start`, `test_site_release_stores_the_request_clock_before_end_time`, `test_the_sweeps_three_terminal_sites_store_the_cycle_clock`, `test_create_into_a_live_status_leaves_ended_at_null`, `test_create_of_a_dynamic_booking_and_its_successful_callback_leave_ended_at_null`, `test_the_sweeps_live_sites_leave_ended_at_null`, `test_a_patch_same_status_claim_leaves_ended_at_null`, `test_every_terminal_claim_in_app_passes_a_time_and_nothing_else_writes_ended_at`, `test_the_guard_fails_each_way_of_skipping_or_bypassing_the_time`, `test_a_function_named_like_a_helper_is_exempt_only_at_the_top_of_the_helpers_module`, `test_the_guard_passes_honest_claims_and_reads`, `test_the_guard_counts_each_honest_terminal_claim_once`); `services/reservations/tests/test_report_real_end.py` (`test_release_and_cancel_answer_and_store_the_real_end`); `services/reservations/tests/test_reservation_status_cas_live_pg.py` (`test_release_racing_the_sweep_stores_the_winners_end`, `test_cancel_racing_release_stores_the_winners_end`); `services/reservations/tests/test_reservation_ended_at_migration.py` (`test_upgrade_fills_exactly_the_ended_rows_that_hold_a_stamp`, `test_the_fill_leaves_a_value_already_set`, `test_downgrade_drops_the_column_and_keeps_the_rows_and_a_second_upgrade_fills_again`, `test_upgrade_honours_db_schema`, `test_offline_sql_on_postgres_is_one_add_one_fill_and_one_drop`, `test_the_fill_names_every_terminal_status_and_no_other`, `test_the_migration_adds_the_column_the_model_declares`, `test_reservations_chain_is_linear_and_0023_revises_0022`); `services/reservations/tests/test_reservation_ended_at_migration_live_pg.py` (`test_migration_0023_fills_exactly_the_ended_rows_that_hold_a_stamp_on_a_used_database`); `tests/integration/test_reporting.py` (`test_an_early_release_counts_to_its_real_end_in_the_report`)

## 5. API surface

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| POST | `/` | any signed-in user; a non-admin only on devices and dynamic templates visible to them | 201 | RES-CREATE-1 to RES-CREATE-20, RES-CREATE-24, RES-CONFLICT-1 to RES-CONFLICT-5, RES-TOPO-1 to RES-TOPO-9, RES-DYN-1 to RES-DYN-4, RES-DYN-10, RES-PURPOSE-1, RES-PURPOSE-17 |
| GET | `/` | any signed-in user (own rows); admin with `all=true` (every row) | 200 | RES-LIST-1 to RES-LIST-9, RES-LIST-16, RES-PURPOSE-17, RES-ACTIVITY-11 |
| GET | `/calendar` | any signed-in user | 200 | RES-CAL-1 to RES-CAL-4, RES-VIEW-10, RES-VIEW-11, RES-PURPOSE-17 |
| POST | `/availability` | any signed-in user; a non-admin only on devices visible to them | 200 | RES-AVAIL-1 to RES-AVAIL-7 |
| GET | `/purpose-categories` | any signed-in user | 200 | RES-PURPOSE-1 |
| GET | `/{id}` | owner only, every role | 200 | RES-VIEW-1, RES-VIEW-2, RES-VIEW-10, RES-VIEW-11, RES-PURPOSE-17 |
| PATCH | `/{id}` | owner, or any admin | 200 | RES-PATCH-1 to RES-PATCH-13, RES-PURPOSE-17 |
| GET | `/{id}/owner-device-access` | owner, or any admin; the owner's visible device ids only to an admin on another user's reservation | 200 | RES-PATCH-16 |
| DELETE | `/{id}` | owner, or any admin | 204 | RES-CANCEL-1 to RES-CANCEL-5 |
| PUT | `/{id}/release` | owner, or any admin | 200 | RES-RELEASE-1 to RES-RELEASE-4, RES-PURPOSE-17 |
| PUT | `/{id}/long-running` | owner only, every role; `PENDING` or `ACTIVE` only | 200 | RES-LONGRUN-1 to RES-LONGRUN-4, RES-LONGRUN-6, RES-LONGRUN-8 |
| DELETE | `/{id}/long-running` | owner only, every role; `PENDING` or `ACTIVE` only | 200 | RES-LONGRUN-1, RES-LONGRUN-2, RES-LONGRUN-4 to RES-LONGRUN-6, RES-LONGRUN-8 |
| PATCH | `/{id}/purpose-category` | owner, or any admin | 200 | RES-PURPOSE-1, RES-PURPOSE-2, RES-PURPOSE-3, RES-PURPOSE-17 |
| GET | `/{id}/activity` | owner, or any admin | 200 | RES-ACTIVITY-7, RES-ACTIVITY-8, RES-ACTIVITY-9 |
| GET | `/{id}/fork` | owner, or any admin | 200 | RES-FORK-4, RES-FORK-5, RES-FORK-10 |
| PUT | `/{id}/fork/canvas` | owner, or any admin; ACTIVE only; an admin's draft of another user's reservation names only devices the owner can see | 200 | RES-FORK-4, RES-FORK-6, RES-FORK-10, RES-FORK-26 |
| POST | `/{id}/fork/save` | owner, or any admin; ACTIVE only | 200 | RES-FORK-4, RES-FORK-6, RES-FORK-7, RES-FORK-8, RES-FORK-10, RES-FORK-24, RES-FORK-26, RES-ACTIVITY-10 |
| GET | `/{id}/fork/versions/{vid}` | owner, or any admin | 200 | RES-FORK-4, RES-FORK-10 |
| POST | `/{id}/fork/versions/{vid}/restore` | owner, or any admin; ACTIVE only | 200 | RES-FORK-4, RES-FORK-6, RES-FORK-9, RES-FORK-10, RES-FORK-26 |
| GET | `/{id}/wiring-status` | owner, or any admin | 200 | RES-FORK-4, RES-FORK-18 |
| POST | `/{id}/wiring/retry` | owner, or any admin; not `PENDING` or `PENDING_PROVISION` | 200 | RES-FORK-4, RES-FORK-18 |
| GET | `/admin/purpose-review` | admin | 200 | RES-PURPOSE-9, RES-PURPOSE-14, RES-PURPOSE-15, RES-PURPOSE-17 |
| POST | `/admin/purpose-review/{id}/accept` | admin | 200 | RES-PURPOSE-10, RES-PURPOSE-14, RES-PURPOSE-17 |
| POST | `/admin/purpose-review/{id}/dismiss` | admin | 200 | RES-PURPOSE-11, RES-PURPOSE-14, RES-PURPOSE-17 |
| POST | `/admin/purpose-review/{id}/classify` | admin | 200 | RES-PURPOSE-13, RES-PURPOSE-14 |
| POST | `/admin/purpose/backfill` | admin | 200 | RES-PURPOSE-12, RES-PURPOSE-14 |
| GET | `/reports/utilization`, `/reports/utilization.csv` | admin | 200 | none here; belongs to `operations-and-observability.md` |

The fork and wiring routes answer with the body cabling or execution returned. The
`GET /` query parameters are `skip` (default 0), `limit` (1 to 500, default 50),
`all`, `sort_by`, `sort_dir`, `search`, `status` (repeatable), `purpose_category`,
`starts_after`, `starts_before`, `ends_after`, `ends_before`, and `id` (repeatable,
RES-LIST-16); it answers
`{items, total, skip, limit}`, each item carrying its `activity` figures
(RES-ACTIVITY-11), which every other route answers null. `GET /calendar` takes `range_start`, `range_end`, and
optionally `status` (repeatable) and `device_id`. `POST /availability` takes the body
`{device_ids, start_time, end_time, exclude_reservation_id}` and answers
`{start_time, end_time, devices}` (RES-AVAIL-1, RES-AVAIL-2).

## 6. Events

Every event goes to the NATS JetStream stream `HERD_RESERVATIONS` through the outbox
(RES-EVENT-1); the producer is always the reservations service.

| Subject | Producer | Staged when | Consumers | Payload keys | Rules |
|---|---|---|---|---|---|
| `herd.reservations.created` | reservations | a row lands `ACTIVE` (create, scheduled activation, provision-result success) | execution, notifications, integration | `event`, `reservation_id`, `user_id`, `device_ids`, `topology_id`, `topology_type`, `start_time`, `end_time`, `purpose_category` | RES-CREATE-13, RES-CREATE-14, RES-SWEEP-1, RES-DYN-7 |
| `herd.reservations.provision_requested` | reservations | a dynamic-carrying row is ready for its instances | execution | `event`, `reservation_id`, `user_id`, `device_ids`, `topology_id`, `topology_type`, `dynamic_requests` (`id`, `template_id`), `purpose_category` | RES-DYN-4, RES-DYN-5 |
| `herd.reservations.failed` | reservations | any transition into `FAILED` | execution, notifications (since #1077), integration | `event`, `reservation_id`, `user_id`, `device_ids`, `topology_id`, `topology_type`, `purpose_category` | RES-CREATE-15, RES-DYN-8, RES-SWEEP-3, RES-SWEEP-6 |
| `herd.reservations.cancelled` | reservations | a winning cancel | execution, notifications, integration | as `failed`; `user_id` is the owner | RES-CANCEL-5 |
| `herd.reservations.completed` | reservations | a winning release or auto-complete | execution, notifications, integration | as `failed`; `user_id` is the owner (also on an admin's release) | RES-RELEASE-4, RES-SWEEP-4 |
| `herd.reservations.updated` | reservations | a successful PATCH | execution, notifications, integration | `event`, `reservation_id`, `user_id` (the owner, also on an admin's edit), `device_ids`, `added_device_ids`, `removed_device_ids`, `end_time_changed`, `end_time`, `purpose_category` | RES-PATCH-13 |
| `herd.reservations.expiring_soon` | reservations | the reminder cycle | notifications, integration | `event`, `reservation_id`, `user_id`, `device_ids`, `end_time`, `purpose_category` | RES-SWEEP-9 |
| `herd.reservations.wiring_refused` | reservations | a refusal record whose reason differs from the stored one | notifications | `event`, `reservation_id`, `user_id`, `reason`, `retrying` | RES-FORK-23 |
| `herd.reservations.wiring_unblocked` | reservations | a stored refusal cleared because cabling's fork now exists | notifications | `event`, `reservation_id`, `user_id` | RES-FORK-25 |
| `herd.reservations.wiring_changed` | reservations | fork save, activation after fork create, sweep heal, removed-device prune | execution | `event`, `reservation_id`, `fork_version`, `released`, `built` (both null on a heal) | RES-FORK-3, RES-FORK-8, RES-FORK-13, RES-FORK-16, RES-EVENT-2, RES-EVENT-3 |

Integration delivers an event only to webhooks subscribed to its name, and only the six
names `created`, `updated`, `cancelled`, `completed`, `failed`, and `expiring_soon` can
be subscribed, so `provision_requested`, `wiring_refused`, `wiring_unblocked`, and
`wiring_changed` reach no webhook. What each consumer does with an event is specified in that consumer's
area.

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/internal/{id}` | `X-Internal-Token` | execution (event corroboration), inventory (apply scheduler), ai-orchestrator (idle-conversation sweeper) | `{id, status, is_active, start_time, end_time, purpose_classification_pending}` | RES-INTERNAL-1, RES-INTERNAL-2, RES-INTERNAL-6, RES-INTERNAL-7 |
| GET | `/internal/active?user_id&device_id` | `X-Internal-Token` | inventory (reservation-owner widening) | `{owns_active}` | RES-INTERNAL-1, RES-INTERNAL-3 |
| GET | `/internal/active-users?device_id` | `X-Internal-Token` | notifications (health fan-out) | list of user ids | RES-INTERNAL-1, RES-INTERNAL-4 |
| GET | `/internal/held-devices?user_id` | `X-Internal-Token` | inventory (instance-device visibility grant) | `{device_ids}` | RES-INTERNAL-1, RES-INTERNAL-8 |
| GET | `/internal/by-topology/{topology_id}` | `X-Internal-Token` | cabling (topology edit lock and delete guard) | list of `{id, user_id, topology_id, status, end_time}` | RES-INTERNAL-1, RES-INTERNAL-5 |
| GET | `/internal/by-device/{device_id}` | `X-Internal-Token` | inventory (device delete guard, config restore, a schedule's `reservation_id`), execution (`POST /execute`'s `reservation_id`) | list of `{id, user_id, device_id, status, end_time}` | RES-INTERNAL-1, RES-INTERNAL-5 |
| POST | `/internal/names` | `X-Internal-Token` | notifications (a text that names a reservation), inventory (device delete guard, config restore), cabling (topology restore and save) | list of `{id, user_id, owner_name, purpose, device_ids}` | RES-INTERNAL-1, RES-INTERNAL-9 |
| POST | `/internal/{id}/provision-result` | `X-Internal-Token` | execution | `{reservation_id, status, applied}` | RES-INTERNAL-1, RES-DYN-6, RES-DYN-7, RES-DYN-8 |

## 8. Features

### 8.1 Create a reservation

**What it does.** A user picks devices they can see, a time window, and optionally a
purpose, a purpose category, a parent topology, and dynamic instances. HERD books it
now (it goes live within seconds) or, when the start is in the future, holds the window
and starts it at the start time.

**Surfaces.** User interface `frontend/src/components/reservations/CreateReservationModal.tsx`;
route `POST /` (body `ReservationCreate` in `services/reservations/app/schemas/reservation.py`).
The status a new booking starts in is RES-CREATE-12 to RES-CREATE-16 (section 4).

**Rules.**

- **RES-CREATE-1.** `device_ids` holds at most 200 entries; duplicates are dropped
  before anything else runs. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationCreate`, `_dedupe_preserve_order`) \
  Pinned by: `services/reservations/tests/test_schema_bounds.py` (`test_device_ids_over_cap_rejected`); `services/reservations/tests/test_reservations.py` (`test_create_reservation_duplicate_device_ids`)
- **RES-CREATE-2.** A booking must name at least one device or one dynamic request. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`require_device_or_dynamic`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_neither_device_nor_dynamic_request_422_wording`)
- **RES-CREATE-3.** `end_time` must be strictly after `start_time`. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`end_after_start`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_end_equals_start`)
- **RES-CREATE-4.** A `start_time` more than `RESERVATION_START_GRACE_SECONDS` (default
  300) before now is refused; with a grace of 0 any start earlier than now is refused and
  a start of exactly now passes. A negative grace stops the service at startup
  (RES-CONFIG-1). \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`validate_window`); `services/common/herd_common/reservation_window.py` (`check_start_bounds`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_rejects_past_start`); `services/reservations/tests/test_start_ahead_bound.py` (`test_the_past_and_duration_refusals_keep_their_wording`); `services/reservations/tests/test_settings_bounds.py` (`test_a_grace_loaded_as_zero_refuses_a_start_before_now_and_accepts_now`)
- **RES-CREATE-5.** A window longer than `RESERVATION_MAX_DURATION_SECONDS` (default 30
  days) is refused; 0 disables the cap. A window of exactly the cap passes. PATCH applies
  the same check (RES-PATCH-5). A negative cap stops the service at startup
  (RES-CONFIG-1). \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`validate_window`, `check_max_duration`); `services/common/herd_common/reservation_window.py` (`check_duration`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_rejects_overlong_duration`); `services/reservations/tests/test_start_ahead_bound.py` (`test_the_past_and_duration_refusals_keep_their_wording`); `services/reservations/tests/test_settings_bounds.py` (`test_a_duration_cap_loaded_as_zero_accepts_a_window_of_any_length`, `test_a_duration_cap_loaded_as_one_second_refuses_two_and_accepts_one`)
- **RES-CREATE-6.** `purpose` is at most 2000 characters. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationCreate`) \
  Pinned by: `services/reservations/tests/test_schema_bounds.py` (`test_purpose_over_cap_rejected`)
- **RES-CREATE-7.** A non-admin may book only devices inventory reports visible to them;
  any other device refuses the whole booking with 403. Admins skip the check. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`create_new_reservation`, `_fetch_visible_device_ids`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_non_admin_invisible_device_rejected`, `test_create_reservation_admin_skips_visibility`)
- **RES-CREATE-8.** When inventory's visible-devices lookup errors, answers non-200, or
  answers a misshapen body, the router skips the RES-CREATE-7 pre-check (by decision,
  docstring of `_fetch_visible_device_ids`), but the booking still cannot include an invisible
  device: the device fetch of RES-CREATE-9 goes through inventory's
  `POST /devices/batch`, which omits every device outside a non-admin's visibility and
  fails closed, so such a device is refused as not found (422). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_fetch_visible_device_ids`); `services/reservations/app/services/reservation_service.py` (`_fetch_devices`); `services/inventory/app/routers/devices.py` (`get_devices_batch`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_visibility_fetch_failure_allows`, `test_create_visibility_precheck_still_skips_on_a_misshapen_answer`); `services/reservations/tests/test_coverage_gaps.py` (`test_visible_devices_non_200_logs_and_fails_open`); `services/reservations/tests/test_reservation_service_unit.py` (`test_fetch_devices_missing_from_batch_raises_value_error`); `services/inventory/tests/test_devices.py` (`test_batch_non_admin_gets_only_visible_with_passwords_redacted`)
- **RES-CREATE-9.** Every requested device must exist in inventory, read in one batch
  call with the caller's JWT; a missing device refuses the booking with 422, and an
  unreachable inventory fails closed with 503. So does a 200 whose body does not parse
  (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit) or is not
  the declared shape (an object holding an `items` list of device records, each with a
  UUID string `id`, a known `topology_type`, string `name` and `status`, and a boolean
  `exclusive` when present): 503 `Inventory service returned an answer that could not
  be read`, and nothing is written (issue #1577). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_fetch_devices`, `_read_device_batch`, `_usable_device_record`, `create_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_fetch_devices_missing_from_batch_raises_value_error`); `services/reservations/tests/test_reservations.py` (`test_inventory_unreachable_returns_503`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_create_answers_503_for_a_device_batch_it_cannot_use`, `test_create_books_with_a_usable_device_batch`)
- **RES-CREATE-10.** All booked devices must share one topology type (physical and
  cloud never mix); a dynamic-only booking is `CLOUD`. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_mixed_topology_type_rejected`); `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_only_booking_lands_pending_provision_cloud`)
- **RES-CREATE-11.** A booking that starts now (within the grace) requires every
  exclusive device to be `AVAILABLE` and every non-exclusive device to be `AVAILABLE` or
  `RESERVED` at request time. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_device_not_available`); `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_non_exclusive_reserved_ok`)
- **RES-CREATE-17.** Once a create lands `ACTIVE`, the fork is created best-effort
  (RES-FORK-1); its failure never changes the response. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_create_reservation_fork_best_effort`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_invokes_fork_when_topology_present`, `test_fork_best_effort_swallows_exhausted_retries`)
- **RES-CREATE-18.** `owner_name` is copied from the JWT `username` claim at creation
  and never refreshed. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`create_new_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_owner_name_in_list`)
- **RES-CREATE-19.** A `start_time` later than now plus
  `RESERVATION_MAX_START_AHEAD_SECONDS` (default 31536000, 365 days) is refused with 422, a
  validation list whose message is `Value error, start_time is too far in the future (more
  than <bound> after now)`: the bound in days when it is a whole number of days
  (`365 days`, `1 day`), otherwise in seconds (`90000s`). A start of exactly now plus the
  bound passes; one microsecond later is refused. The start is judged by the instant it
  names (an offset converted, a naive value taken as UTC) against the same `now` as
  RES-CREATE-4, and the check runs after RES-CREATE-4 and before RES-CREATE-5, so a
  window both too far ahead and too long gets this message. `0` disables the bound; a
  negative or non-integer value stops the service at startup; any positive value is
  honored as written, so a bound shorter than the grace leaves only near-immediate
  starts. Only create is judged: PATCH cannot change `start_time` (a `start_time` in a
  PATCH body is ignored), so a reservation that already starts beyond the bound stays
  readable, editable, and cancellable. The v1 facade creates through `POST /` and
  gets the same refusal; the AI commit makes the same check before it writes anything
  (AI-COMMIT-2 in `ai-features.md`) and answers the sentence alone. The bound is server-side only: the create form sets
  no date-picker maximum (issue #1556). \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`validate_window`); `services/common/herd_common/reservation_window.py` (`check_start_bounds`, `start_ahead_text`); `services/reservations/app/config.py` (`Settings`) \
  Pinned by: `services/reservations/tests/test_start_ahead_bound.py` (`test_the_bound_accepts_exactly_now_plus_the_bound_and_refuses_anything_later`, `test_the_default_bound_is_365_days`, `test_the_boundary_is_judged_by_the_instant_in_every_written_form`, `test_zero_disables_the_bound_up_to_the_end_of_the_calendar`, `test_a_bound_larger_than_a_timedelta_can_hold_refuses_nothing`, `test_validation_reads_the_clock_once_for_both_start_checks`, `test_a_bound_shorter_than_the_grace_still_allows_a_start_now`, `test_the_refusal_names_whole_days_in_days_and_anything_else_in_seconds`, `test_a_start_past_the_bound_in_an_over_long_window_gets_the_future_wording`, `test_a_negative_or_non_integer_setting_stops_startup`, `test_zero_and_positive_integers_are_taken_as_written`, `test_create_at_the_bound_is_201_and_one_second_past_is_422_storing_nothing`, `test_create_names_a_configured_bound_and_zero_disables_it`, `test_a_reservation_already_beyond_the_bound_stays_readable_editable_cancellable`); `services/reservations/tests/test_reservation_create_utc.py` (`test_the_past_grace_and_the_start_ahead_bound_are_judged_by_the_instant`, `test_a_start_past_the_bound_is_refused_in_every_form`); `tests/integration/test_reservation_start_ahead.py` (`test_a_start_past_the_bound_is_refused_and_one_inside_is_booked`)
- **RES-CREATE-20.** `start_time` and `end_time` are each taken as the instant they name,
  once, in the request schema: a value with an offset is converted to UTC and a value
  without one is taken as UTC, never as the host's zone. That aware UTC value is all any
  later step sees: the order check (RES-CREATE-3), the past grace (RES-CREATE-4), the
  duration cap (RES-CREATE-5), the start-ahead bound (RES-CREATE-19), the starts-now
  decision (RES-CREATE-12 to RES-CREATE-14), the conflict check (RES-CONFLICT-1), and the
  stored row, so one instant gets the same answer, the same stored value, and the same
  event in every written form, the two fields in the same form or not. A value whose
  instant has no UTC equivalent (an offset near year 1 or year 9999) is 422, a validation
  list located at the field whose message is `<field> must fall between
  0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC`, never a
  500. The v1 facade forwards the times as written (INTEG-FACADE-3 in `integration.md`),
  so its creates follow this rule too. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationCreate`, `as_utc_instant`, `request_utc_instant`); `services/common/herd_common/reservation_window.py` (`window_instant`, `UTC_RANGE_TEXT`); `services/common/herd_common/timeutil.py` (`to_utc_instant`) \
  Pinned by: `services/reservations/tests/test_reservation_create_utc.py` (`test_schema_converts_each_field_in_every_form_to_its_utc_instant`, `test_a_naive_create_time_is_utc_not_the_host_zone`, `test_every_pair_of_forms_is_judged_by_the_instants`, `test_the_past_grace_and_the_start_ahead_bound_are_judged_by_the_instant`, `test_a_create_time_with_no_utc_equivalent_is_a_validation_error`, `test_an_end_time_at_the_edge_of_the_utc_range_is_accepted`, `test_a_scheduled_create_answers_and_stores_the_instant_in_every_form`, `test_a_start_now_in_every_form_takes_the_start_now_path`, `test_a_start_past_the_bound_is_refused_in_every_form`, `test_the_conflict_check_is_judged_by_the_instant_in_every_form`, `test_route_answers_422_for_a_create_time_with_no_utc_equivalent`); `tests/integration/test_reservation_lifecycle.py` (`test_a_start_now_with_no_offset_is_booked_as_utc`)
- **RES-CREATE-21.** A create or a `PATCH /{reservation_id}` whose `purpose` holds a NUL
  character, anywhere in the string, answers 422 with one item `{"type":
  "text_holds_nul", "loc": ["body", "purpose"], "msg": "Value holds a NUL character,
  which no database column takes"}` before the route runs, and stores or changes
  nothing; so does the list's `search` and the purpose review's `category` filter, at
  `["query", "<name>"]`, before any query. PostgreSQL refuses a NUL in
  `reservations.purpose` and in a bound value it compares (SQLSTATE 22021); before
  issue #1764 each answered 500. A `purpose_category` is held to the configured
  taxonomy before any write or query and needs no such rule. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationCreate`, `ReservationUpdate`); `services/reservations/app/routers/reservations.py` (`get_my_reservations`); `services/reservations/app/routers/purpose_review.py` (`list_purpose_review`); `services/common/herd_common/column_text.py` (`ColumnText`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`) \
  Pinned by: `services/reservations/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_create_with_a_nul_purpose_is_a_422_and_stores_nothing`, `test_an_update_with_a_nul_purpose_is_a_422`, `test_a_filter_holding_a_nul_is_a_422_naming_it`)
- **RES-CREATE-22.** The create form opened from the topology editor's Reserve Topology
  starts with a window, the AI dialogs' default (`defaultWindowInputs`: one hour to five
  hours after the form mounted, as datetime-local values in the viewer's zone), read
  once at mount, so a first booking needs no typing and nothing later changes a time the
  user entered; opened from New Reservation on the Reservations page it starts empty. A
  create from the editor is followed by a success toast reading `Reservation created`
  that stays until dismissed, with an `Open reservation` button and a `Dismiss` button,
  under the fixed id `reservation-created`, so a later create replaces the earlier toast
  instead of stacking another; Open reservation closes the toast and navigates to the Reservations page, whose detail
  dialog opens on the created reservation (RES-VIEW-6). A create from New Reservation
  keeps the plain `Reservation created` toast. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`, `handleSubmit`); `frontend/src/lib/localDateTimeInput.ts` (`defaultWindowInputs`); `frontend/src/pages/TopologyEditorPage.tsx` (`TopologyEditorInner`); `frontend/src/lib/toastUntilDismissed.ts` (`toastSuccessWithAction`); `frontend/src/components/ui/DismissibleToastText.tsx` (`DismissibleToastText`); `frontend/src/lib/openReservation.ts` (`RESERVATION_CREATED_TEXT`, `OPEN_RESERVATION_LABEL`, `RESERVATION_CREATED_TOAST_ID`, `openReservationState`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`starts with the AI dialogs' default window, one to five hours from now, when asked to prefill`, `starts empty without prefillWindow, as the Reservations page opens it`, `never overwrites a time the user entered, on a later render or a later clock`, `books the prefilled window with no typing and hands the created reservation to onCreated instead of the plain toast`); `frontend/src/test/pages/TopologyEditorPage.HistoryAndSave.test.tsx` (`opens the reserve form with a filled window, and after Create offers Open reservation in a toast that stays`); `frontend/src/test/lib/toastUntilDismissed.test.tsx` (`stays past the default success duration with its action and Dismiss; the action closes it, then runs`, `Dismiss closes it without running the action`, `a second toast under the same id replaces the first instead of stacking, and offers the latest action`, `without an id, two toasts stack`)
- **RES-CREATE-23.** A refused create (422) or edit (400) whose sentence names things by
  id answers the same ids as data beside `detail`, which keeps the sentence unchanged for
  machine readers (the shape of RES-CONFLICT-6; issue #2152): `missing_device_ids`, every
  requested device the caller's batch read left out, for `Device <id> not found in
  inventory` (which names the first); `missing_template_ids`, the one template, for
  `Template <id> not found in inventory`; and `unreachable_edges`, a
  `{source_device_id, target_device_id, reason}` for every edge (a device id is null when
  cabling answered none), for RES-TOPO-3 and RES-PATCH-8, with `wiring_of: "reservation"`
  beside it when the lines are of the reservation's own wiring and not of the topology.
  Every device id is one the caller sent. A device
  that is deleted and one the caller may not see are both only absent from the read, and
  nothing in the answer tells them apart. In practice an admin or superadmin gets
  `missing_device_ids`, for a deleted device: a non-admin who books or adds a deleted or a
  hidden one is refused before the batch read with the 403 of RES-CREATE-7 and RES-PATCH-7, which
  names no device and carries no ids, and gets `missing_device_ids` only when the
  visibility lookup could not be answered (RES-CREATE-8). `missing_template_ids` and
  `unreachable_edges` do not depend on the role. Any other refusal keeps its plain body.
  The create dialog, Edit devices, and the editor's device-set change write
  their own toast from the ids (`refusedByNameText`): how many were not found, with
  `It was deleted, or you cannot see it.`, or how many lines of the topology, or of the
  reservation's wiring, cannot be wired, then at most 5 lines of names and `and <n> more`, a device or template without a name reading
  `Unknown device` or `Unknown template`, never an id. The AI commit names the devices,
  and the two ends of each line, by proposal role (AI-COMMIT-11). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`RefusalNamingIds`, `_fetch_devices`, `_fetch_dynamic_templates`, `_validate_topology_connectivity`); `services/reservations/app/routers/reservations.py` (`_refusal_response`); `frontend/src/lib/reservationRefusal.ts` (`refusedByNameText`); `frontend/src/lib/windowConflictToast.ts` (`toastReservationSaveFailure`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`) \
  Pinned by: `services/reservations/tests/test_refusal_ids_beside.py` (`test_a_create_naming_devices_inventory_leaves_out_lists_them_beside_the_sentence`, `test_an_edit_naming_a_missing_device_lists_it_beside_the_sentence`, `test_a_dynamic_request_naming_a_missing_template_lists_it_beside_the_sentence`, `test_unreachable_edges_name_their_two_devices_beside_the_sentence`, `test_a_refusal_that_names_no_id_answers_its_sentence_alone`); `frontend/src/test/lib/reservationRefusal.test.ts` (`names a device that was not found, without saying whether it is deleted or hidden`, `names a template through its own lookup, else in words`, `names both ends of each line that cannot be wired, and bounds the list`, `is null for any other failure, so the caller shows the server's sentence`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`names a device the server did not find, not by the id in its sentence (issue #2152)`, `names a dynamic template the server did not find, from the list it was picked in (issue #2152)`); `frontend/src/test/components/EditDevicesModal.test.tsx` (`names a device the server did not find, not by its id (issue #2152)`); `tests/integration/test_names_not_ids.py` (`test_a_create_naming_a_deleted_device_answers_its_id_beside_the_sentence`)
- **RES-CREATE-24.** A reservation keeps, with each device it holds, the name the device
  had when it joined the reservation (`reservation_devices.device_name`, issue #2150), so
  that the device still has a name after it is deleted, as execution deletes every
  instance device when its reservation ends. The name is written in the transaction that
  writes the membership, from the device record the writer already read, so only an owner's
  edit that takes devices off and adds none makes a call for it, when a device it keeps
  has no name (a call that fails names nothing), and it is one the reservation's owner could read then: a create stores
  what the owner's own token read (RES-CREATE-9); a device edit stores the name of each
  ADDED device, which the owner can see whoever edits (RES-PATCH-7); and the attach of
  instance devices (RES-DYN-11), which reads as the system, stores a name only from a
  record with a `request_id`, the one kind of device inventory shows its reservation's
  owner through the reservation (INV-VIS-9). It is never
  refreshed: a device that stays in the reservation keeps the name it joined with, whatever
  it is renamed to. Only a missing name is filled in, by the owner's own edit of the device
  set (not by an admin's, whose read says nothing of what the owner may still see, and not
  for a device hidden from the owner by now) or by RES-SWEEP-12. A device an edit removes takes its name with it. The name is stored as
  inventory gave it, never trimmed; a name that is not a string, is empty or only white
  space, holds a NUL, or is longer than 255 characters is not stored, nor is the id in its
  place. The column is null, "not known", for such a name, for a device whose record could
  not be read, and on a row written before migration 0026, which fills in nothing, or by a
  replica of the release before it, whose own device edits leave the names of the devices
  they keep in place. \
  Enforced in: `services/reservations/app/models/reservation.py` (`ReservationDevice`, `Reservation`, `usable_device_name`, `DEVICE_NAME_MAX_LENGTH`); `services/reservations/app/services/reservation_service.py` (`create_reservation`, `update_reservation`, `apply_provision_result`, `_device_names`, `_names_for_nameless`, `_judged_as_system`) \
  Pinned by: `services/reservations/tests/test_device_set_change_sight.py` (`test_the_owners_removal_names_only_a_nameless_device_they_can_read`, `test_an_admins_removal_names_nothing`, `test_a_kept_hidden_device_with_no_name_stays_nameless_through_an_add`); `services/reservations/tests/test_kept_device_names.py` (`test_only_a_name_the_column_takes_is_kept_and_as_given`, `test_create_stores_each_devices_name`, `test_an_edit_names_the_added_device_and_keeps_the_name_a_device_joined_with`, `test_only_the_owners_own_edit_names_a_kept_device_that_has_no_name`, `test_an_admins_edit_stores_no_name_the_owner_could_not_read`, `test_the_attach_names_instance_devices_only`, `test_the_scan_sees_a_write_past_the_two_methods`, `test_the_scan_passes_a_read_and_a_write_through_the_methods`, `test_no_writer_goes_past_the_methods_that_take_the_names`); `services/reservations/tests/test_reservation_device_name_migration.py` (`test_upgrade_adds_one_nullable_column_every_existing_row_reads_null`, `test_a_replica_of_the_release_before_writes_the_upgraded_table`, `test_offline_sql_on_postgres_is_one_add_and_one_drop`); `services/reservations/tests/test_kept_device_names_live_pg.py` (`test_an_edit_keeps_a_kept_devices_row_and_stores_the_widest_name`); `tests/integration/test_dynamic_resources.py` (`test_an_ended_reservation_names_its_torn_down_instance_device`)

**Out of scope.** The AI-generated "commit a proposal" flow that creates a topology and
then a reservation lives in ai-orchestrator (`ai-features.md`). The create modal's live
purpose suggestion is an ai-orchestrator call (`ai-features.md`).

### 8.2 Conflict detection

**What it does.** Two reservations can never hold the same exclusive device over
overlapping time. Shared (non-exclusive) devices can be booked by anyone at any time.

**Surfaces.** Routes `POST /` and `PATCH /{id}`; `POST /availability` answers the same
check ahead of a booking (section 8.18).

**Rules.**

- **RES-CONFLICT-1.** A requested exclusive device conflicts with any other reservation
  holding it in `PENDING`, `PENDING_PROVISION`, or `ACTIVE` whose window overlaps the
  requested one; the booking is refused with 409, whose body is RES-CONFLICT-6's. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_check_conflicts`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_conflict_detection`); `services/reservations/tests/test_reservation_service_unit.py` (`test_check_conflicts_pending_provision_visible`, `test_check_conflicts_cancelled_not_conflicting`)
- **RES-CONFLICT-2.** Windows are half-open: a reservation ending at T and one starting
  at T do not conflict. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_check_conflicts`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_adjacent_reservations_allowed`, `test_create_reservation_exact_time_overlap`)
- **RES-CONFLICT-3.** Non-exclusive devices are never conflict-checked. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_check_conflicts`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_non_exclusive_device_no_conflict`, `test_mixed_exclusive_non_exclusive`)
- **RES-CONFLICT-4.** Four writers create or widen a reservation's hold on a device: a
  create (every requested device over the requested window), a PATCH that adds devices
  (the added devices over RES-PATCH-9's window), a PATCH that extends the end time
  (every device the reservation holds over the added span, RES-PATCH-4), and a
  successful provision result attaching a dynamic booking's instance devices (the
  reported devices over the reservation's whole window, RES-DYN-11). Each passes one
  gate, `_claim_device_windows`, after every inventory and cabling call it makes (but
  the one of RES-FORK-27, by an edit of an `ACTIVE` reservation's devices, which comes last) and
  before its first conflict read: one transaction-scoped Postgres advisory lock per
  distinct device that any of its claims names, all taken in one pass in ascending
  order of the device id's text, then each claim's conflict check, then the write, and
  the locks release only when its transaction commits or rolls back. A PATCH that both
  extends and adds takes the union in that one pass. Every device is locked, exclusive
  or not. So two writers that share a device serialize on it: the second reads the
  ledger only after the first committed (or rolled back), and refuses a window the
  first now holds, so no race among these writers leaves two reservations in
  RES-CONFLICT-1's statuses holding one exclusive device over overlapping windows (two
  edits of one reservation are RES-PATCH-15's). The exclusive flags each writer judges
  by are read before the locks; a flag changed in between is RES-CONFLICT-10's. The
  order is: device locks in ascending order, then at most one reservation row lock,
  the writer's own. It
  cannot deadlock: a writer waiting on a device lock holds only locks of devices
  earlier in the order, and takes no row lock until it holds all of them; after that
  a create writes only rows of its own new reservation, which no other transaction
  can see, a PATCH locks only its own reservation's row (RES-PATCH-15), and the
  provision result locks only its own reservation's row (its status compare-and-swap,
  then the device memberships it inserts under that row), none of which a writer
  waiting on a device lock holds: each takes its row lock only after every device lock
  it takes, and no transaction that holds a reservation row's lock (a PATCH, a status
  transition, a cancel, a release, the sweep) takes a device lock after it. So a
  provision result and a PATCH or a create that share a device serialize on its lock,
  and the one that waits holds no row lock the other needs. A PATCH that only changes
  the purpose, shortens or keeps the end, or removes devices takes no device lock. A
  create's
  locks release at its first commit, which writes the row. No write of a device's status takes them (RES-HOLD-14), so no
  booking waits for inventory to answer another one's. On SQLite the lock is a
  no-op. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_claim_device_windows`, `WindowClaim`, `_acquire_device_locks`, `create_reservation`, `update_reservation`, `apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_two_booking_writers_of_one_device_never_both_hold_it`, `test_an_extend_and_add_edit_holds_both_claims_devices_against_a_create`, `test_random_booking_writers_never_overlap`, `test_a_create_waits_on_the_results_device_lock_and_is_refused`, `test_random_creates_racing_a_provision_result_never_overlap`); `services/reservations/tests/test_instance_device_holds.py` (`test_the_result_locks_its_devices_once_before_its_status_claim`); `services/reservations/tests/test_booking_gate.py` (`test_a_widening_edit_locks_once_after_its_http_calls_and_before_its_checks`, `test_a_create_locks_its_devices_once_after_its_http_call_and_before_its_check`, `test_a_request_refused_twice_answers_the_device_set_refusal_before_the_extension`, `test_an_edit_that_widens_no_hold_takes_no_lock`, `test_a_writer_locks_every_device_it_claims_exclusive_or_not`, `test_only_the_gate_takes_device_locks_or_judges_a_window_for_a_write`, `test_the_scan_fails_each_bypass_by_the_place_it_names`, `test_an_honest_extraction_of_the_gate_call_fails_only_as_the_guard_says`); `services/reservations/tests/test_coverage_gaps.py` (`test_acquire_device_locks_postgres_issues_advisory_locks`); `services/reservations/tests/test_reservation_service_unit.py` (`test_acquire_device_locks_sqlite_noop`); `services/reservations/tests/test_availability_live_pg.py` (`test_a_booking_holding_its_lock_is_judged_once_it_commits`, `test_concurrent_creates_have_one_winner_and_every_loser_names_its_window`)
- **RES-CONFLICT-5.** A committed `PENDING_PROVISION` row blocks a second create for the
  same exclusive device while the first is still flipping inventory. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_check_conflicts`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_pending_provision_blocks_concurrent_create`)

- **RES-CONFLICT-6.** A window conflict on create (RES-CONFLICT-1), on a PATCH that
  adds a device (RES-PATCH-9), or on a PATCH extension (RES-PATCH-4) answers 409
  `{"detail": "<sentence>", "conflicts": [...]}`. `detail` is the sentence of section 9,
  a string, unchanged, naming the refused devices in the order the request listed them,
  because the frontend's `detailText` and the v1 facade (`integration.md`) read it as
  text and still read only it, and the AI commit relays it as its `message`, with the
  proposal roles in place of the ids (AI-COMMIT-11, AI-COMMIT-21). `conflicts` holds one
  entry per refused device in the same order. An admin or a superadmin gets
  `{device_id, free_at, free_at_is_lower_bound, busy}` for every one. Anyone else gets it
  for each device their own read of inventory answered, which a create and an added
  device always are, and `{device_id}` alone for any other: a device their reservation
  holds that the batch of RES-PATCH-4 left out, and each one when that batch failed. The
  fields are: `busy` its runs as `{start_time, end_time}`, `free_at` the end of the last run
  (not the first, when a gap splits the window), and `free_at_is_lower_bound` as
  RES-CONFLICT-7 sets it, the values `POST /availability` answers for that device and
  window (RES-AVAIL-2), with the edited reservation excluded on a PATCH. It names no holder, for any caller. Every other 409 of
  these routes, the lost status guard of RES-PATCH-10 included, keeps its plain body. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_window_conflict_response`, `create_new_reservation`, `update_reservation_by_id`); `services/reservations/app/services/reservation_service.py` (`WindowConflict`, `WindowClaim`, `_assert_no_window_conflicts`); `services/reservations/app/schemas/reservation.py` (`ConflictingDevice`, `ConflictingDeviceWithoutTimes`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_the_answer_equals_a_creates_verdict_for_every_shape_and_status`, `test_the_answer_equals_a_creates_verdict_for_several_devices_at_once`, `test_the_answer_equals_a_patch_adds_verdict`, `test_the_answer_equals_a_patch_extensions_verdict`, `test_a_lost_status_guard_still_answers_its_plain_409`, `test_a_creates_409_says_free_at_is_the_last_runs_end_across_a_gap`, `test_a_patch_adds_409_says_free_at_is_the_last_runs_end_across_a_gap`, `test_a_patch_extensions_409_says_free_at_is_the_last_runs_end_across_a_gap`, `test_a_run_that_reaches_the_reads_edge_is_flagged_in_the_answer_and_the_409`, `test_a_creates_409_flags_free_at_by_the_last_run_alone`); `services/reservations/tests/test_reservation_create_utc.py` (`test_the_conflict_check_is_judged_by_the_instant_in_every_form`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_route_refuses_the_overlapping_extension_in_every_form`); `services/reservations/tests/test_reservation_patch_end_time_live_pg.py` (`test_overlapping_extension_is_refused_in_every_offset_form`); `services/integration/tests/test_facade.py` (`test_a_window_conflict_create_is_relayed_as_its_sentence_alone`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_relays_a_window_conflict_as_its_structured_list`); `frontend/src/test/lib/errors.test.ts` (`shows a window conflict's sentence whatever the conflicts list beside it holds (issue #1939)`); `services/reservations/tests/test_device_set_change_sight.py` (`test_a_later_end_is_refused_for_a_booked_exclusive_device_alone`, `test_a_refusal_over_two_devices_has_an_entry_for_each`, `test_with_no_device_answer_a_later_end_judges_every_device_exclusive`); `tests/integration/test_extension_by_own_record.py` (`test_a_later_end_is_judged_by_the_held_devices_own_record`)
- **RES-CONFLICT-7.** The conflict check of create, both PATCH paths, and the provision
  result, the 409's `conflicts`, and `POST /availability` read one answer,
  `device_holds`, built from at most two statements, neither recursive, each over the
  `reservation_devices` join to `reservations` for the whole device set, never one per
  device, so their count does not grow with the number of devices asked; when a judged
  device carries a dynamic-request id (RES-CONFLICT-9) one more statement,
  `_instance_holding_windows`, over the `reservation_dynamic_requests` join to
  `reservations` for all such devices at once, runs between them, and the devices
  whose request's window overlaps the requested one are named busy too. The first, `_overlapping_device_ids`, is
  the conflict query as it was before issue #1939: the requested devices held by a
  reservation in RES-CONFLICT-1's statuses (the excluded reservation left out) whose
  window overlaps the requested one. It names the busy devices; when it names none,
  nothing else is read, so a free device costs what the conflict check cost before
  #1939. The second, `_holding_windows`, runs only for the devices the first named and
  returns every window of theirs held in those statuses (the excluded reservation left
  out) that intersects the read span `[start_time - H, end_time + H)`, H being
  `RESERVATION_MAX_DURATION_SECONDS` (`holding_read_range`); with the cap at 0, or too
  large for a timedelta, the span has no bounds, and a side whose instant would fall
  outside the datetime range has none. A device is answered busy when the first statement names it and the second
  finds a window of it that overlaps the requested window. The span contains the
  window, so when nothing changes between the two statements a device is answered
  busy exactly when the time-conflict check of a booking of that window would refuse
  it, by construction, given the same reading of which devices are exclusive. Each
  statement reads what was committed when it began (READ COMMITTED), and a holding
  reservation can be cancelled or end between them: create, PATCH-add, and the PATCH
  extension hold the devices' advisory locks across both (RES-CONFLICT-4), so no other
  of those writers books or widens a hold on those devices meanwhile, but
  `POST /availability` takes no device lock. A device the first statement named whose
  windows the second no longer finds overlapping the window is answered free with no
  runs, as a read after the change would answer it. That check is not a booking's only one: RES-CREATE-11's now-check
  runs before it, so a device answered free can still be refused, and one answered
  busy can be refused first for another reason. What the second statement returns is
  bounded by the busy devices (at most 200) and by the span; it never follows a run
  past the span, and the same indexes as the conflict query's are available to it,
  though on a dense ledger Postgres may choose a sequential scan with a hash join
  instead. The windows read are joined into runs (RES-AVAIL-2) by a sort and one pass,
  and inside the span a run is exact: a run that meets the window and ends before the
  span's end ends there in truth, since a window continuing it would start at or
  before that end, inside the span; one that starts after the span's start starts
  there in truth, by the same argument mirrored. Only the last run can reach the
  span's end: when its end is at or past it, `free_at_is_lower_bound` is true and the
  device may or may not be held after `free_at`; when it is false, `free_at` is exact.
  It is always false for a free device and when the span has no end. Only the first run can start at or before the span's
  start, and it may then have begun earlier than its `start_time`; that side carries
  no flag. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_overlapping_device_ids`, `_instance_holding_windows`, `_holding_windows`, `holding_read_range`, `device_holds`, `DeviceHolds`, `held_runs`, `_check_conflicts`, `_WINDOW_HOLDING_STATUSES`) \
  Pinned by: `services/reservations/tests/test_availability_runs.py` (`test_the_helper_equals_a_brute_force_reading_of_the_ledger`, `test_held_runs_case_by_case`, `test_the_read_span_is_the_window_widened_by_the_cap_on_each_side`, `test_the_read_span_is_unbounded_when_the_cap_is_disabled_or_beyond_a_timedelta`, `test_a_side_past_the_datetime_range_is_unbounded_never_an_error`, `test_the_range_read_returns_the_holding_windows_that_intersect_the_span`, `test_at_most_two_statements_read_the_devices_however_many_are_asked`, `test_a_device_named_busy_whose_windows_are_gone_by_the_span_read_is_free`, `test_a_run_of_twenty_thousand_windows_merges_whole_in_start_order`, `test_free_at_is_a_lower_bound_exactly_when_the_last_run_reaches_the_edge`, `test_a_continuation_is_read_when_it_starts_before_the_edge_and_flagged_when_not`, `test_a_first_run_that_starts_at_or_before_the_read_start_may_have_begun_earlier`, `test_a_free_device_is_never_flagged`); `services/reservations/tests/test_instance_device_holds.py` (`test_the_request_read_is_one_statement_and_only_when_a_device_carries_an_id`); `services/reservations/tests/test_availability_routes.py` (`test_the_answer_equals_a_creates_verdict_for_every_shape_and_status`, `test_the_answer_equals_a_creates_verdict_with_dynamic_requests_on_both_sides`, `test_the_answer_equals_a_patch_adds_verdict`, `test_the_answer_equals_a_patch_extensions_verdict`, `test_a_device_named_busy_but_gone_by_the_span_read_is_answered_free`); `services/reservations/tests/test_availability_live_pg.py` (`test_concurrent_creates_have_one_winner_and_every_loser_names_its_window`, `test_runs_chain_through_back_to_back_bookings_on_postgres`, `test_free_at_is_a_lower_bound_exactly_at_the_reads_edge_on_postgres`, `test_the_helper_equals_a_brute_force_reading_of_random_ledgers_on_postgres`)

- **RES-CONFLICT-8.** The user interface reads the window-conflict 409 through ONE
  narrower, `windowConflictDetail`, which checks every field it types (`detail` a string,
  `conflicts` a non-empty list whose entries have a string `device_id` and either a
  `free_at` and run times that name instants and a boolean `free_at_is_lower_bound`, or
  none of those three fields) and answers null
  for anything else, an older server's plain 409 and the v1 facade's relay included, so
  the caller falls back to `errorDetail`, which shows the sentence. Every surface that
  can meet the conflict names each refused device and when it is free again, never who
  holds it: the create dialog lists the refused devices in an alert inside the dialog
  (`Not created: booked in this window`) and toasts `Reservation refused: <n> devices are
  booked in this window` (`1 device is` for one; `bookedInWindowText`); the Edit devices
  save, the end-time edit, and the topology editor's device add before a live commit toast
  `Update refused: <n> devices are booked in this window`, never the server's sentence,
  which names devices by id and is left to the machine readers of RES-CONFLICT-6 (issue
  #2140), followed by one `<device>: busy in this window, free from <time>` line per
  device (`windowConflictLines`), the time in the viewer's zone, `at the earliest`
  appended when `free_at_is_lower_bound` is true. The line of an entry with no times ends
  after `busy in this window`, and names a device the caller has no name for `Hidden
  device`; in the create dialog's list such an entry shows the `Busy` badge and no time.
  The create dialog, the end-time edit,
  and Edit devices name their devices through the shared name source (`useDeviceNames`,
  RES-VIEW-5), so a device outside the DUT listing that the caller may read, such as
  their own instance device or a granted switch, is named too (issue #2141). A device it
  has no name for is named `Unknown device` on such a line, never by its id (issue
  #2140), and in the dialogs' busy lists by the label of RES-VIEW-5 (`Loading name`,
  `Unnamed device`, `Hidden device`, or `Unknown device`), never by its id: the create dialog's window check
  and refused list, the end-time edit's window check, and Edit devices' selected list,
  which carries the busy marks; the AI commit dialog
  asks availability only for devices the proposal names, and an answer must hold exactly
  the devices asked (`answersEachAskedDevice`), so its busy list always has a name. On a line a name goes through `isolated` and `Unknown device`,
  fixed words, takes no isolate, so the caller passes a lookup that answers no name
  (`DeviceNameLookup`) and `windowConflictLines` writes the words. The AI
  commit's refusal reaches its dialog as ai-orchestrator's structured relay of the same
  list (AI-COMMIT-11), and the dialog toasts `Commit refused: <n> devices are booked in
  this window` and the same per-device lines, each device named as the proposal names it
  (AI-UI-7, issue #2140); it also asks availability before the commit (RES-AVAIL-8). \
  Enforced in: `frontend/src/lib/errors.ts` (`windowConflictDetail`, `windowConflictErrorText`, `windowConflictLines`, `DeviceNameLookup`, `bookedInWindowText`, `freeFromText`); `frontend/src/lib/windowConflictToast.ts` (`toastReservationSaveFailure`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`refusedAsBusy`, `nameOf`, `useDeviceNames`); `frontend/src/components/reservations/EditDevicesModal.tsx` (`toastReservationChangeFailure`, `useDeviceNames`); `frontend/src/components/reservations/ReservationStatusTab.tsx` (`toastReservationChangeFailure`, `useDeviceNames`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`); `frontend/src/components/topology-editor/AICommitDialog.tsx` (`nameOf`); `frontend/src/lib/aiCommitFailure.ts` (`windowConflictLines`); `frontend/src/api/reservations.ts` (`answersEachAskedDevice`); `frontend/src/lib/canvasValues.ts` (`UNKNOWN_DEVICE_LABEL`); `frontend/src/lib/deviceLabels.ts` (`HIDDEN_DEVICE_LABEL`); `frontend/src/hooks/useLiveEditCommit.tsx` (`toastReservationSaveFailure`) \
  Pinned by: `frontend/src/test/lib/windowConflict.test.ts` (`windowConflictDetail (issue #1939)`, `reads a well-formed window conflict`, `leads with its own words, then one line per refused device, in the server's order, by name (issue #2140)`, `names no holder and no id: nothing but its own words, names, and times reaches the text (issue #2140)`, `says one device in the singular`, `a device the lookup cannot name reads Unknown device, outside any isolate, never its id`, `isolates a device that is named Unknown device, since a name is operator text`, `counts in the singular and the plural`, `is one line per device, in order, each name isolated`, `keeps an older server's plain 409 sentence`, `toasts the per-device text, breakable anywhere, for a window conflict`, `toasts the server's sentence alone for any other failure`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`a create refused for the window lists the refused devices in the dialog`, `names a busy device the names read lacks Unknown device, never by its id`, `an older server's plain 409 keeps the sentence toast and lists nothing`); `frontend/src/test/components/EditDevicesModal.test.tsx` (`a save refused for the window names each busy device and when it is free, a device it cannot name in words (issue #2140)`, `the selected list names a device the names read lacks Unknown device, busy or not, never by its id (issue #2140)`, `an older server's plain 409 still shows its sentence`); `frontend/src/test/components/ReservationStatusTab.test.tsx` (`a refused extension's toast names each busy device and when it is free, a device it cannot name in words (issue #2140)`, `lists a busy device the names read lacks as Unknown device, never by its id (issue #2140)`); `frontend/src/test/pages/TopologyEditorForkMode.test.tsx` (`a device-set PATCH refused for the window names each busy device by its canvas name and when it frees (issue #1939)`, `a device-set PATCH refused for a device the canvas no longer holds names it Unknown device, never by its id (issue #2140)`); `tests/e2e/test_reservations_topology_name_playwright.py` (`test_a_regular_users_refused_extension_names_the_busy_device`); `frontend/src/test/components/EditDevicesModal.test.tsx` (`the selected list and the refusal toast name a device the listing lacks through the batch read (issue #2141)`); `frontend/src/test/components/ReservationStatusTab.test.tsx` (`names a busy device the listing lacks through the batch read (issue #2141)`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`names a busy granted switch the listing lacks through the batch read (issue #2141)`); `frontend/src/test/lib/windowConflict.test.ts` (`reads an entry of the device_id alone, beside one with its times`, `ends an entry with no times after busy in this window, Hidden device where it has no name`); `frontend/src/test/components/ReservationStatusTab.test.tsx` (`a refused extension's toast says Hidden device, with no time, for an entry that has none`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`lists a refused device whose entry has no times as busy, with no free time`); `tests/e2e/test_extend_hidden_kept_device_playwright.py` (`test_a_later_end_with_a_hidden_device_kept`)

- **RES-CONFLICT-9.** An instance device is held by the booking that requested it from
  the moment it exists (issue #1964). Inventory answers an instance device with the
  dynamic-request id it was created for (`request_id`, `inventory.md` INV-DYN-11); a
  judged (exclusive) device whose request belongs to a reservation in RES-CONFLICT-1's
  statuses, other than the excluded one, is held by that reservation over that
  reservation's window, whether or not the provision result has attached it yet. A
  create, a PATCH-add, and a PATCH extension take the ids from their inventory read
  (`_instance_request_ids`), the provision result from its internal per-device read
  (`_judged_as_system`, RES-DYN-11), `POST /availability` from its own
  (`judged_devices_or_all_exclusive`), so a create or an add of another live booking's
  instance device over an overlapping window is refused with RES-CONFLICT-6's body and
  availability answers it busy, the requesting reservation named to an admin. Its
  window counts once when the result has attached the device. A request whose
  reservation has ended holds nothing, and a device answered without a request id is
  judged by the ledger alone. The extension and availability take the id of a device the
  batch leaves out from the internal per-device read (RES-PATCH-4). A device whose record
  no read of theirs answers is judged exclusive with no request id known, so only the
  ledger is read for it; a device the provision result cannot read is judged the same
  way. A device batch answer whose `request_id` is neither absent, null, nor a UUID
  string is unusable (503, RES-CREATE-9); on the provision result's per-device read
  such an answer leaves that device unread. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`device_holds`, `_instance_holding_windows`, `_instance_request_ids`, `_usable_device_record`, `judged_devices_or_all_exclusive`, `JudgedDevices`, `_judged_as_system`, `create_reservation`, `update_reservation`, `_claim_for_added_devices`, `apply_provision_result`); `services/reservations/app/routers/reservations.py` (`get_availability`) \
  Pinned by: `services/reservations/tests/test_instance_device_holds.py` (`test_an_instance_device_is_held_over_its_requesters_window_while_it_is_live`, `test_an_ended_requester_holds_nothing`, `test_a_window_that_only_touches_the_requesters_is_free`, `test_the_requester_itself_is_never_its_own_holder`, `test_a_shared_instance_device_is_never_busy`, `test_a_device_with_no_known_request_is_judged_by_the_ledger_alone`, `test_an_attached_instance_device_counts_its_requester_once`, `test_a_requesters_window_joins_a_ledger_run_on_the_device`, `test_a_create_of_another_bookings_instance_device_is_refused`, `test_a_create_outside_the_requesters_window_is_kept`, `test_a_create_of_a_shared_instance_device_is_kept`, `test_an_add_of_another_bookings_instance_device_is_refused`, `test_an_extension_over_another_bookings_instance_device_is_refused`, `test_an_inventory_answer_with_a_malformed_request_id_is_unusable`, `test_an_inventory_answer_with_a_null_absent_or_uuid_request_id_is_usable`, `test_the_create_route_answers_the_409_with_the_requesters_run`, `test_availability_answers_the_instance_device_busy_with_its_requester`, `test_a_result_reporting_another_live_bookings_instance_device_fails`, `test_a_result_device_answered_with_a_malformed_request_id_is_unread`); `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_a_create_of_an_instance_device_before_its_result_is_refused`, `test_random_creates_racing_a_provision_result_never_overlap`); `tests/integration/test_dynamic_resources.py` (`test_an_instance_device_is_held_by_its_booking_before_its_provision_result`); `services/reservations/tests/test_device_set_change_sight.py` (`test_a_hidden_instance_device_is_held_by_the_booking_that_requested_it`); `services/reservations/tests/test_prune_spares_booked_devices.py` (`test_a_dynamic_instance_added_again_is_not_in_conflict_with_its_own_reservation`)
- **RES-CONFLICT-10.** A booking writer that judged a device shared reads it again after
  its commit and reports a hold it made over another reservation's when the device has
  become exclusive (issue #1965, the issue's option 2). Each writer (create, PATCH-add,
  the PATCH extension, the provision result) reads the exclusive flags before its
  device locks (RES-CONFLICT-4), so a template made exclusive between that read and
  the lock can leave it judging the device shared and committing over a window another
  writer committed meanwhile. As the writer's last step, after its commit and every
  step it owes after it (a create's inventory status write, activation, and fork; a
  PATCH's added-device hold, removed-device release, and fork prune; the provision
  result's fork), the devices each of its claims judged shared are read again (as RES-PATCH-4 reads them, by the device batch
  with the caller's token and the internal per-device read for one it leaves out; by the
  internal per-device read alone for the provision result); each one now read exclusive that another
  reservation in RES-CONFLICT-1's statuses holds over an overlapping part of the
  claim's window is logged at WARNING, `reservation_exclusive_hold_overlap`, with
  `reservation_id`, `other_reservation_id`, and `device_id`. Nothing is undone and the
  answer (201, 200) is unchanged. A device that still reads shared is never reported;
  a writer that judged every device exclusive reads nothing again; a read again that
  fails, by raising or by leaving devices unread, reports nothing for the devices it
  could not read and logs one WARNING `reservation_exclusive_recheck_failed` with
  `reservation_id` and `device_ids`, those devices' ids, and no `error_class` (a read
  again that raises leaves every device it asked unread). A
  create that ends `FAILED` or loses its activation to a cancel, and a provision
  result that fails or loses its claim, report nothing: the row holds no window. The
  report changes no answer: any other exception raised in it, the ledger lookup's or a
  log call's, is logged once at WARNING as `reservation_exclusive_recheck_failed` with
  a fixed message naming the reservation and the exception's class name, and with
  `reservation_id` and `error_class`, that class name, and nothing else of the
  exception; the writer answers as it would have. A cancellation raised in it propagates, as a
  cancellation does, after every step the writer owes is done. The ledger lookup runs
  in a session of its own on the writer's database, closed before the report returns,
  so it never runs in the writer's transaction and a failed statement leaves the
  writer's session usable. Before the devices are read again the writer's own
  transaction, opened again by its refresh after the commit, is ended and its pooled
  connection given back (RES-POOL-1), so the lookup takes the one connection the
  request then holds and a burst of reports as large as the pool waits for none
  (issue #2013). The writer that commits second is the one that sees the pair: two writers of one
  device serialize on its lock, and one that read the device exclusive judges it under
  the lock and refuses the other's committed window. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_report_overlaps_after_exclusive_flip`, `_report_overlaps`, `_exclusive_read_with_token`, `_exclusive_read_as_system`, `create_reservation`, `update_reservation`, `apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_exclusive_flip_report.py` (`test_a_writer_that_judged_a_device_shared_reports_it_once_it_reads_exclusive`, `test_a_device_that_stays_shared_is_never_reported`, `test_a_writer_that_judged_every_device_exclusive_reads_nothing_again`, `test_a_flipped_device_with_no_overlapping_holder_is_not_reported`, `test_an_ended_reservation_is_not_a_holder`, `test_a_failed_read_again_is_logged_and_the_write_stands`, `test_a_create_that_ends_failed_reports_nothing`, `test_a_create_that_loses_its_activation_to_a_cancel_reports_nothing`, `test_the_provision_result_reads_again_through_the_internal_route`, `test_the_routes_keep_their_answers_when_they_report`, `test_a_report_that_fails_keeps_the_answer_and_every_step`, `test_a_cancelled_report_comes_after_every_step_the_writer_owes`, `test_a_failed_report_leaves_the_route_answer_unchanged`); `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_a_writer_that_read_a_device_shared_reports_the_hold_it_made`, `test_a_report_whose_lookup_fails_leaves_the_writers_session_usable`); `services/reservations/tests/test_one_connection_at_a_time.py` (`test_a_writer_is_in_no_transaction_when_the_reports_lookup_runs`, `test_a_writer_is_in_no_transaction_when_the_report_reads_the_devices_again`); `services/reservations/tests/test_one_connection_at_a_time_live_pg.py` (`test_a_burst_of_writers_as_large_as_the_pool_reports_every_overlap`); `services/reservations/tests/test_device_set_change_sight.py` (`test_the_read_again_after_a_later_end_judges_a_hidden_device_by_its_record`)
- **RES-POOL-1.** A request opens no session of its own while its request session is in
  a transaction, so it never waits for a second pooled connection while it holds a
  first (issue #2013). Each request path that opens one ends its request session's
  transaction first: a create that is `ACTIVE` and an applied successful provision
  result before the fork create, which stores its outcome in sessions of its own
  (RES-FORK-21, and the first wiring event); a PATCH that adds exclusive devices to an
  `ACTIVE` reservation before it reserves them, a write that reads who has them
  (RES-HOLD-14); one that removes devices from such a reservation before the fork prune; every booking writer before the overlap
  report's read again (RES-CONFLICT-10); every path that ends a
  reservation before it archives the fork (RES-HOLD-16); every release of devices, which has
  a session of its own (RES-HOLD-12); `GET /{id}/fork` before it creates a missing
  fork; and Classify now before the classifier (RES-PURPOSE-13). The transaction is
  ended by a commit, after every write of the request is committed, so it writes
  nothing, and the rows already loaded stay loaded. No path sends a statement on its
  request session after that: Classify now reads the suggestion it answers with in one
  more session of its own. A create's status write also ends the transaction before the
  statement on the counter, which has a connection of its own (RES-HOLD-14), and the create
  goes on with its request session. A PATCH ends its transaction earlier, before anything is
  written, in three places, so that no connection is held while another service answers:
  one that extends the end time, before inventory is asked about the devices it holds
  (RES-PATCH-4); one that changes the device set of an `ACTIVE` topology-backed reservation, before it
  reads the fork (RES-PATCH-8); and a regular user's that adds a device, before inventory
  is asked what they can see (RES-PATCH-7), which inventory asks this service about too.
  It goes on to use its request session, and a commit that fails there
  fails the request with nothing changed. `POST /availability` that names a reservation to
  leave out gives its connection back once it has read that reservation, before it asks
  inventory which devices are exclusive (RES-AVAIL-3). After the writes are committed, a commit that fails, on a connection lost meanwhile,
  changes no answer and skips no step; it is logged at WARNING as
  `read_transaction_end_failed` with `error_class`, the class name alone. The
  request may still hold its connection while it waits on other services. \
  Enforced in: `services/common/herd_common/read_transaction.py` (`end_read_transaction`); `services/reservations/app/services/reservation_service.py` (`_end_read_transaction`, `_report_overlaps`, `_release_exclusive_devices_best_effort`, `_hold_added_devices_after_edit`, `create_reservation`, `update_reservation`, `apply_provision_result`); `services/reservations/app/routers/reservations.py` (`get_reservation_fork`); `services/reservations/app/routers/purpose_review.py` (`trigger_purpose_classify`) \
  Pinned by: `services/reservations/tests/test_one_connection_at_a_time.py` (`test_a_writer_is_in_no_transaction_whenever_another_session_is_opened`, `test_a_transaction_that_cannot_be_ended_changes_no_answer_and_skips_no_step`, `test_a_fork_read_that_creates_the_fork_is_in_no_transaction_when_it_stores_the_outcome`, `test_an_on_demand_classification_is_in_no_transaction_when_the_classifier_runs`, `test_a_writer_is_in_no_transaction_when_the_report_reads_the_devices_again`); `services/reservations/tests/test_owed_release.py` (`test_the_request_holds_no_transaction_while_the_release_runs`); `services/reservations/tests/test_one_connection_at_a_time_live_pg.py` (`test_a_burst_of_writers_as_large_as_the_pool_reports_every_overlap`, `test_a_writer_whose_connection_died_after_its_commit_answers_and_reports`, `test_a_request_whose_connection_died_before_its_own_session_step_answers_the_same`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_an_edit_whose_connections_are_lost_while_it_reserves_answers_all_the_same`); `services/reservations/tests/test_device_set_change_by_fork.py` (`test_no_database_connection_is_held_while_the_fork_is_read`); `services/reservations/tests/test_device_set_change_sight.py` (`test_no_database_connection_is_held_while_the_callers_sight_is_read`); `services/reservations/tests/test_device_set_change_sight.py` (`test_no_database_connection_is_held_while_the_held_devices_are_read`)

**Out of scope.** Port-level conflicts between forks are cabling's (`topology.md`,
`provisioning-and-wiring.md`).

### 8.3 Topology-backed creation

**What it does.** A reservation made from a topology is checked against the physical
cabling before it is booked: every drawn connection must have a real path, every device
on the canvas must be part of the booking, and any routing intent must be valid.

**Surfaces.** User interface `frontend/src/components/reservations/CreateReservationModal.tsx`
(Reserve Topology); route `POST /` with `topology_id`, which calls cabling
`POST /topologies/{id}/validate/internal` (section 10).

**Rules.**

- **RES-TOPO-1.** With a `topology_id`, create calls cabling's internal validate route
  with the internal token (not the caller's JWT) and a 20 second timeout; without one,
  no call is made. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`, `_VALIDATE_TOPOLOGY_TIMEOUT_SECONDS`) \
  Pinned by: `services/reservations/tests/test_coverage_gaps.py` (`test_validate_topology_connectivity_uses_20s_timeout`); `services/reservations/tests/test_reservations.py` (`test_create_reservation_validation_skipped_without_topology`)
- **RES-TOPO-2.** A canvas device outside the booking's `device_ids` refuses the booking
  with a structured 422, checked before connectivity. The create dialog names each such
  device, by the device listing and then by the topology's stored canvas, else `Unknown
  device`, never by its id: `Reservation refused: the saved topology holds 1 device this
  booking leaves out`, at most 5 names and `and <n> more`, then `Book it too, or take it
  off the topology and save it first.` (`N devices` and `them` for more than one; issue
  #2242). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`, `TopologyDeviceNotMember`); `frontend/src/lib/topologyKeepsDevice.ts` (`topologyKeepsDeviceOnCreateText`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`topologyDeviceName`) \
  Pinned by: `frontend/src/test/lib/topologyKeepsDevice.test.ts` (`names each device the saved topology holds and the booking leaves out, never by its id`, `is null for any other failure`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`names the topology's device a refused booking leaves out, by the listing and then by the caller's lookup (issue #2242)`); `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`the page hands the booking dialog the device names the stored canvas holds, and none for another id`); `services/reservations/tests/test_reservations.py` (`test_create_reservation_blocked_by_topology_device_not_member`); `services/reservations/tests/test_coverage_gaps.py` (`test_validate_topology_connectivity_membership_checked_before_connectivity`)
- **RES-TOPO-3.** Unreachable edges with no route problem refuse the booking with a 422
  whose `detail` is a string naming at most five edges, with every edge's two devices
  beside it (RES-CREATE-23). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`, `_summarize`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_blocked_by_invalid_topology`); `services/reservations/tests/test_coverage_gaps.py` (`test_validate_topology_connectivity_invalid_edges_and_routes_combined_first_five`)
- **RES-TOPO-4.** Any invalid routing intent refuses the booking with a structured 422
  carrying cabling's raw `invalid_routes`. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`TopologyRoutingIntentInvalid`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_blocked_by_invalid_routing_intent`)
- **RES-TOPO-5.** For a booking that names no revision (RES-TOPO-7), a cabling 404
  (topology gone) is treated as "nothing to validate" and the booking proceeds with that
  `topology_id`. When it activates, cabling creates the
  fork with an empty (null) canvas, so nothing is wired from the missing topology. By
  decision (the comment at the 404 branch of `_validate_topology_connectivity`); see
  section 13. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`); `services/cabling/app/services/fork_service.py` (`_resolve_parent_canvas`) \
  Pinned by: `services/reservations/tests/test_coverage_gaps.py` (`test_validate_topology_connectivity_404_is_noop`)
- **RES-TOPO-6.** Any other cabling status of 400 or above, or a transport error, fails
  closed with 503. So does a 200 whose body does not parse (not JSON, not UTF-8, or
  nested deeper than the decoder's recursion limit) or is not the declared shape (an
  object with a boolean `valid`, `device_ids` a list of strings, and `invalid_edges` and
  `invalid_routes` lists of objects, each list absent or null allowed): 503 `Cabling
  validation returned an answer that could not be read`, and nothing is written (issue
  #1577). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`, `_usable_validation_answer`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_create_reservation_cabling_unreachable_is_503`); `services/reservations/tests/test_coverage_gaps.py` (`test_validate_topology_connectivity_503_from_cabling_raises_runtime`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_create_with_a_topology_answers_503_for_a_validation_it_cannot_use`, `test_create_with_a_topology_books_with_a_usable_validation`)
- **RES-TOPO-7.** A create may name `topology_revision`, the revision of the topology its
  caller saw (TOPO-EDIT-7), beside `topology_id`. It is then booked only when the revision
  cabling's validate answer says it judged is that one. Cabling reads that revision, the
  canvas, and the version that holds it by one statement (TOPO-VAL-16), and the one answer
  is the only read of the topology a create makes, so what is judged is what the caller saw.
  Any other revision, a lower one included, is 409 `{"error": "topology_changed",
  "message": "The topology '<name>' was changed after it was read, so nothing was booked;
  read it again and book what it holds now", "current_revision": <the stored revision>}`. A
  topology that is gone, by cabling's own 404 `Topology not found`, is 409 `{"error":
  "topology_gone", "message": "The topology was deleted after it was read, so nothing was
  booked", "current_revision": null}`; any other 404 is the 503 of RES-TOPO-6. Both come
  before RES-TOPO-2 to RES-TOPO-4: what a changed canvas holds is nothing the caller saw.
  Nothing is written. Every write of a topology moves its revision, a rename included
  (TOPO-EDIT-8), so a booking can be refused that would have been the same; the editor books
  again by itself then (TOPO-UI-43). `topology_revision` is a whole number from 0 to
  2147483647, and needs a `topology_id` (422 otherwise); null is the field left out, and
  without it nothing here applies. By decision (issue #2427). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_topology_connectivity`, `_version_at_the_revision_seen`, `TopologyNotAsSeen`); `services/reservations/app/schemas/reservation.py` (`ReservationCreate`); `services/reservations/app/routers/reservations.py` (`create_new_reservation`) \
  Pinned by: `services/reservations/tests/test_booked_revision.py` (`test_a_topology_still_at_the_revision_named_is_booked`, `test_any_other_revision_is_refused_with_the_stored_one`, `test_a_changed_topology_is_said_to_be_changed_whatever_its_canvas_holds`, `test_a_topology_that_is_gone_is_refused_only_when_a_revision_was_named`, `test_a_404_that_is_not_cablings_own_does_not_say_the_topology_is_gone`, `test_a_booking_that_names_no_revision_is_judged_by_the_canvas_alone`, `test_a_revision_that_can_be_no_topologys_is_a_422`); `services/reservations/tests/test_booked_revision_live_pg.py` (`test_a_save_that_landed_first_refuses_the_booking`, `test_a_topology_deleted_first_refuses_the_booking`)
- **RES-TOPO-8.** When a revision is named and cabling's usable answer says none, or says a
  `revision` that is not a whole number or a `version_id` that is neither null nor a UUID,
  the booking fails closed: 503 `Cabling validation did not say which revision of the
  topology it judged`, one warning with action `cabling_validation_names_no_revision`, and
  nothing is written. While services of two releases run side by side, a reservations with
  this rule and an older cabling refuses so every booking that names a revision and books the
  others as before; an older reservations ignores both the field a caller names and the
  fields cabling adds, and books as it did, so the revision protects nothing until
  reservations is upgraded. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_version_at_the_revision_seen`, `CABLING_JUDGED_NO_REVISION`) \
  Pinned by: `services/reservations/tests/test_booked_revision.py` (`test_an_answer_that_names_no_revision_books_only_a_caller_that_names_none`, `test_a_cabling_that_does_not_judge_books_nothing`); `services/cabling/tests/test_validate_says_what_it_judged.py` (`test_the_answer_only_adds_to_what_an_older_reservations_reads`)
- **RES-TOPO-9.** A booking that names a revision and starts at once has the drawing of that
  revision, whichever step makes its fork. The version cabling judged is stored with the
  booking, in the INSERT that makes the row (`reservations.booked_topology_version_id`,
  migration 0030), and written by nothing else. Every fork create this service sends takes it
  from the row and sends it as `parent_version_id` (TOPO-FORK-2): the create request's own, that
  of a provision result (RES-DYN-4), the sweep's (RES-FORK-14), and that of the first read
  (RES-FORK-5). No step passes a version of its own, and a try made again sends the same one,
  whatever cabling answered before. So a save, a rename, or a restore of the topology between
  the booking and the fork changes nothing the reservation holds. Until the fork is made, a
  device-set change is judged by that version too (RES-PATCH-8). \
  A booking stores no version when it names no revision, when it is scheduled, since its
  drawing is the topology as stored at its start (by decision, issue #2427), and when its
  topology has no version yet, which is one whose canvas was never saved. Its fork is made
  from the topology as it is stored at that moment, and so is that of a row from before
  migration 0030. A write after the judgment, by the topology's owner or an admin (the edit
  lock stops anyone else, TOPO-EDIT-4), is then in the drawing. What puts it right: before
  the start, another save of the topology; after it, a live edit of the reservation's
  drawing. \
  A stored version can be gone when the fork is made. Only the delete of its topology takes a
  version away (cabling prunes none), and that delete is refused while a live reservation
  names the topology (TOPO-DEL-2), so this is a delete that asked before the booking was
  stored. Cabling then refuses the create, and no fork is made of anything else: the
  reservation stays `ACTIVE` with no wiring and the refusal `topology_gone` (RES-FORK-21),
  final (RES-FORK-2), and its owner is told once (RES-FORK-23) and reads on the reservation
  that the topology was deleted and to book again (RES-FORK-22). By decision (issue #2553):
  it is what a create that finds the topology gone answers (RES-TOPO-7), as far as it can be
  said of a reservation that exists already. An empty drawing in its place would show a
  reservation that looks as booked with nothing on it, and nothing would say why. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_version_to_book`, `_fork_create_body`, `create_reservation`, `_wiring_refusal_record`); `services/reservations/app/services/fork_device_set.py` (`device_set_to_send`, `DeviceSet`); `services/reservations/app/models/reservation.py` (`Reservation`); `services/cabling/app/services/fork_service.py` (`_resolve_parent_canvas`) \
  Pinned by: `services/reservations/tests/test_booked_revision.py` (`test_the_version_is_stored_by_the_insert_of_the_booking`, `test_a_booking_that_starts_now_makes_its_fork_from_the_version_judged`, `test_a_scheduled_booking_makes_no_fork_yet`, `test_each_step_sends_the_version_stored`, `test_whatever_cabling_answers_every_later_try_names_the_same_version`, `test_a_reservation_cancelled_while_cabling_answers_is_asked_for_no_other_version`, `test_a_version_that_is_gone_leaves_no_fork_and_tells_the_owner_once`, `test_the_version_is_written_once_and_sent_from_one_place`); `services/reservations/tests/test_booked_revision_live_pg.py` (`test_a_save_between_the_judgment_and_the_fork`, `test_a_save_and_a_booking_at_the_same_moment`, `test_a_second_actor_between_the_booking_and_the_step_that_makes_its_fork`, `test_an_older_version_restored_after_the_booking_is_not_its_drawing`, `test_the_steps_race_for_one_reservation_beside_a_save`); `services/reservations/tests/test_booked_version_migration.py` (`test_the_column_is_added_and_dropped_and_no_row_is_touched`); `tests/integration/test_dynamic_resources.py` (`test_a_booking_with_an_instance_keeps_the_drawing_it_named`)

**Out of scope.** What makes an edge or a route valid is cabling's rule (`topology.md`).

### 8.4 Dynamic requests on a booking

**What it does.** A booking can ask for virtual instances that a hypervisor creates for
it. The reservation waits in `PENDING_PROVISION` until execution reports that every
instance exists, then goes live with the new devices attached; if creation fails, the
reservation fails.

**Surfaces.** User interface `frontend/src/components/reservations/CreateReservationModal.tsx`
(Dynamic instances block); route `POST /` with `dynamic_requests`; internal route
`POST /internal/{id}/provision-result`; event `herd.reservations.provision_requested`.
The transitions are RES-DYN-4 to RES-DYN-9 and RES-SWEEP-6 (section 4); the wait for the
instances is section 8.20.

**Rules.**

- **RES-DYN-1.** Each dynamic request's template must exist in inventory and have
  `template_type` `dynamic`; inventory unreachable fails closed with 503. The template is
  read with the caller's JWT, so a dynamic template hidden from a non-admin
  (`dynamic-resources.md`, DYN-REQ-9) is refused with the same `Template <id> not found in
  inventory` as an unknown id (issue #1053). A 200 whose body does not parse (not JSON,
  not UTF-8, or nested deeper than the decoder's recursion limit) or is not the declared
  shape (an object with a UUID string `id`, a string `template_type`, `hypervisor_id`
  absent, null, or a UUID string, and `name` absent, null, or a string) fails closed with
  503 `Inventory service returned an answer that could not be read` (issue #1577). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_dynamic_requests`, `_fetch_dynamic_templates`, `_usable_template_record`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_unknown_template_422_wording`, `test_dynamic_booking_non_dynamic_template_422_wording`, `test_dynamic_booking_inventory_unreachable_503_wording`); `services/reservations/tests/test_dynamic_gating.py` (`test_hidden_dynamic_template_refused_exactly_like_an_unknown_id`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_a_dynamic_booking_answers_503_for_a_template_it_cannot_use`)
- **RES-DYN-2.** A booking carries at most 50 dynamic requests; the create form's
  `MAX_DYNAMIC_REQUESTS` mirrors the cap. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationCreate`); `frontend/src/lib/dynamicEntries.ts` (`MAX_DYNAMIC_REQUESTS`) \
  Pinned by: `services/reservations/tests/test_schema_bounds.py` (`test_dynamic_requests_at_cap_accepted`, `test_dynamic_requests_over_cap_rejected`); `tests/unit/test_dynamic_request_cap_parity.py` (`test_dynamic_request_cap_is_fifty_on_both_sides`)
- **RES-DYN-3.** Listing a template N times books N instances, one row each; there is
  no dedupe. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_creates_one_row_per_instance`)
- **RES-DYN-10.** After the template checks, each distinct hypervisor of the requested
  templates is read once through inventory's internal route; a disabled hypervisor
  refuses the booking with 422 naming it and its templates, a hypervisor that no longer
  exists with 422, and a check that cannot be answered (no internal token, transport
  error, non-200 other than 404, a body that does not parse, not JSON, not UTF-8, or
  nested deeper than the decoder's recursion limit, or one that is not an object with a
  boolean `enabled` and a `name` that is absent, null, or a string) fails closed with
  503 and the fixed wording of section 9 (issues #1033 and #1577). A hidden template is
  refused before this check, so its hypervisor's name is never revealed. The reads run
  one after another, each with a 10 second timeout, before anything is written, and
  share one deadline, `HYPERVISOR_CHECKS_DEADLINE_SECONDS` (10; issue #2016): 50
  dynamic requests name at most 50 hypervisors, and at t seconds a read the deadline
  holds 10 / t reads, all 50 at 200 milliseconds each. A check not finished by then is
  one that cannot be answered, the same 503, and nothing is written. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_dynamic_requests`, `_fetch_hypervisor_internal`, `HYPERVISOR_CHECKS_DEADLINE_SECONDS`) \
  Pinned by: `services/reservations/tests/test_dynamic_gating.py` (`test_disabled_hypervisor_refused_with_422_naming_it`, `test_a_disabled_hypervisor_without_a_name_is_unnamed_never_its_id`, `test_enabled_hypervisor_books`, `test_each_distinct_hypervisor_is_read_once`, `test_missing_hypervisor_refused_with_422`, `test_unanswerable_hypervisor_check_fails_closed_with_503`, `test_hypervisor_check_without_an_internal_token_fails_closed`, `test_hidden_template_never_reaches_the_hypervisor_check`, `test_the_hypervisor_checks_deadline_is_ten_seconds`, `test_hypervisor_reads_past_their_deadline_fail_closed_with_503`, `test_hypervisor_reads_under_their_deadline_are_unchanged`, `test_a_create_whose_hypervisor_reads_pass_their_deadline_is_503_and_writes_nothing`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_a_dynamic_booking_answers_the_fixed_503_for_a_hypervisor_it_cannot_use`)

**Out of scope.** Instance creation, the instance ledger, keyed destroy, and teardown on
`reservation.failed` or cancel are execution's (`dynamic-resources.md`).

### 8.5 Device holds in inventory

**What it does.** While a reservation holds an exclusive device, inventory shows that
device as `RESERVED`, and it goes back to `AVAILABLE` when the hold ends, unless another
reservation now holds it. A `MAINTENANCE` or `OFFLINE` an admin has set stands, when a hold
begins as when it ends (RES-HOLD-13). No error of a release reaches a caller: every one
runs after the commit. The status is a copy of a fact reservations owns, who has the device,
and it has one writer and one repairer here: every write of it, for a hold that begins and
for one that ends, goes through `write_device_statuses`, which writes what is true at that
moment and cannot be undone by an older write that inventory applies late (RES-HOLD-14); and
the first step of every tick finds what is wrong, in both directions, and writes it again
until inventory has confirmed it (RES-HOLD-13, RES-HOLD-15). So once inventory answers, a
device is `RESERVED` exactly while a reservation in `PENDING_PROVISION` or `ACTIVE` has it,
within one tick as a rule (RES-HOLD-13 has the bound, section 13 the limits).

**Surfaces.** Inventory `POST /devices/status/batch`, `GET /devices/{id}/internal`, and
`POST /internal/devices/batch` (section 10).

**Rules.**

- **RES-HOLD-1.** An exclusive device is held by a reservation in `PENDING_PROVISION` or
  `ACTIVE`; a `PENDING` reservation holds nothing, so cancelling it or editing its
  devices writes no inventory status. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_DEVICE_HOLDING_STATUSES`, `cancel_reservation`, `update_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_hold_invariant.py` (`test_cancel_writes_inventory_only_when_row_held_devices`, `test_patch_add_writes_inventory_only_when_row_holds_devices`, `test_patch_remove_writes_inventory_only_when_row_holds_devices`); `services/reservations/tests/test_reservation_patch_hold.py` (`test_pending_add_accepts_a_device_reserved_now_but_free_in_the_window`)
- **RES-HOLD-2.** Non-exclusive devices are never written to inventory by any
  reservation path. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_judge_owed_devices`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_non_exclusive_device_status_not_changed`, `test_cancel_non_exclusive_skips_status_update`)
- **RES-HOLD-3.** A release never sets a device `AVAILABLE` that a reservation in
  `PENDING_PROVISION` or `ACTIVE` has at that moment, whichever path ended the hold and
  however long ago: it writes `RESERVED` for it, which changes only one that is `AVAILABLE`,
  and logs `release_skipped_device_held`. The reservation that
  owed the release counts too: one put back to `PENDING` may have been claimed again. The
  debt is settled with that, since the holder's own end owes the release anew. Who has the
  device is read after the number of the write is drawn (RES-HOLD-14), so a hold committed
  after that read has the newer write, and its `RESERVED` stands whichever of the two
  inventory applies last. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_owed_devices`, `write_device_statuses`, `_devices_a_reservation_holds`) \
  Pinned by: `services/reservations/tests/test_reservation_hold_invariant.py` (`test_cancel_skips_a_device_another_live_row_holds`, `test_release_skips_a_device_another_live_row_holds`); `services/reservations/tests/test_expiration_hold_invariant.py` (`test_release_skips_device_a_pending_provision_row_holds`); `services/reservations/tests/test_reservation_patch_hold.py` (`test_active_remove_skips_a_device_another_live_row_holds`); `services/reservations/tests/test_owed_release.py` (`test_a_device_a_new_holder_has_is_left_to_it`, `test_a_reservation_that_holds_its_device_again_keeps_it`, `test_a_pending_booking_is_no_holder`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_a_hold_stands_over_a_release_that_was_sent_before_it`, `test_random_runs_end_with_reserved_exactly_where_a_reservation_holds`)
- **RES-HOLD-4.** If the holder lookup itself fails, nothing is written and the release
  stays owed: it is never made without the check. (Until issue #2384 it was, since nothing
  would have repeated it.) \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_owed_devices`, `write_device_statuses`) \
  Pinned by: `services/reservations/tests/test_reservation_hold_invariant.py` (`test_a_release_whose_holder_lookup_fails_writes_nothing_and_stays_owed`); `services/reservations/tests/test_device_status_writes.py` (`test_a_write_whose_read_of_the_holders_failed_sends_nothing_and_is_made_again`)
- **RES-HOLD-5.** Every release is made by one function, which reads each device first: a
  device that cannot be read is neither written nor settled, but left to the next try
  (RES-HOLD-13), and a device inventory answers 404 for, or that is not
  exclusive, is settled with no write. A device record that cannot be read includes a 200 whose body does not parse
  (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit), is not an
  object, or holds an `exclusive` that is not a boolean (issue #1577: a list, a string,
  or null used to answer 500 after the terminal status committed, with nothing released
  and the fork not archived). The scheduled activation takes a device it cannot read for
  exclusive and reserves it. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_owed_devices`, `_judge_owed_devices`, `_fetch_devices_best_effort`, `_DeviceGoneFromInventory`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_cancel_leaves_a_device_it_cannot_read_owed`); `services/reservations/tests/test_reservation_service_unit.py` (`test_release_exclusive_devices_drops_404_fetch_result`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_cancel_owes_the_release_and_archives_the_fork_for_a_record_it_cannot_use`, `test_release_owes_the_release_and_archives_the_fork_for_a_record_it_cannot_use`, `test_a_failed_provision_result_owes_the_release_for_a_record_it_cannot_use`, `test_the_expiration_cycle_completes_and_activates_through_a_record_it_cannot_use`)
- **RES-HOLD-6.** A device inventory has no row for counts as released when setting
  `AVAILABLE`: inventory refuses such a batch whole with a 404 naming the missing ids
  (INV-STATUS-10), and reservations drops them and sends the rest once more, each such
  404 dropping at least one id. A 404 when setting `RESERVED` is a failure, and so is a
  404 that is not that refusal naming only ids it sent (an unreadable body, another
  route's 404). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_update_device_statuses`, `_devices_gone`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_update_device_statuses_404_on_release_is_success`, `test_update_device_statuses_404_on_reserved_still_raises`, `test_update_device_statuses_mixed_batch_404_flips_others_once`); `services/reservations/tests/test_device_status_batch_client.py` (`test_a_release_drops_the_gone_devices_and_frees_the_rest`, `test_a_reserve_of_a_gone_device_fails_after_one_call`, `test_a_404_that_is_not_the_routes_own_refusal_is_a_failure`)
- **RES-HOLD-7.** The path that ended a hold tries its release once, after its commit: a
  cancel, a release, an edit, a failed provision result, a create whose devices were not
  reserved, and each of the sweep's own transitions. When that try fails, it is logged at
  ERROR with the path's action, the change stands, and the release stays owed for the sweep
  (RES-HOLD-13). So a release costs a request at most one read of its devices and one write
  of their status, 10 seconds each, and no wait between tries (the write is sent again
  without the devices inventory answers it does not have, RES-HOLD-6). The write is two
  calls, started together, when another reservation has some of the devices (RES-HOLD-3). It
  can wait for a pooled connection too, up to the pool's 30 seconds each time it needs one,
  and for the counter's row, which every status write holds for one statement
  (RES-HOLD-14). No lock and no connection is held while inventory answers, so a
  booking of one of the devices waits for none of this. A release that gets no connection
  fails like any other try, and stays owed. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_release_exclusive_devices_best_effort`, `write_device_statuses`); `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_cancel_reservation_tries_once_and_logs_when_release_fails`, `test_release_reservation_tries_once_and_logs_when_inventory_fails`); `services/reservations/tests/test_owed_release.py` (`test_a_request_tries_the_release_once`, `test_a_release_holds_no_lock_and_no_connection_while_inventory_answers`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_a_booking_waits_for_nothing_while_inventory_takes_a_release`)
- **RES-HOLD-8.** Without `INTERNAL_API_TOKEN` configured, no inventory status write is
  attempted at all, no release stays owed, and the sweep asks for no status. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_update_device_statuses`, `_judge_owed_devices`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_update_device_statuses_no_token`); `services/reservations/tests/test_device_status_batch_client.py` (`test_without_a_token_no_status_write_is_attempted`); `services/reservations/tests/test_owed_release.py` (`test_without_a_token_nothing_is_written_and_nothing_stays_owed`); `services/reservations/tests/test_device_status_writes.py` (`test_without_a_held_device_or_a_token_nothing_is_asked`)
- **RES-HOLD-9.** Auto-complete releases as every other path does (RES-HOLD-5,
  RES-HOLD-7). A release that fails, or a record that cannot be read, ends neither the tick
  nor the release of another row (issue #1577: a list or null used
  to end the tick after its completions committed, leaving their devices `RESERVED`). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`); `services/reservations/app/services/reservation_service.py` (`_release_exclusive_devices_best_effort`) \
  Pinned by: `services/reservations/tests/test_expiration.py` (`test_expiration_releases_the_exclusive_devices_alone`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_the_expiration_cycle_completes_and_activates_through_a_record_it_cannot_use`)
- **RES-HOLD-10.** Every inventory status write is one call to inventory's
  `POST /devices/status/batch` (INV-STATUS-10) carrying every device of the transition that
  gets the same status, once, so after it either the write is applied to all of them or to
  none; no path
  keeps track of a partly applied write. Only what the sweep repeats is written one
  device at a time (RES-HOLD-13). A retry is a write of its own: it reads anew who has the
  devices and has a number of its own (RES-HOLD-14), so a
  retry after a lost answer converges. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_update_device_statuses`) \
  Pinned by: `services/reservations/tests/test_device_status_batch_client.py` (`test_a_twenty_device_booking_and_its_cancel_each_write_inventory_once`, `test_a_lost_answer_then_a_success_converges_on_every_device_reserved`, `test_duplicate_ids_are_sent_once`); `services/reservations/tests/test_reservation_service_unit.py` (`test_update_device_statuses_success`); `tests/integration/test_device_status_batch.py` (`test_a_booking_holds_and_releases_every_device`)
- **RES-HOLD-11.** A path that tried to reserve devices and then finds its row holding
  nothing leaves them free, whatever its attempts were answered. One that ends its hold
  itself, a create or a scheduled activation whose flip failed, has stored the release of
  the row's devices in that transition (RES-HOLD-12) and tries it once: a write whose answer
  was lost may have reserved them all, and a same-tick predecessor may have left them
  `RESERVED` to this row (issue #898). A failure of that try is logged with the path's action
  (`reservation_provision_revert_failed`, `reservation_activation_revert_failed`) and never
  raised. One that lost its row, or one of its devices, to somebody else (a create or a
  scheduled activation to a cancel, RES-CREATE-16; an edit's added devices to a cancel, an
  auto-complete, or a later edit, RES-PATCH-10) writes nothing more: whoever ended the hold
  owes the release, and a write of this path that has a higher number than that one has read
  that the hold is over (RES-HOLD-14). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`reserve_devices`, `write_device_statuses`, `_lost_activation_race`, `_fail_create_after_its_flip`, `create_reservation`, `_hold_added_devices_after_edit`); `services/reservations/app/tasks/expiration.py` (`_activate_pending_reservation`) \
  Pinned by: `services/reservations/tests/test_device_status_batch_client.py` (`test_a_path_that_holds_nothing_leaves_its_devices_free`, `test_a_status_an_admin_sets_while_the_write_is_on_its_way_stands`, `test_a_lost_write_never_frees_a_device_another_booking_then_holds`, `test_a_failed_flip_leaves_zero_devices_reserved`, `test_a_scheduled_activation_whose_flip_fails_releases_every_device`, `test_a_failed_hold_on_a_row_still_active_releases_nothing`, `test_a_failed_release_is_logged_with_the_paths_action`); `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_flip_failure_releases_the_whole_batch`); `services/reservations/tests/test_expiration_hold_invariant.py` (`test_failed_flip_revert_still_releases_when_a_cancel_won_meanwhile`)
- **RES-HOLD-12.** A release is owed from the moment its hold ends until it is settled
  (issue #2384). `owed_releases` has one row for each reservation and device it is owed for.
  - Written in the transaction that ends the hold. The status compare-and-swap out of
    `PENDING_PROVISION` or `ACTIVE` into any other status writes it for every device of the
    row, shared ones included, since inventory may be the one that is away. An edit
    writes it for the devices it takes off a row that holds them. So a stop between the
    commit and the release loses nothing, and a change that is rolled back owes nothing.
    The sweep writes one more kind, for a held device it finds `AVAILABLE` (RES-HOLD-15).
  - Settled, which deletes the row, when inventory has confirmed the write of the status
    that is true of the device, by naming its number (RES-HOLD-14), which leaves a status an
    admin set as it is (RES-HOLD-13); and when inventory has
    no such device or says that it is not exclusive (RES-HOLD-5, RES-HOLD-6).
  - Kept, whatever else happens: no answer, an error answer, a 200 that does not name the
    write's number or that names a higher one, or a failure of the database.
  - A device owed again by the same reservation is a new debt in the same row, which a
    release that read the earlier one does not settle. The debts of one reservation are
    written, and locked when they are settled, in the order of their device ids, so the two
    wait for each other and never deadlock. \
  Enforced in: `services/reservations/app/services/owed_release.py` (`owe`, `owe_unless_owed`, `read`, `confirm`, `settle`); `services/reservations/app/services/reservation_service.py` (`_claim_status_transition`, `_commit_reservation_edit`, `release_owed_devices`, `_release_exclusive_devices_best_effort`); `services/reservations/app/models/owed_release.py` (`OwedRelease`); `services/reservations/migrations/versions/0028_owed_releases.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_owed_release.py` (`test_the_device_is_released_once_inventory_answers_again`, `test_a_device_inventory_no_longer_has_is_settled_with_no_write`, `test_after_the_sweep_the_device_can_be_booked_from_now`, `test_a_stop_between_the_commit_and_the_release_loses_nothing`, `test_a_claim_owes_the_devices_exactly_when_it_ends_their_hold`, `test_a_lost_or_rolled_back_claim_owes_nothing`, `test_an_edit_cabling_refuses_owes_nothing`, `test_an_edit_of_a_pending_reservation_owes_nothing`, `test_with_inventory_well_one_write_settles_every_device_at_once`, `test_a_shared_device_is_settled_with_no_write_once_it_can_be_read`, `test_a_device_taken_off_while_the_edit_that_added_it_reserves_it`, `test_a_debt_settled_for_a_create_that_reserved_nothing_is_not_lost`, `test_a_try_settles_only_the_debt_it_read`, `test_a_release_reads_the_debts_of_its_own_reservation`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_a_request_settles_its_own_debt_alone`, `test_a_device_owed_anew_during_its_release_is_still_owed_after`, `test_devices_owed_anew_and_their_release_lock_their_rows_in_one_order`); `services/reservations/tests/test_owed_releases_migration.py` (`test_upgrade_adds_an_empty_table_and_downgrade_drops_it`, `test_offline_sql_on_postgres_is_one_create_and_one_drop`); `tests/integration/test_owed_release_live.py` (`test_a_release_during_an_inventory_outage_is_made_once_it_is_over`)
- **RES-HOLD-13.** The first step of every tick puts right what inventory shows. It looks for
  held devices shown `AVAILABLE` (RES-HOLD-15), then tries everything that is owed, one device
  a try, each at most once a tick: never-tried ones first, by when they came to be owed,
  then the one tried longest ago. The row is stamped (`tried_at`) and committed before its
  try, so a try that raises has gone to the back too.
  - What a try writes, the first one of a request and every later one alike: `RESERVED` for a
    device a reservation has, from `AVAILABLE` alone, and `AVAILABLE` for one nobody has, from
    `RESERVED` alone (RES-HOLD-14). The status that was read decides nothing. Each write names
    the status it changes (`only_from`, INV-STATUS-14), and inventory leaves a device at any
    other as it is. So a `MAINTENANCE` or `OFFLINE` an admin has set lasts, whenever it was
    set and whether a hold begins or ends (issue #2531).
  - A device that is not read is not written and stays owed, whether a reservation has it or
    not, since inventory alone says whether it is exclusive (RES-HOLD-5). So a device a first
    try cannot read stays `RESERVED` for
    up to one tick after inventory can read it again. Without `INTERNAL_API_TOKEN` no try
    writes, and the debt ends (RES-HOLD-8).
  - The step ends when nothing is left; at a call inventory does not answer (no connection,
    or no answer within 10 seconds, to the read of the held devices, to a read, or to a
    write); after 20 tries it answers with an error; and it starts no try after 30 seconds.
    The read of the held devices comes before these 30 seconds: one call for each 500 of
    them, up to 10 seconds each. What the step did not reach comes first on the next tick.
  - The bound, once inventory answers again and takes the device, for a debt with S refused
    ones and U unanswered ones ahead of it: it is tried no later than tick
    U + ceil((S + 1) / 20), as long as no new debt goes before it and the tries of a tick
    take under 30 seconds. With nothing else failing that is the first tick, so within one
    `EXPIRATION_INTERVAL_SECONDS` (60 by default) and the time the tick before takes. Every
    service on one host carries out some 50 tries a second, so that holds for about 1,400
    devices at once; every 1,400 more add a tick.
  - A debt ends unsettled after 1,440 of these tries that inventory answered with an error:
    a day at the default interval with one reservations process, half a day with two, since
    each sweeps. A 200 that does not name the write's number, or that names a higher one,
    counts as one. It is deleted and logged at ERROR as
    `owed_release_given_up` with `reservation_id` and `device_id`, and with `device_name`
    when a reservation has one stored (RES-CREATE-24): the one of the newest such row,
    whichever reservation's, read by the statement that counts the try. Without one the
    line says so and names the device by its id (issue #2534). When no reservation has
    the device, it still shows `RESERVED`, and no other reservation owes its release, the
    query of `docs/OPERATIONS.md`, "Devices left RESERVED with no reservation", then finds
    it. When a reservation has it, there is nothing to do by hand: that reservation's
    own end owes it anew (RES-HOLD-12), and until then the next tick finds it again if it
    shows `AVAILABLE`. A read whose answer cannot be used (RES-HOLD-5)
    counts as answered with an error. A try with no answer counts nothing, so an outage in
    which inventory does not answer ends none, however long. One in which it answers every
    call with an error (a 5xx, or a 401 after the internal token was changed in one service
    alone) does count.
  - Two sweeps that begin together take no debt twice: each passes by a row the other has
    locked, and by one that was tried since it began. A debt two of them do try, or a sweep
    and a request, is written twice, which changes nothing. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_owed_release_reconcile`, `OWED_RELEASES_SECONDS`, `OWED_RELEASES_REFUSED`, `expiration_loop`); `services/reservations/app/services/owed_release.py` (`take_next`, `count_refusal`, `GivenUp`, `MAX_REFUSALS`); `services/reservations/app/services/reservation_service.py` (`release_owed_devices`, `_judge_owed_devices`, `write_device_statuses`, `_update_device_statuses`, `DeviceStatusWriteFailed`) \
  Pinned by: `services/reservations/tests/test_owed_release.py` (`test_a_status_somebody_set_meanwhile_stands`, `test_a_release_applied_after_the_new_holders_write_is_put_right`, `test_an_admins_status_on_a_device_with_a_holder_stands`, `test_a_held_device_that_cannot_be_read_stays_owed`, `test_a_repeated_try_writes_nothing_to_a_device_it_cannot_read`, `test_a_held_device_whose_read_is_an_error_answer_counts_as_a_refused_try`, `test_a_first_try_sets_a_held_device_that_reads_available_reserved_again`, `test_a_first_try_leaves_a_held_device_it_cannot_read_to_the_sweep`, `test_a_first_try_changes_only_a_reserved_device`, `test_a_first_try_leaves_a_device_it_cannot_read_to_the_sweep`, `test_a_status_set_between_the_read_and_the_write`, `test_a_release_inventory_does_not_take_stays_owed_whatever_the_device_reads`, `test_a_reserved_again_that_inventory_does_not_take_stays_owed`, `test_a_device_set_maintenance_while_reserved_cannot_be_booked_after`, `test_a_refused_device_holds_back_no_other`, `test_refused_devices_delay_another_by_at_most_ceil_s_over_the_tick_bound`, `test_a_device_with_no_answer_ends_the_tick_and_goes_to_the_back`, `test_the_order_is_of_the_tries_and_not_of_the_ticks`, `test_no_try_starts_after_the_ticks_time_is_up`, `test_a_try_that_raises_has_gone_to_the_back_of_the_order`, `test_a_debt_ends_after_its_last_refusal_and_says_so`, `test_a_debt_is_tried_for_a_day_at_the_default_interval`, `test_a_debt_owed_anew_starts_its_count_again_and_keeps_its_place`, `test_the_loop_repeats_what_is_owed_on_its_next_tick`); `services/reservations/tests/test_device_status_writes.py` (`test_a_device_whose_read_is_lost_or_wrong_stays_owed`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_two_sweeps_at_once_write_each_device_once`, `test_two_sweeps_at_once_count_a_refused_try_once`, `test_two_sweeps_that_set_one_device_reserved_again_look_for_its_holder_each`, `test_the_order_is_never_tried_first_then_longest_ago`); `tests/integration/test_owed_release_live.py` (`test_a_status_an_admin_sets_on_a_reserved_device_outlasts_the_reservation`)
- **RES-HOLD-14.** Every write of a device's status carries a number, and inventory changes
  nothing on a device a write with a higher number has come to first (issue #2533,
  INV-STATUS-15). A caller never says which status it wants. `write_device_statuses` draws
  and commits the number, reads which of the devices a reservation in `PENDING_PROVISION` or
  `ACTIVE` has, and only then calls inventory: `RESERVED` for those, `AVAILABLE` for the others.
  - A change of holder is committed before the write that follows it draws its number, and
    the holders are read after the draw. So a write has read every change whose own write has a
    lower number, and once a write made after a change has been answered, no write made before
    the change can undo it, whenever inventory applies that one. No clock is compared.
  - Of two writes the one with the lower number can read the holders last. When the process of
    a change that lies between the two reads stops before its own write, the older truth can
    stand, until the next tick: the reservation has the device (RES-HOLD-15), or its release
    is owed (RES-HOLD-12).
  - Drawing a number, and moving the counter up, lock its one row for one statement, which the
    database server commits by itself. So a process that stops, or loses its host, holds up no
    write of another one there. The statement has a connection of its own, taken once the
    caller's transaction has ended: the caller holds one at a time, and what it writes next is
    in a transaction as before, also when the database refused the statement. No lock and no
    connection is held while inventory answers.
  - An answer that names a higher number (`newer_number`) says that inventory left a device
    out. The write counts as failed and is made again with a number of its own: a hold's by
    the next of its three attempts, a release by the sweep, since it stays owed. As a rule a
    later write of this service came first, and the repeated one changes nothing.
  - The higher number can also be an old one, when this database is older than inventory's
    (restored from a backup, or made anew by a downgrade and an upgrade). Nothing in the
    number says which: other writes may have moved the counter past the old one by the time
    the answer comes. So no write that was left out counts as made. When the number is above
    the counter, the counter moves up to it first, so the repeated write is above it. So a
    device meets an old number once, and with N releases owed that each meet one, and nothing
    else owed, all are made by tick ceil(N / 20) + 1.
  - A 200 that does not name the write's number is from an inventory that does not judge it,
    as one of an earlier release is, or cannot be read. The statuses are written, but a write
    that is late can still land. A create, an activation, or an edit goes on; a release stays
    owed, so the sweep writes it again until inventory confirms it. Each such answer logs one
    WARNING, `device_status_write_unconfirmed`.
  - A `RESERVED` that leaves a device out because an admin has it `MAINTENANCE` or `OFFLINE`
    logs `hold_leaves_admin_status` at WARNING with the device ids. The reservation keeps the
    device. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`write_device_statuses`, `reserve_devices`, `_update_device_statuses`, `_check_status_answer`, `StatusWriteOutrun`, `StatusWriteUnconfirmed`); `services/reservations/app/services/status_number.py` (`draw`, `catch_up`); `services/reservations/app/models/status_write_counter.py` (`StatusWriteCounter`); `services/reservations/migrations/versions/0029_status_write_counter.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_device_status_writes.py` (`test_a_second_actor_between_two_steps_of_a_write`, `test_a_write_applied_after_a_newer_one_changes_nothing`, `test_a_status_write_whose_answer_is_lost_or_wrong`, `test_a_release_is_settled_only_by_an_answer_that_names_its_number`, `test_a_scheduled_start_keeps_the_status_an_admin_has_set_and_so_does_its_end`, `test_an_earlier_inventory_takes_the_writes_and_releases_stay_owed_until_it_is_new`, `test_each_write_has_a_higher_number_and_a_retry_one_of_its_own`, `test_a_counter_behind_inventorys_numbers_moves_past_them`, `test_catching_up_never_moves_the_counter_back`, `test_when_both_writes_fail_the_caller_hears_of_the_one_not_taken`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_a_hold_stands_over_a_release_that_was_sent_before_it`, `test_a_release_stands_over_a_hold_that_was_sent_before_it`, `test_a_writer_that_stops_before_it_reads_the_holders_holds_up_no_other`, `test_a_process_that_stops_at_the_counter_holds_up_no_other`, `test_an_older_truth_that_lands_last_is_put_right`, `test_a_statement_on_the_counter_leaves_the_session_as_it_was`, `test_a_statement_on_the_counter_waits_for_no_second_connection`, `test_a_create_whose_last_number_is_refused_ends_in_one_transaction`, `test_numbers_drawn_at_once_are_all_different_and_follow_the_commits`, `test_releases_beside_a_counter_that_is_behind_are_all_made`, `test_random_runs_end_with_reserved_exactly_where_a_reservation_holds`); `services/reservations/tests/test_status_write_counter_migration.py` (`test_upgrade_adds_an_empty_table_and_downgrade_drops_it`, `test_offline_sql_on_postgres_is_one_create_and_one_drop`)
- **RES-HOLD-15.** Every tick asks inventory for the status of every device that a reservation
  in `PENDING_PROVISION` or `ACTIVE` has, 500 a call (`POST /internal/devices/batch`), and
  stores each exclusive one shown `AVAILABLE` as owed (RES-HOLD-12), so that the same step
  sets it `RESERVED` (issue #2532). A hold needs no row to be remembered by, since the
  reservation that has the device is one. So an added device whose `RESERVED` inventory did
  not take, a process that stopped before that write, and a device an admin has set
  `AVAILABLE` during the hold, after a `MAINTENANCE` as a rule, all read `RESERVED` again
  within a tick. Each is logged as `held_device_shown_available` at WARNING. One already owed
  keeps its count and its place. A call without a usable answer stores nothing more, logs
  `held_devices_read_failed`, and leaves the rest to the next tick; when inventory gave no
  answer at all, it ends the step (RES-HOLD-13). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`owe_held_devices_shown_available`, `_devices_shown_available`, `HELD_DEVICES_BATCH`); `services/reservations/app/services/owed_release.py` (`owe_unless_owed`); `services/reservations/app/tasks/expiration.py` (`_run_owed_release_reconcile`) \
  Pinned by: `services/reservations/tests/test_device_status_writes.py` (`test_an_added_device_is_reserved_a_tick_after_its_three_tries_were_refused`, `test_a_process_that_stops_between_a_hold_and_its_write`, `test_only_an_exclusive_held_device_shown_available_is_written`, `test_a_device_whose_maintenance_ends_during_the_hold_is_reserved_within_a_tick`, `test_the_held_devices_are_read_in_calls_of_500_and_nothing_else_is_asked`, `test_no_transaction_is_open_while_inventory_reads_the_held_devices`, `test_beside_an_earlier_inventory_every_held_device_is_put_right_in_one_tick`, `test_a_device_two_reservations_have_is_owed_once`, `test_a_held_device_found_again_keeps_its_count_and_its_place`, `test_a_read_of_the_held_devices_that_is_lost_or_wrong`); `tests/integration/test_owed_release_live.py` (`test_a_device_out_of_use_at_a_scheduled_start_is_reserved_once_it_is_back`)
- **RES-HOLD-16.** The wires go first (issue #2282). Every path that ends a reservation asks
  cabling to archive its fork, which gives up the ports it claims, and only then releases its
  devices; an edit asks for the prune of the devices it takes off, and only then releases
  them. So a device shown `AVAILABLE` has no port left claimed by the reservation that had it,
  and a booking made then is not refused its wiring for that. The device waits for cabling no
  longer than the calls take, three attempts of 10 seconds, and never for their success: when
  they fail, it is released right after them, and the sweep repeats the archive (RES-FORK-12)
  or the prune (RES-FORK-17) by itself. Until that is done such a booking can still be refused
  its wiring. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`end_fork_and_release_devices`, `cancel_reservation`, `release_reservation`, `apply_provision_result`, `update_reservation`); `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`) \
  Pinned by: `services/reservations/tests/test_device_status_writes.py` (`test_the_fork_is_archived_before_its_devices_are_released`, `test_a_request_holds_no_transaction_while_its_fork_is_archived`, `test_an_edit_takes_the_wires_out_of_the_fork_before_it_releases_a_device`, `test_a_fork_call_that_fails_holds_no_device_back`)

**Out of scope.** Wiring teardown on the hardware is execution's
(`provisioning-and-wiring.md`).

### 8.6 Cancel and release

**What it does.** The owner, or an admin, can cancel a reservation that has not finished;
its devices are freed. The owner, or an admin, can release an active reservation early,
which ends it as completed.

**Surfaces.** User interface `frontend/src/pages/ReservationsPage.tsx` (row buttons) and
`frontend/src/components/reservations/ReservationDetailModal.tsx`, gated by
`frontend/src/lib/reservationStatus.ts`; routes `DELETE /{id}` and `PUT /{id}/release`.
The transitions are RES-CANCEL-3 to RES-CANCEL-5 and RES-RELEASE-3 to RES-RELEASE-4
(section 4).

**Rules.**

- **RES-CANCEL-1.** The owner may cancel; an admin may cancel any reservation; anyone
  else gets 404, never 403. The caller is judged by the one owner-or-admin loader that
  the edit and the release use too. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`cancel_reservation`, `get_reservation_owned_or_admin`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_non_admin_cannot_cancel_other_users_reservation`, `test_admin_cancel_any_records_canceller`); `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_cancel_of_another_users_reservation_records_the_admin`, `test_non_owner_user_cancel_is_404_and_changes_nothing`)
- **RES-CANCEL-2.** `cancelled_by` is set to the admin only when an admin cancels a
  reservation they do not own; an owner's cancel leaves it null. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`cancel_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_admin_cancel_any_records_canceller`, `test_cancel_reservation_self_cancel_leaves_cancelled_by_null`)
- **RES-CANCEL-6.** The UI offers Cancel on `PENDING`, `PENDING_PROVISION`, and `ACTIVE`,
  and Release on `ACTIVE`, to the owner or an admin (issue #2164); the row buttons, the
  detail modal, and the bulk actions share these two functions, which ask the one caller
  rule, `actsOnReservationAs`. \
  Enforced in: `frontend/src/lib/reservationStatus.ts` (`canCancelAs`, `canReleaseAs`, `actsOnReservationAs`) \
  Pinned by: `frontend/src/test/lib/reservationStatus.test.ts` (`canCancel`, `canRelease`, `the edit helpers by caller and status (issue #2164)`); `frontend/src/test/pages/ReservationsPage.test.tsx` (`an %s sees Cancel and Release on another user's row`, `a non-admin non-owner sees neither`); `frontend/src/test/components/ReservationDetailModal.test.tsx` (`offers an admin Cancel and Release on another user's reservation`, `hides Release and Cancel for a non-admin non-owner`)
- **RES-CANCEL-7.** In a list row and in the detail modal, Cancel renders before
  Release. A list row's actions cell starts with a `Details` button on every row (named
  `Details of reservation <short id>`), which opens the detail dialog as the row's short
  id does, so the way into a reservation is labelled; Cancel follows it. Cancel shows in every status where Release can (RES-CANCEL-6), so a status
  refresh that adds Release (RES-LIST-14, RES-VIEW-4) never moves Cancel, and a click
  aimed at Cancel cannot land on Release, which has no confirm (issue #1331). \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`ReservationRow`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`puts Cancel before Release in an ACTIVE owner's row, so a refresh that adds Release never moves Cancel`, `labels the way into a row's details: a Details button on every row opens the detail dialog`); `frontend/src/test/components/ReservationDetailModal.test.tsx` (`puts Cancel before Release for an ACTIVE owner`, `keeps Cancel the first action when a refresh flips PENDING_PROVISION to ACTIVE`)
- **RES-CANCEL-8.** A list row's Cancel asks first, in a confirm that names the
  reservation, since a refreshing list can reorder its rows while the confirm is open:
  `Cancel reservation <short id> ("<purpose>")? This releases its devices and cannot be
  undone.`, the short id being the eight characters the row shows and the purpose
  collapsed and cut as in the row's control name (60 code points with `...`), or
  `Cancel reservation <short id>? ...` when the purpose is empty (issue #1331). The
  purpose is operator text: the sentence holds `containedText` of it in a `<bdi>` broken
  anywhere (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts), so no character of it reorders
  the sentence around it (issue #1854). \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`ReservationRow`); `frontend/src/lib/rowNavigation.ts` (`shortPurpose`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`names the reservation in the row's cancel confirm, by short id and purpose`, `the cancel confirm holds a purpose with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`, `a row names its purpose once by title and the click on it opens the detail, $kind`); `frontend/src/test/lib/rowNavigation.test.tsx` (`is empty when there is no purpose`, `collapses whitespace`, `cuts a long purpose as the row's control name does`); `tests/e2e/test_reservation_cancel_ui.py` (`test_cancel_dialog_keep_leaves_reservation_active`)
- **RES-CANCEL-9.** A Cancel or Release from a list row or the detail modal shows its
  outcome and then what is stored (issue #1782). Both routes answer their 401, 404, and
  422 before the status compare-and-swap, have no 503 of their own, and run the device
  release and the fork archive after the commit as best effort that raises nothing, so
  a refusal (a 4xx, a 503) shows the server's text (`Failed to cancel reservation`,
  `Failed to release reservation` when it has none), and a request with no usable
  answer says, in a toast that stays until dismissed, `No usable answer came back, so
  the reservation may have been cancelled. Check the list before trying again.` (or
  `released`). The reservations are read again whatever the outcome, without the
  message waiting for it. A reservation is locked (`useReservationLocks`) from the
  moment its Cancel or Release is sent from any control that sends one: a Reservations
  row, the detail modal (opened from the list or from the calendar), or a bulk action
  (RES-BULK-2). While it is locked, the row's and the modal's Cancel and Release are
  held (`aria-disabled`, their click ignored), its checkbox is disabled, select-all
  passes it over, and a bulk action skips it as already sent, so an action the server
  took is never sent again from the old view, whichever control sent it. A failure
  unlocks it at once, so it can be tried again, and the detail modal stays open on it.
  A success keeps it locked until every cached reservations read whose data shows the
  reservation (a list page, a calendar range, the reservation by id) has landed or
  failed a read started after the success, or has left the cache. A read that lands
  while the action is still out does not unlock it, nor does a read that started before
  the success, nor the answer arriving while no view is open (the list or calendar,
  shown again, reads it then, and the lock holds until that read lands), nor a read
  paused offline. The lock is kept per QueryClient, not per page, so a page left and
  opened again shows it held; a cached read that shows the reservation and that no view
  reads again keeps it locked until it leaves the cache (issue #1799). The detail modal
  closes on a success. \
  Enforced in: `frontend/src/api/reservations.ts` (`useCancelReservation`, `useReleaseReservation`, `CANCEL_ANSWER_LOST_TEXT`, `RELEASE_ANSWER_LOST_TEXT`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationRow`, `runBulk`); `frontend/src/hooks/useReservationLocks.ts` (`useReservationLocks`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`sendAndClose`) \
  Pinned by: `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/api/reservations.test.tsx` (`useCancelReservation toasts the server detail on error`, `useReleaseReservation falls back to a generic error message`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/removalPages.test.tsx` (`%s: after %s the row is unlocked and the action can be sent again`); `frontend/src/test/removal/refetchWait.test.tsx` (`a failure reaches the caller while the read it starts is still held`); `frontend/src/test/removal/reservationLocks.test.tsx` (`a Release sent from the detail modal holds the row's Release until the reads land, and its click sends nothing`, `a Release sent from the row holds the modal's Cancel and Release, opened on the old row`, `a Cancel confirmed in the modal holds the row's Cancel and Release`, `a Release that failed in the modal unlocks the row at once, so the row sends it again`, `a Release that failed on the row unlocks the modal at once, so the modal sends it again`, `a list read that lands while the Release is out, showing the row changed for another reason, does not unlock it`, `while a row is locked its checkbox is disabled and select-all passes it over`, `a Release sent from the calendar's modal holds the modal's Release when it is opened again on the old block`); `frontend/src/test/removal/reservationLocks.test.tsx` (`a Cancel that failed in the modal leaves the modal open and unlocks the row at once`, `the list left while the Release is out and entered again while its read is out: the old row's Release is held, and no second PUT is sent`, `two clicks on a row's Release in one task send one PUT`); `frontend/src/test/hooks/useReservationLocks.test.tsx` (`Free to Sent: the action is sent once; a second send, from any control, sends nothing`, `Sent: a read that lands while the action is out does not unlock it; a failure unlocks at once`, `Waiting until the read started after the success lands, then Free`, `Waiting until the read started after the success fails, then Free`, `the answer arrives with no view open: Waiting until the list, shown again, lands a read`, `an unmount and remount of every control keeps the lock (it is kept per QueryClient)`, `a cached read that shows the reservation and no view reads again keeps it locked until it is read again`, `a cached read that shows the reservation keeps it locked until it leaves the cache`, `a cached read that does not show the reservation never holds it`, `a read that started before the success and lands after it does not count`, `a read paused offline keeps the lock until it lands once back online`)
- **RES-RELEASE-1.** The owner may release; a regular user who does not own the
  reservation gets 404, the answer an unknown id gets, and nothing changes. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`release_reservation`, `get_reservation_owned_or_admin`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_user_b_cannot_release_user_a_reservation`); `services/reservations/tests/test_owner_scoped_access.py` (`test_non_owner_user_release_is_404_and_changes_nothing`, `test_owner_release_still_succeeds`)
- **RES-RELEASE-2.** An admin or superadmin may release any user's reservation, in the
  status the owner may (`ACTIVE`), by decision of the owner on 2026-12-20 (issue #2164;
  until then an admin got 404, issue #998). The row's `modified_by` names the admin, and
  the `reservation.completed` event names the owner, who is the one notified. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`release_reservation_early`); `services/reservations/app/services/reservation_service.py` (`release_reservation`, `get_reservation_owned_or_admin`) \
  Pinned by: `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_release_of_another_users_reservation_completes_it_and_tells_the_owner`)

**Out of scope.** Hardware teardown triggered by the terminal events is execution's
(`provisioning-and-wiring.md`, `dynamic-resources.md`).

### 8.7 Automatic expiration (the sweep)

**What it does.** A background loop starts scheduled reservations at their start time,
ends active ones at their end time, warns owners shortly before the end, and repairs
anything a crash or an outage left half-done. No error from the sweep reaches a caller.

**Surfaces.** `expiration_loop` every `EXPIRATION_INTERVAL_SECONDS` (default 60) and
`purpose_classify_loop` every `PURPOSE_CLASSIFY_INTERVAL_SECONDS` (default 60), both in
`services/reservations/app/tasks/expiration.py`, started by
`services/reservations/app/main.py`. The transitions the sweep makes are RES-SWEEP-1 to
RES-SWEEP-4 and RES-SWEEP-6 to RES-SWEEP-8 (section 4; what the provisioning timeout hears is section 8.20); the fork reconcile and
pending-prune rules are in section 8.12, the purpose reconciler rules in section 8.11.

One expiration tick runs, in order: the held devices shown `AVAILABLE` and everything still owed (RES-HOLD-13, RES-HOLD-15), the expiration cycle (claim due `PENDING` rows, fail
elapsed `PENDING` rows, auto-complete, both provisioning backstops, commit, release
completed rows' devices, activate claimed rows, release timed-out rows' devices), the
reminder cycle, the fork reconcile (archive, wiring heal, missing-fork backstop), the
pending-prune reconcile, and the names of instance devices that lack one.

**Rules.**

- **RES-SWEEP-5.** Within one tick, completed rows' devices are released before claimed
  rows are activated, so back-to-back bookings (`R2.start == R1.end`) both end correct. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`) \
  Pinned by: `services/reservations/tests/test_expiration_hold_invariant.py` (`test_adjacent_reservations_due_in_one_tick_end_reserved`)
- **RES-SWEEP-9.** An `ACTIVE` row whose `end_time` is in the future but within
  `EXPIRY_REMINDER_LEAD_SECONDS` (default 3600) gets exactly one
  `reservation.expiring_soon`, deduped by `expiry_reminder_sent_at` stamped in the same
  transaction; 0 disables reminders. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_reminder_cycle`) \
  Pinned by: `services/reservations/tests/test_expiry_reminder.py` (`test_reminder_not_repeated_across_ticks`, `test_reminder_stamp_and_event_commit_together`, `test_lead_window_zero_disables_reminder`)
- **RES-SWEEP-10.** Every tick runs six steps, each once: `_run_owed_release_reconcile`,
  `_run_expiration_cycle`, `_run_reminder_cycle`, `_run_fork_archive_reconcile`, `_run_pending_prune_reconcile`,
  `name_live_instance_devices`.
  A failure in one step is logged at ERROR and does not stop the loop or skip any
  other step. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`expiration_loop`) \
  Pinned by: `services/reservations/tests/test_coverage_gaps.py` (`test_expiration_loop_awaits_exactly_the_named_steps_and_the_sleep`, `test_expiration_loop_runs_every_step_and_a_failing_step_skips_none`)
- **RES-SWEEP-11.** Purpose classification runs on its own task and interval, never
  inside the expiration loop. \
  Enforced in: `services/reservations/app/main.py` (`lifespan`); `services/reservations/app/tasks/expiration.py` (`purpose_classify_loop`) \
  Pinned by: `services/reservations/tests/test_main_task_lifecycle.py` (`test_lifespan_purpose_classify_task_uses_its_own_interval_setting`); `services/reservations/tests/test_coverage_gaps.py` (`test_expiration_loop_no_longer_drives_purpose_classify_reconcile`)
- **RES-SWEEP-12.** Each tick stores the name of nameless instance devices of live
  reservations (RES-CREATE-24): it takes the next at most 50 (`DEVICE_NAME_FILL_BATCH`)
  memberships without a name on `PENDING_PROVISION` and `ACTIVE` reservations with a
  dynamic request, in (`reservation_id`, `device_id`) order, going on where the last tick
  stopped and starting again after the last one, reads each device through inventory's
  internal per-device route, and stores the name of each that is an instance device. Any
  other device of such a reservation stays nameless, since nothing here says its owner may
  still see it. The write touches only a membership still without a name and leaves the
  reservation's `updated_at` where it is; with no nameless membership inventory is asked
  nothing. So a reservation that was live at the upgrade, or was written meanwhile by a
  replica of the release before, or whose instance device could not be read at the attach,
  has the name before its instance is torn down, as long as one pass reaches it first.
  A shutdown that cancels the loop during the read ends it there, and no name of that
  batch is stored. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`name_live_instance_devices`, `DEVICE_NAME_FILL_BATCH`); `services/reservations/app/tasks/expiration.py` (`expiration_loop`) \
  Pinned by: `services/reservations/tests/test_kept_device_names.py` (`test_the_sweep_names_a_nameless_instance_device_of_a_live_reservation`, `test_the_sweep_asks_nothing_when_no_instance_booking_lacks_a_name`, `test_devices_that_cannot_be_named_never_hold_the_batch`, `test_the_sweep_never_writes_over_a_name_stored_meanwhile`, `test_a_cancel_during_the_sweeps_read_ends_the_loop_and_stores_no_name`); `services/reservations/tests/test_kept_device_names_live_pg.py` (`test_the_sweep_reaches_every_nameless_instance_device_once`)

**Out of scope.** What execution does with the events.

### 8.8 Live editing (PATCH)

**What it does.** The owner, or an admin, can change the end time, the purpose text, and
the device list of a pending or active reservation. Removing a device frees it and releases its
wiring; adding a device books it but wires nothing until the fork is committed.

**Surfaces.** User interface `frontend/src/components/reservations/EditDevicesModal.tsx`
and the Schedule tab of `frontend/src/components/reservations/ReservationDetailModal.tsx`;
route `PATCH /{id}` (body `ReservationUpdate`); events `herd.reservations.updated` and,
on removal from an `ACTIVE` row, `herd.reservations.wiring_changed` via the prune.

**Rules.**

- **RES-PATCH-1.** Only `ACTIVE` and `PENDING` reservations can be edited, by the owner
  and by an admin alike; after the caller check of RES-PATCH-2, any other status
  answers 400 with no side effect. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_update_completed_reservation_rejected`, `test_patch_judges_an_added_device_after_the_owner_and_status_checks`); `services/reservations/tests/test_reservation_hold_invariant.py` (`test_patch_on_pending_provision_is_refused_with_zero_inventory_calls`); `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_patch_keeps_the_owners_status_rule`)
- **RES-PATCH-2.** The owner may edit, and so may an admin or superadmin on any user's
  reservation, by decision of the owner on 2026-12-20 (issue #2164; until then an admin
  got 404, issue #998). A regular user who does not own the reservation gets 404. The
  caller check comes before every other, the status check of RES-PATCH-1 and the
  visibility check of RES-PATCH-7 included, so the 404 such a caller gets is the same as
  for an id that does not exist, whatever the row's status and whichever devices the body
  names: they learn neither its status, nor which devices it holds, nor that it exists.
  The caller is judged by the one owner-or-admin loader the release, the cancel, and the
  fork routes use. An admin's edit keeps the reservation the owner's: `modified_by`
  names the admin, and the `reservation.updated` event names the owner (RES-PATCH-13). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `get_reservation_owned_or_admin`); `services/reservations/app/routers/reservations.py` (`update_reservation_by_id`) \
  Pinned by: `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_patch_of_another_users_reservation_applies_and_tells_the_owner`, `test_admin_device_patch_of_another_users_active_reservation_holds_the_added_device`, `test_admin_patch_of_another_users_pending_reservation_applies`, `test_non_owner_user_patch_is_404_and_changes_nothing`, `test_owner_patch_still_succeeds`); `services/reservations/tests/test_reservations.py` (`test_patch_judges_an_added_device_after_the_owner_and_status_checks`)
- **RES-PATCH-3.** A new `end_time` is taken as the instant it names: a value with an
  offset is converted to UTC and a value without one is taken as UTC, and that UTC value
  is what every check below compares and what is stored. It must be after `start_time`
  and in the future. A value whose instant has no UTC equivalent (an offset near year 1
  or year 9999) is 422, a validation list whose message is `end_time must fall between
  0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC`, never a
  500. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationUpdate`, `end_time_as_utc_instant`, `request_utc_instant`); `services/common/herd_common/reservation_window.py` (`window_instant`); `services/common/herd_common/timeutil.py` (`to_utc_instant`); `services/reservations/app/services/reservation_service.py` (`update_reservation`) \
  Pinned by: `services/reservations/tests/test_coverage_gaps.py` (`test_update_reservation_end_time_not_after_start_rejected`, `test_update_reservation_end_time_in_past_rejected`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_schema_converts_every_form_to_its_utc_instant`, `test_a_naive_end_time_is_utc_not_the_host_zone`, `test_an_end_time_with_no_utc_equivalent_is_a_validation_error`, `test_an_end_time_at_the_edge_of_the_utc_range_is_accepted`, `test_patch_end_time_is_judged_by_its_instant`, `test_patch_end_time_is_judged_against_now_by_its_instant`, `test_route_answers_the_same_for_one_instant_in_every_form`, `test_route_answers_422_for_an_end_time_with_no_utc_equivalent`); `services/reservations/tests/test_reservation_patch_end_time_live_pg.py` (`test_free_extension_stores_the_instant_in_every_offset_form`)
- **RES-PATCH-4.** Extending the end time (a new end whose instant, RES-PATCH-3, is later
  than the stored end) conflict-checks the added span `[old end, new end)` for the
  exclusive devices the reservation holds and for no shared one, so an extension is
  refused the same way whatever offset its end is written in. Whether a held device is
  shared is read from the device's own record: from inventory's device batch with the
  caller's token, and for a device that answer leaves out (one they cannot see, or one
  that is gone) from the internal per-device read (`_judged_as_system`). A device the
  internal read does not answer, or answers with a record that cannot be used, is judged
  exclusive, alone; when the batch fails, as it does when its answer holds a record that
  cannot be used, every device is, and nothing more is read. The request's read
  transaction is ended before the first of these reads (RES-POOL-1). The refusal's body
  is RES-CONFLICT-6's. The check runs under the advisory locks of
  every device the reservation holds, taken with any added devices' in one pass
  (RES-CONFLICT-4), so a create or a device add racing the extension cannot book a
  device over the added span. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `judged_devices_or_all_exclusive`, `JudgedDevices`, `_judged_as_system`, `_claim_device_windows`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_update_reservation_conflict_on_extension`, `test_update_reservation_inventory_unreachable_on_extension`); `services/reservations/tests/test_coverage_gaps.py` (`test_update_reservation_extend_fetch_failure_falls_back_to_exclusive`); `services/reservations/tests/test_reservation_service_unit.py` (`test_update_reservation_extend_non_exclusive_skips_conflict`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_patch_end_time_is_judged_by_its_instant`, `test_extension_into_a_booking_that_starts_at_the_old_end_is_refused`, `test_extension_check_receives_aware_utc_bounds`, `test_route_refuses_the_overlapping_extension_in_every_form`); `services/reservations/tests/test_reservation_patch_end_time_live_pg.py` (`test_overlapping_extension_is_refused_in_every_offset_form`, `test_extension_into_a_booking_that_starts_at_the_old_end_is_refused`); `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_two_booking_writers_of_one_device_never_both_hold_it`, `test_random_booking_writers_never_overlap`); `tests/integration/test_reservation_patch.py` (`test_patch_extension_into_another_booking_is_refused_in_every_offset_form`, `test_concurrent_extension_and_create_of_one_device_never_both_hold_it`); `services/reservations/tests/test_device_set_change_sight.py` (`test_a_later_end_is_refused_for_a_booked_exclusive_device_alone`, `test_a_held_device_whose_record_cannot_be_read_is_judged_exclusive`, `test_with_no_device_answer_a_later_end_judges_every_device_exclusive`, `test_one_hidden_device_leaves_the_verdict_on_another_as_it_is`, `test_the_judge_reads_each_device_from_the_callers_answer_or_its_own_record`, `test_the_judge_asks_nothing_as_the_system_when_the_callers_read_answers`, `test_the_neighbouring_questions_about_a_hidden_booked_device`); `tests/integration/test_extension_by_own_record.py` (`test_a_later_end_is_judged_by_the_held_devices_own_record`); `tests/e2e/test_extend_hidden_kept_device_playwright.py` (`test_a_later_end_with_a_hidden_device_kept`)
- **RES-PATCH-5.** A new `end_time` is judged against `RESERVATION_MAX_DURATION_SECONDS`
  over the effective window (the stored `start_time` to the new end) by the same check
  create uses (RES-CREATE-5), with the same wording; exactly the cap passes, one second
  more is refused, 0 disables the cap. The refusal is 400, the PATCH convention for its
  service-level refusals (section 13). Only a PATCH that sets `end_time` is judged, so a
  row already longer than the cap stays editable in its purpose and devices; setting a
  new end that is still over the cap is refused. PATCH cannot change `start_time`. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`check_max_duration`); `services/reservations/app/services/reservation_service.py` (`update_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_patch_hold.py` (`test_patch_end_time_is_judged_against_the_cap`, `test_patch_cap_uses_the_stored_start_on_an_active_row`, `test_over_cap_legacy_row_stays_editable_outside_its_window`, `test_over_cap_legacy_row_cannot_set_a_window_still_over_the_cap`, `test_cap_zero_disables_the_patch_check`); `services/reservations/tests/test_reservations.py` (`test_update_reservation_over_max_duration_returns_400`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_patch_end_time_is_judged_against_the_cap_by_its_instant`)
- **RES-PATCH-6.** A new `device_ids` must be non-empty (at most 200, deduped), every
  device must exist, and the booked devices must share one topology type. The instance
  devices the reservation already holds (a held device whose template is one of the
  reservation's dynamic request templates) are left out of the type check, so a booking
  of physical devices plus instances can change its physical devices while keeping its
  instances (issue #1030, decided 2026-10-07). A device not yet held is always judged.
  The PATCH keeps an instance only by naming it: a held device the body leaves out is
  removed, an instance like any other, and execution then destroys it (RES-PATCH-13,
  `dynamic-resources.md` DYN-DESTROY-2). So Edit Resources removes an instance only when
  the person removes it there, and a live-edit Commit names every booked device the
  person did not take off the canvas (`topology.md` TOPO-UIFORK-17, issue #2320).
  Existence and type are asked only of an edit that adds a device, a replace included
  (issue #2281): one that only takes devices off cannot break either, so nothing inventory
  answers, and no failure to answer, refuses it. (The owner's own edit may read the names
  of RES-CREATE-24 before it commits; no failure of that read refuses it. The release of
  RES-PATCH-10 follows the commit, and the PATCH answers when it is done.)
  For an edit that adds, the devices are read as on create (RES-CREATE-9), with the
  caller's token: an added device missing from the answer refuses the edit (400, naming
  the added devices alone), and an inventory that cannot be reached, or whose answer
  cannot be read (`Inventory service returned an answer that could not be read`, issue
  #1577), is 503 with the reservation left unchanged. A device the reservation already
  holds that is missing from the answer, hidden from the caller or gone, does not refuse
  the edit. Its record is read with the internal token (`GET /devices/{id}/internal`) for
  the type rule alone: one that is gone has no type to judge, one that cannot be read is
  that 503, and nothing of the record is answered or stored. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`device_ids_not_empty`); `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_fetch_devices_for_edit`, `_held_instance_device_ids`, `_read_device_batch`) \
  Pinned by: `services/reservations/tests/test_device_set_change_sight.py` (`test_a_device_leaves_while_inventory_answers_nothing`, `test_a_device_leaves_while_a_kept_one_no_longer_exists`, `test_a_device_leaves_a_set_whose_types_already_differ`, `test_an_add_is_judged_against_the_type_of_the_kept_hidden_device`, `test_a_held_instance_hidden_from_the_caller_stays_out_of_the_type_rule`, `test_an_add_is_503_while_the_kept_hidden_device_cannot_be_read`, `test_an_add_is_503_when_the_kept_hidden_devices_record_cannot_be_used`, `test_a_device_joins_while_a_kept_one_no_longer_exists`, `test_with_no_device_answer_an_add_is_503`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_patch_devices_answers_503_for_a_device_batch_it_cannot_use`); `services/reservations/tests/test_reservations.py` (`test_update_reservation_empty_device_ids_rejected`, `test_update_reservation_topology_mismatch_rejected`); `services/reservations/tests/test_schema_bounds.py` (`test_update_device_ids_over_cap_rejected`); `services/reservations/tests/test_dynamic_gating.py` (`test_mixed_reservation_adds_a_device_and_keeps_its_instance`, `test_mixed_reservation_can_drop_a_physical_device_and_keep_its_instance`, `test_a_cloud_device_the_reservation_does_not_hold_is_still_refused`, `test_a_held_cloud_device_of_another_template_is_still_refused`, `test_without_dynamic_requests_the_whole_set_is_judged`, `test_mixed_patch_through_the_route_is_200`, `test_the_event_names_an_instance_as_removed_only_when_the_patch_leaves_it_out`)
- **RES-PATCH-7.** A change of the device set asks who can see a device only for a device
  it ADDS, one not on the reservation when the PATCH reads it. Any device may leave a
  reservation, and any device it holds may stay, whatever the caller or the owner can see
  by now: a kept device may have been taken out of their device groups, or have joined
  when they saw more (issue #2281). Whether the reservation's canvas draws it makes no
  difference. A device taken off and named again later is an add.
  An edit that adds nothing asks nothing about visibility, so no failure of that read
  refuses it. A regular user who adds a device outside their visibility to their own
  reservation gets 403 `You do not have access to one or more requested devices`, the
  same for a hidden device and for an id that does not exist, and nothing changes. The
  check runs after the caller and status checks, once, for the caller with their own
  token, and never for an admin or a superadmin. When the visibility lookup cannot be
  answered the check is skipped, as on create (RES-CREATE-8), and the device fetch of
  RES-PATCH-6 still refuses an added device the caller cannot see as not found (400).
  Which devices the reservation holds is read again under the row's lock (RES-PATCH-15),
  so a device another edit took off meanwhile does not come back unjudged. The calendar,
  which returns rows, fails closed instead (RES-CAL-3). An admin or superadmin who PATCHes another
  user's reservation may add only devices that reservation's OWNER can see (issue
  #2164). After the caller and status checks, and before any other call, when the body
  adds ids (those not already on the reservation), the owner's role is read first,
  from auth's `GET /internal/admins` (active admin and superadmin accounts,
  IAM-INTERNAL-3) with the internal token. An owner on that list sees every device by
  role, so nothing is judged and their visibility is not read. For any other owner the
  added ids (a device already on the reservation is not judged again) are judged
  against the owner's visibility, read from inventory's
  `GET /device-groups/visible-devices` for the owner with the admin's token, the same
  lookup as above, which answers by device-group membership plus the instance devices
  the owner's live reservations hold (issue #1030). An added device outside it is 403
  `The reservation's owner does not have access to one or more of the devices being
  added`, and nothing changes. The check fails closed: when the owner's role or
  visibility cannot be read (no internal token, a transport error, a non-200, or a body
  that is not the declared shape) the PATCH is 503 `Could not verify the reservation
  owner's device access; the reservation was not changed. Retry the request.` and
  nothing changes. A PATCH that adds no device, and an admin's or superadmin's PATCH of
  their own reservation, reads neither the owner's role nor their visibility. An admin's
  fork canvas draft of another user's reservation is judged by this rule too
  (RES-FORK-4). The page marks in advance the devices this rule would refuse, from the
  judge's own answer (RES-PATCH-16, RES-PATCH-14, TOPO-UI-3); this rule stays the judge
  of every save, whatever the page marked. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`update_reservation_by_id`, `_fetch_visible_device_ids`, `_fetch_visible_device_ids_strict`); `services/reservations/app/services/reservation_service.py` (`_fetch_devices_for_edit`, `update_reservation`, `_judge_added_devices_for_caller`, `AddedDevicesNotVisible`, `_judge_added_devices_for_owner`, `owner_device_access`, `AddedDevicesNotVisibleToOwner`, `OwnerVisibilityUnavailable`, `OWNER_CANNOT_SEE_ADDED_DEVICES`, `OWNER_VISIBILITY_UNAVAILABLE`, `_owner_is_admin`) \
  Pinned by: `services/reservations/tests/test_device_set_change_sight.py` (`test_a_device_leaves_while_a_kept_one_is_hidden`, `test_the_same_set_is_kept_while_one_of_it_is_hidden`, `test_the_hidden_device_itself_leaves`, `test_a_visible_device_joins_while_a_kept_one_is_hidden`, `test_an_added_device_the_caller_cannot_see_reads_as_one_that_does_not_exist`, `test_a_device_taken_off_is_an_add_when_it_comes_back`, `test_with_no_visibility_answer_an_add_is_refused_by_the_device_read`, `test_another_regular_user_gets_the_unknown_ids_404_whatever_they_name`, `test_an_admins_edit_keeps_what_the_owner_no_longer_sees_and_adds_what_they_see`, `test_a_device_an_admin_added_without_sight_stays_and_leaves_for_the_owner`, `test_a_commit_that_keeps_a_hidden_device_goes_through`, `test_a_kept_device_taken_off_meanwhile_does_not_come_back_unseen`); `tests/integration/test_device_set_change_sight.py` (`test_a_device_leaves_while_the_one_kept_is_hidden`, `test_only_a_device_that_is_added_must_be_visible`, `test_a_commit_takes_a_device_off_while_one_the_canvas_does_not_draw_is_hidden`); `tests/e2e/test_live_edit_hidden_kept_device_playwright.py` (`test_a_device_leaves_in_one_commit_while_the_one_kept_is_hidden_from_its_holder`); `services/reservations/tests/test_reservations.py` (`test_update_reservation_non_admin_invisible_device_rejected`, `test_patch_judges_the_added_device_for_a_non_admin_only`, `test_patch_without_device_ids_never_runs_the_visibility_precheck`, `test_patch_judges_an_added_device_after_the_owner_and_status_checks`); `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_device_patch_of_another_users_active_reservation_holds_the_added_device`, `test_admin_add_of_a_device_the_owner_cannot_see_is_403_and_changes_nothing`, `test_admin_add_is_refused_when_any_added_device_is_outside_the_owners_set`, `test_admin_add_when_the_owners_visibility_cannot_be_read_is_503_and_changes_nothing`, `test_admin_patch_that_adds_no_device_never_reads_the_owners_visibility`, `test_admin_adding_to_their_own_reservation_is_not_judged_by_an_owner_lookup`, `test_update_reservation_with_no_owner_reader_refuses_an_admins_add`); `services/reservations/tests/test_admin_add_owner_role.py` (`test_a_plain_admin_adds_to_an_admin_owners_reservation_a_device_outside_every_group`, `test_a_regular_owner_is_judged_by_their_groups_after_the_role_read`, `test_an_unreadable_role_refuses_the_add_with_503_and_changes_nothing`, `test_no_internal_token_refuses_the_add_with_503_and_asks_nothing`, `test_no_role_read_when_nothing_is_added_or_the_reservation_is_the_callers`, `test_owner_is_admin_reads_the_list_and_raises_when_it_cannot`, `test_an_admin_owner_is_not_judged_even_when_the_visibility_lookup_is_down`); `tests/integration/test_admin_edits_any_reservation.py` (`test_an_admin_edits_a_regular_users_active_reservation`, `test_a_plain_admin_adds_to_the_superadmins_reservation_a_device_outside_every_group`)
- **RES-PATCH-8.** On a topology-backed reservation, a device-set change is judged by the
  canvas that decides the wiring (issue #2240). An `ACTIVE` reservation that has its fork
  is judged by the fork, through cabling's `POST /internal/forks/{id}/validate` with the
  new device set (TOPO-FORK-26), and the topology it was booked from is not asked. There,
  an edit that only removes devices is never refused for a canvas, whatever the topology
  draws and whether or not the lines between the kept devices still have a path: the
  removed devices' wiring goes with the fork save or the prune (RES-PATCH-11). An edit that
  adds a device, a replace included, is refused 400 when a line the fork's last saved
  canvas draws between two devices of the new set, and holds wiring for, no longer has a
  cable path: `The reservation's wiring has unreachable edges in the cabling graph: ...`,
  with the lines in `unreachable_edges` and `wiring_of: "reservation"` beside it, since a
  live edit and not an edit of the topology is what puts the line right. A line the save
  left unwired (TOPO-FORK-18) and a line of a removed device are not judged. A `PENDING` reservation, and an `ACTIVE` one whose fork does not exist yet
  (cabling's 404 with the detail `Fork not found`, and no other 404), is judged by the topology, which its fork will be copied from,
  at the version stored with the booking when there is one (RES-TOPO-9; the validate's
  `version_id`, TOPO-VAL-16; a version that is gone judges nothing, since no fork will be
  made): a
  removal or an add re-runs cabling's topology validation for connectivity and membership
  with the routing pass skipped (`l3=0`), so a device the topology draws cannot leave (400
  `topology_device_not_member`) and a line of the topology with no path refuses either.
  A `PENDING` reservation is not asked for a fork. The check fails closed: when cabling
  cannot be asked for the fork, answers any other status of 400 or more (`Cabling
  validation returned <status>`), a 404 of a gateway or of a cabling without the route
  included, or answers a body that cannot be read (`Cabling validation returned an answer
  that could not be read`, issue #1577), the PATCH is 503, the topology is not asked in
  its place, and the reservation is left unchanged. The one exception is a 409, cabling's
  answer for a fork whose saved canvas cannot be read (TOPO-FORK-26): it says there is a
  fork, so an edit that only removes devices goes through, and an add is that 503. The request's read transaction is ended before
  the fork is read (RES-POOL-1). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_judge_device_set_by_its_canvas`, `_validate_fork_connectivity`, `_says_no_fork`, `_validate_topology_connectivity`, `_judge_validation_answer`, `_read_validation_answer`, `_usable_validation_answer`) \
  Pinned by: `services/reservations/tests/test_device_set_change_by_fork.py` (`test_a_device_the_topology_names_leaves_an_active_reservation_with_a_fork`, `test_without_a_fork_the_topology_refuses_to_let_a_device_it_names_go`, `test_a_broken_line_between_the_devices_kept_does_not_refuse_a_removal`, `test_a_broken_line_of_the_topology_does_not_refuse_an_add_the_fork_accepts`, `test_without_a_fork_a_broken_line_of_the_topology_refuses_an_add`, `test_a_broken_line_of_the_fork_refuses_an_add`, `test_a_replace_is_judged_as_an_add`, `test_a_saved_canvas_that_cannot_be_read_does_not_refuse_a_removal`, `test_only_cablings_own_404_means_no_fork`, `test_an_error_status_for_the_fork_is_503_and_changes_nothing`, `test_a_fork_read_that_never_arrives_is_503_and_changes_nothing`, `test_a_fork_answer_that_cannot_be_used_is_503_and_changes_nothing`, `test_no_internal_token_is_503_and_asks_neither_canvas`, `test_no_canvas_is_asked_without_a_topology_or_a_change`); `services/reservations/tests/test_booked_revision.py` (`test_a_device_set_change_without_a_fork_is_judged_by_the_version_stored`); `tests/integration/test_device_set_patch_wiring.py` (`test_a_device_the_topology_names_can_leave_an_active_reservation`, `test_a_device_the_topology_names_cannot_leave_a_pending_reservation`); `tests/integration/test_live_edit_topology.py` (`test_patch_device_set_rejected_when_topology_edge_unreachable`, `test_patch_device_set_is_judged_by_the_forks_lines_not_the_topologys`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_patch_devices_on_a_topology_answers_503_for_a_validation_it_cannot_use`); `services/reservations/tests/test_coverage_gaps.py` (`test_update_reservation_device_change_revalidates_topology`); `services/reservations/tests/test_reservations.py` (`test_update_reservation_device_change_breaks_topology_rejected`, `test_patch_topology_membership_break_is_400_with_the_structured_body`)
- **RES-PATCH-9.** An added exclusive device must not conflict over
  `[max(now, start), end)`, its bounds UTC instants whatever the process time zone (the
  end is the new end when the same PATCH sets one), checked by the same refusal create
  uses, with create's wording (`... already reserved in the requested window`) and
  RES-CONFLICT-6's body. On an `ACTIVE` reservation it
  must also be `AVAILABLE` now, because the row is about to hold it. On a `PENDING`
  reservation the current status is not consulted, exactly like a create for a future
  window (RES-CREATE-12): the row holds nothing until activation, which sets the device
  `RESERVED` as usual. By decision (issue #999, 2026-10-05). The check runs under the
  added devices' advisory locks (RES-CONFLICT-4). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_claim_for_added_devices`, `_assert_no_window_conflicts`, `_claim_device_windows`) \
  Pinned by: `services/reservations/tests/test_reservation_patch_hold.py` (`test_pending_add_accepts_a_device_reserved_now_but_free_in_the_window`, `test_pending_add_refuses_a_device_booked_over_the_window_with_creates_wording`, `test_active_add_still_refuses_a_device_that_is_not_available_now`, `test_device_added_to_a_pending_row_is_reserved_at_activation`); `services/reservations/tests/test_reservations.py` (`test_update_reservation_conflict_on_added_device`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_added_device_check_receives_aware_utc_bounds`, `test_added_device_check_uses_the_new_end_in_utc`, `test_route_judges_an_added_device_from_the_clock_at_save`); `services/reservations/tests/test_reservation_patch_end_time_live_pg.py` (`test_added_device_is_checked_from_now_in_any_process_zone`, `test_added_device_free_from_now_is_accepted_in_any_process_zone`); `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_two_booking_writers_of_one_device_never_both_hold_it`)
- **RES-PATCH-10.** The edit commits under a status guard: a self-transition
  compare-and-swap on the status the PATCH read. If a cancel, release, auto-complete, or
  the sweep's activation claim moved the row during the PATCH, nothing of the edit is
  kept (no device-set change, no event, no inventory write) and the PATCH answers 409
  `Reservation changed status during the update (<read> to <now>); nothing was changed`
  (log action `reservation_update_lost_race`). Inventory is written only after the
  commit and only on an `ACTIVE` row: added exclusive devices are set `RESERVED` with
  three attempts. A cancel, an auto-complete, or a later edit that takes one of them off
  meanwhile has the newer write, so nothing is taken back here (RES-HOLD-14). The release of
  the removed devices is
  stored as owed with the edit and tried once, after the fork prune (RES-HOLD-7, RES-HOLD-12,
  RES-HOLD-16). A write that fails is logged
  (`reservation_update_hold_failed`, `reservation_update_release_failed`) and the
  committed edit stands, by decision: no double booking follows, because the conflict
  check reads reservations' own rows, and the next tick sets the device `RESERVED`
  (RES-HOLD-15). A removed device whose release failed is no longer the row's: inventory shows it
  `RESERVED`, and a booking that starts now or an add to an `ACTIVE` reservation is
  refused for it, until the sweep has released it (RES-HOLD-13), as after a cancel. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `ReservationStatusChanged`, `_hold_added_devices_after_edit`, `_release_exclusive_devices_best_effort`) \
  Pinned by: `services/reservations/tests/test_reservation_patch_hold.py` (`test_active_add_reserves_only_after_the_edit_committed`, `test_active_add_inventory_failure_is_retried_logged_and_the_edit_stands`, `test_active_remove_inventory_failure_is_logged_and_the_edit_stands`, `test_commit_failure_writes_nothing_to_inventory`, `test_patch_losing_its_status_guard_keeps_nothing`, `test_an_edit_takes_nothing_back_from_a_cancel_that_commits_after_it`, `test_patch_route_answers_409_when_the_status_guard_loses`); `services/reservations/tests/test_reservation_patch_race_live_pg.py` (`test_cancel_during_the_patch_checks_keeps_nothing_of_the_patch`, `test_cancel_during_the_post_commit_flip_leaves_the_added_device_released`, `test_patch_versus_cancel_jittered_around_the_patch_commit`); `services/reservations/tests/test_owed_release.py` (`test_a_device_taken_off_while_the_edit_that_added_it_reserves_it`); `services/reservations/tests/test_owed_release_live_pg.py` (`test_an_edit_whose_connections_are_lost_while_it_reserves_answers_all_the_same`); `services/reservations/tests/test_coverage_gaps.py` (`test_update_reservation_add_exclusive_device_marks_reserved`, `test_update_reservation_remove_exclusive_device_marks_available`)
- **RES-PATCH-11.** Removing devices from an `ACTIVE` reservation records them in
  `pending_fork_prune_device_ids` in the edit's transaction, unioned with any ids still
  pending, less every device the reservation holds after the edit (RES-FORK-27), then
  asks cabling to prune the removed ones from the fork (RES-FORK-16). The union
  compares ids, not spellings: a stored marker counts only when it is a non-empty list,
  and then only its entries whose text parses as a UUID, written back in canonical form,
  each id once; any other stored value (a number, a boolean, a string, an object) is
  treated as empty. When the union discards a corrupt stored value or entry (JSON `null`
  and an empty list are empty, not corrupt), it logs at ERROR after the edit commits,
  with `action` `pending_prune_corrupt_marker_discarded`, the stored value's type name,
  and, for a list, the number of entries it dropped (`discarded_entries`; null when the
  whole value was dropped), never the stored text. An edit that loses its status guard
  (RES-PATCH-10) keeps nothing, leaves the stored marker as it was, and logs no
  discard (issue #1554). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_write_prunes_owed_after_edit`, `_union_prune_marker`, `_parse_prune_marker_entry`, `_prune_removed_devices_from_fork_best_effort`) \
  Pinned by: `services/reservations/tests/test_pending_fork_prune.py` (`test_patch_remove_writes_marker_with_the_edit`, `test_patch_remove_unions_into_existing_marker`, `test_a_patch_over_a_corrupt_marker_answers_200_and_stores_only_the_removed_ids`, `test_a_patch_over_an_empty_marker_stores_the_removed_ids_and_logs_nothing`, `test_a_patch_union_keeps_stored_ids_in_canonical_form_once`, `test_a_patch_union_of_valid_canonical_entries_logs_nothing`); `services/reservations/tests/test_reservation_patch_hold.py` (`test_a_corrupt_marker_discard_is_logged_only_when_the_edit_commits`, `test_a_removal_from_a_pending_row_owes_no_fork_prune`)
- **RES-PATCH-12.** Adding a device wires nothing; its connections are built only by a
  later fork save. By decision (ADR 0009 Decision 6). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`) \
  Pinned by: `tests/integration/test_device_set_patch_wiring.py` (`test_patch_add_wires_nothing_until_fork_save_and_remove_releases`)
- **RES-PATCH-13.** Every successful edit stages `reservation.updated` in its
  transaction, with `end_time_changed` true and `end_time` set (the new end in UTC, ISO
  8601) only when the end's instant changed. Its `user_id` is the owner, also when an
  admin made the edit (issue #2164), so notifications tells the owner. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_update_reservation_metadata_only_omits_end_time`, `test_update_reservation_changed_end_time_is_flagged_and_carried`); `services/reservations/tests/test_owner_scoped_access.py` (`test_admin_patch_of_another_users_reservation_applies_and_tells_the_owner`); `services/reservations/tests/test_reservation_patch_end_time_utc.py` (`test_patch_end_time_is_judged_by_its_instant`, `test_patch_end_time_is_judged_against_now_by_its_instant`); `services/reservations/tests/test_reservation_patch_end_time_live_pg.py` (`test_free_extension_stores_the_instant_in_every_offset_form`)
- **RES-PATCH-14.** The Edit devices dialog's Add list asks for one page of 50 candidates
  for its search text and hides the devices already selected; when the server's `total`
  is larger than the page it returned, the dialog says `Matching devices not listed: <total minus page
  rows>. Type more of the name to narrow the list.` under the
  list, counted against the page the server returned, so the number stays true however
  many of the page's rows are hidden as already selected. While the read for new search
  text is on its way the list keeps the previous rows and hides that line, whose count
  belongs to the previous text. A failed read shows the shared load error (`Could not
  load available devices.` with Retry) in place of the list, never `No available devices
  found`, which needs a successful empty answer; a failed refresh while the list shows
  rows keeps them and shows `Could not refresh available devices.` with the reason and
  Retry above the list, with no alert (issue #1590). For an admin or superadmin on another
  user's reservation the list marks each candidate the server would refuse because the
  reservation's owner cannot see it (issue #2169): one that is not on the reservation and
  is outside the ids of RES-PATCH-16's answer. A marked candidate is shown the way a busy
  one is (RES-AVAIL-8): a row that is not a button element, exposed as a disabled button
  out of the Tab order and named `<device>: <owner_name> cannot see this device`, with
  that reason on the row; `The owner cannot see this device` when `owner_name` is empty
  or blank, and never any part of an id. A device that is busy too shows the owner's
  reason alone, since waiting for it would not help. A device added before the answer
  came shows the reason in the selected list, and Save stays enabled, since the server
  judges the save. Marking hides no row, so the count above and the empty state do not
  change. While the answer is loading nothing is marked and nothing is said. After the
  read failed (an error status, no answer, or a body of another shape) nothing is marked
  and the line `Could not check which devices <owner_name> can see. The save checks it.`
  (`the owner` for an empty or blank name) stands above the list, announced as a status.
  A later read that fails takes the marks away. Nothing is read, marked, or said for the owner, whatever
  their role, or on a reservation that is neither `PENDING` nor `ACTIVE`, and an answer
  of `judged` false marks nothing. The answer is read when the dialog opens, again when
  the window regains focus, and again after a reservation change the page made, and is
  not kept once the dialog closes. The marks are as of the last read: a device the owner
  was given since stays marked, with no Add, until the next read, and one taken from them
  since stays unmarked and is refused by the save. \
  Enforced in: `frontend/src/components/reservations/EditDevicesModal.tsx` (`EditDevicesModal`, `EDIT_DEVICES_PAGE_SIZE`); `frontend/src/lib/ownerDeviceAccess.ts` (`ownerDeviceAccess`, `ownerCannotSeeLabel`); `frontend/src/lib/nameLabels.ts` (`ownerLabel`); `frontend/src/hooks/useOwnerDeviceAccess.ts` (`useOwnerDeviceAccess`); `frontend/src/api/reservations.ts` (`useOwnerDeviceAnswer`, `fetchOwnerDeviceAnswer`); `frontend/src/lib/reservationStatus.ts` (`addsForAnotherOwnerAs`); `frontend/src/components/devices/OwnerDeviceAccess.tsx` (`OwnerCannotSee`, `OwnerAccessNotice`); `frontend/src/components/ui/MoreMatchesNotice.tsx` (`MoreMatchesNotice`) \
  Pinned by: `frontend/src/test/components/EditDevicesModal.test.tsx` (`lists the page and says how many more match, asking for one page of 50`, `counts past the page the server returned, not the rows left after hiding selected ones`, `while a new search is on its way, the previous rows stay and the notice is hidden`, `says nothing more when the page holds every match`, `a failed read shows the load error and no notice`, `a failed refresh keeps the rows under a refresh notice, with no alert`, `shows an empty state when no available devices are returned`, `for an %s, marks exactly the candidates outside the answer`, `leaves the count of further matches as the server gave it`, `never marks a device already on the reservation, taken off the list and offered again`, `marks nothing and says nothing when nothing is judged (an admin owner)`, `asks nothing for %s`, `while the answer loads, marks nothing and says nothing; then marks`, `after %s, marks nothing and shows the line`, `drops its marks when a later read of the answer fails`, `does not keep the answer once the dialog closes: reopened, it asks again and marks nothing until told`, `asks again when the window regains focus, and marks by the new answer`, `uses the fixed words when the owner's name is blank, and never part of an id`, `writes the fixed words in the line too`, `gives the owner's reason, not the busy one, for a device that is both`); `frontend/src/test/lib/ownerDeviceAccess.test.ts` (`marks exactly the devices outside the answer that are not on the reservation`, `marks nothing when %s`); `frontend/src/test/lib/reservationStatus.test.ts` (`the edit helpers by caller and status (issue #2164)`); `tests/e2e/test_admin_edits_any_reservation_playwright.py` (`test_an_admin_edits_a_regular_users_active_reservation_and_another_user_cannot`); `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a %s failure shows the load error with its reason, never the empty text`)
- **RES-PATCH-15.** Every PATCH that sets the end time or changes the device set,
  widening or not, after every inventory and cabling call but the one of RES-FORK-27 and,
  when it extends or adds,
  once its conflict checks under the device locks passed (RES-CONFLICT-4), locks its own
  reservation row with a `SELECT ... FOR UPDATE` and reads it again before it changes
  anything: unless its status, end time, and device set are still those the PATCH read,
  nothing of the edit is kept. A moved status answers RES-PATCH-10's 409 (log action
  `reservation_update_lost_race`), whatever else moved with it; otherwise a moved end
  time or device set, which only another edit of the same reservation commits, answers
  409 `Reservation was changed by another edit during the update; nothing was changed`
  (log action `reservation_update_concurrent_edit`). So every write of `end_time` or of
  the device set is made against the row as confirmed under its lock, and whether the
  edit widens a hold is judged against that row: two edits of one reservation (one
  adding a device, one extending) can never both stand when each judged only its own
  half of the final hold; a shortening judged against a stale end cannot lengthen a row
  another edit shortened further, over a booking made in the span that edit freed; an
  extension that judged only the span past the end it read cannot stand on a row
  shortened since; and two removals of one device cannot both delete its membership.
  The row lock is the one RES-PATCH-10's compare-and-swap UPDATE takes on every PATCH,
  held to the commit; the re-read takes it before the edit writes, and after every
  device lock. A PATCH that sets no end time and leaves the device set as it is (a
  purpose-only edit) does not re-read: it writes only the purpose and `modified_by`,
  under that compare-and-swap. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_assert_row_as_read`, `ReservationChangedDuringEdit`, `RESERVATION_CHANGED_DURING_EDIT`) \
  Pinned by: `services/reservations/tests/test_reservation_booking_race_live_pg.py` (`test_an_add_and_an_extension_of_one_reservation_never_both_stand`, `test_an_edit_judged_against_a_stale_read_never_lengthens_the_committed_row`, `test_an_extension_read_before_a_shortening_committed_is_refused`, `test_two_removals_of_one_device_from_one_reservation`, `test_random_booking_writers_never_overlap`); `services/reservations/tests/test_booking_gate.py` (`test_a_widening_edit_refuses_a_row_another_edit_changed_since_it_read_it`, `test_a_narrowing_edit_refuses_a_row_another_edit_changed_since_it_read_it`, `test_a_widening_edit_of_an_unchanged_row_passes_the_re_read`, `test_the_route_answers_the_concurrent_edit_refusal_as_a_plain_409`, `test_an_edit_that_widens_no_hold_takes_no_lock`)
- **RES-PATCH-16.** `GET /{id}/owner-device-access` answers which devices the caller may
  add to the reservation for its owner, so the page can mark what RES-PATCH-7 and
  RES-FORK-4 would refuse (issue #2169). The owner or any admin, in every status; anyone
  else, and an unknown id, gets 404 `Reservation not found` before any other service is
  asked. The answer is the judge's own: this route and the judge of both saves take it
  from one function (`owner_device_access`). It is `{"judged": false}`, with nothing
  else, for the caller's own reservation (nothing is read, whatever the caller's role)
  and for an owner who is an active admin or superadmin (only the role is read).
  Otherwise it is `{"judged": true, "device_ids": [...]}`: the owner's visible device ids
  as RES-PATCH-7 reads them, with the caller's own token, sorted, an empty list for an
  owner who sees none. An added device in the list passes RES-PATCH-7's owner rule, and
  one outside it is refused; a device already on the reservation is never judged, in the
  list or not. The answer says nothing about the edit's other rules (status, window
  conflicts, topology type). When the owner's role or visibility cannot be read it is 503
  with RES-PATCH-7's words. It tells an admin nothing new: whether an account is an
  active admin is in auth's user list, and inventory answers an admin the visible devices
  of any user; a regular user gets `judged` false for their own reservation or the 404,
  so nothing about anyone's visibility. No pooled database connection is held during the
  two reads. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_owner_device_access`, `_owner_visible_device_ids_reader`); `services/reservations/app/services/reservation_service.py` (`owner_device_access`, `_judge_added_devices_for_owner`, `_owner_is_admin`); `services/reservations/app/schemas/reservation.py` (`OwnerDeviceAccessResponse`) \
  Pinned by: `services/reservations/tests/test_owner_device_access.py` (`test_the_owner_is_not_judged_and_nothing_is_read`, `test_an_admin_owner_is_not_judged_and_their_devices_are_not_read`, `test_a_regular_owner_answers_exactly_the_devices_they_see`, `test_a_regular_owner_who_sees_nothing_is_judged_against_an_empty_list`, `test_the_answer_does_not_depend_on_the_status`, `test_an_unreadable_role_is_503_and_the_devices_are_not_read`, `test_no_internal_token_is_503_and_nothing_is_read`, `test_an_unreadable_visibility_is_503`, `test_anyone_who_may_not_edit_the_reservation_gets_the_unknown_ids_404`, `test_no_database_connection_is_held_while_the_owner_is_read`, `test_the_answer_and_every_save_agree_on_each_device`, `test_the_judge_accepts_every_id_of_the_answer_and_refuses_every_other`, `test_no_reader_is_no_answer`); `tests/integration/test_admin_edits_any_reservation.py` (`test_the_owners_device_access_says_what_an_admins_add_gets`, `test_a_plain_admin_adds_to_the_superadmins_reservation_a_device_outside_every_group`, `test_another_regular_user_can_change_nothing`)

**Out of scope.** The fork prune itself and the wiring release are cabling's and
execution's (`provisioning-and-wiring.md`).

### 8.9 Listing, sorting, search, and filters

**What it does.** Users see their own reservations; admins can switch to everyone's. The
list sorts from its column headings, searches purpose text or an id prefix, and filters
by status, category, and period. Choices are remembered per user.

**Surfaces.** User interface `frontend/src/pages/ReservationsPage.tsx`, saved filter in
`frontend/src/lib/reservationFilters.ts`, status polling in
`frontend/src/lib/statusPolling.ts`, the Topology column's names in
`frontend/src/lib/topologyNames.ts`; route `GET /` (its parameters are listed under
section 5), and cabling's `GET /topologies` for the names (`topology.md`, TOPO-LIST-7).

**Rules.**

- **RES-LIST-1.** Without `all`, the list holds only the caller's own reservations;
  `all=true` lists everyone's and is admin-only. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_my_reservations`); `services/reservations/app/services/reservation_service.py` (`list_user_reservations`, `list_all_reservations`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_list_all_true_forbidden_for_non_admin`, `test_list_all_true_admin_sees_every_user`, `test_user_b_cannot_list_user_a_reservations`)
- **RES-LIST-2.** Every filter is ANDed after the visibility clause, so no filter or
  sort can reveal a row outside the caller's set. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_apply_list_filters`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_search_by_id_never_reveals_another_users_row`, `test_visibility_enumeration_non_admin_never_sees_foreign_rows`)
- **RES-LIST-3.** `sort_by` is one of `start_time`, `end_time`, `status`,
  `purpose_category`, `user_id`, `created_at` (default `created_at`) and `sort_dir` one of
  `asc`, `desc` (default `desc`); anything else is 422. The activity figure on each item
  (RES-ACTIVITY-11) is not a sort key or a filter, and the page's Activity heading is not
  a sort control. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`ReservationSortField`, `ReservationSortDir`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_sort_default_matches_todays_ordering`, `test_sort_unknown_sort_by_is_422`, `test_sort_unknown_sort_dir_is_422`); `frontend/src/test/pages/ReservationsPageActivity.test.tsx` (`is a plain heading, never a sort control (RES-LIST-3)`)
- **RES-LIST-4.** Every ordering is tiebroken by id ascending, so pages never overlap or
  skip. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_reservation_order_by`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_sort_tiebreak_keeps_pagination_stable`, `test_sort_pagination_disjoint_and_ordered`)
- **RES-LIST-5.** `status` sorts alphabetically by the status name on every database. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_reservation_order_by`) \
  Pinned by: `services/reservations/tests/test_reservation_sort_live_pg.py` (`test_sort_by_status_ascending_is_alphabetical_on_postgres`)
- **RES-LIST-6.** `search` (at most 200 characters) is a case-insensitive substring
  match on purpose, with `%` and `_` literal; a term of 8 to 32 hex digits, hyphens
  ignored, also matches ids starting with it. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_apply_list_filters`, `_id_prefix_term`, `ID_PREFIX_MIN_HEX`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_search_is_case_insensitive_substring_on_purpose`, `test_search_treats_like_metacharacters_literally`, `test_search_matches_short_id_prefix_and_full_id`, `test_id_prefix_term`)
- **RES-LIST-7.** `purpose_category` must be a configured category or `none` (no
  category); any other value is 422 with RES-PURPOSE-1's wording, which does not hold
  the submitted value. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_my_reservations`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_purpose_category_value_and_none`, `test_purpose_category_unknown_is_422_with_pinned_message`)
- **RES-LIST-8.** Time bounds must carry a timezone; `*_after` is inclusive and
  `*_before` exclusive, compared by instant. A bound whose instant has no UTC
  equivalent (an offset near year 1 or year 9999) is 422 `<parameter> must fall between
  0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC`, never a
  500 (issue #1523). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_apply_list_filters`); `services/reservations/app/routers/reservations.py` (`_as_utc`); `services/common/herd_common/timeutil.py` (`to_utc_instant`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_window_bounds_are_half_open`, `test_window_bad_or_naive_timestamp_is_422`, `test_window_bound_with_offset_is_compared_by_instant`, `test_window_bound_with_no_utc_equivalent_is_422`, `test_window_bound_at_the_edge_of_the_utc_range_is_accepted`)
- **RES-LIST-9.** `total` is the filtered total. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`list_user_reservations`, `list_all_reservations`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_total_is_filtered_total_across_pages_and_sort`)
- **RES-LIST-10.** The page maps Period to bounds from one anchor instant fixed when a
  filter changes: Upcoming is `starts_after`, Current is `starts_before` plus
  `ends_after`, Past is `ends_before`. \
  Enforced in: `frontend/src/lib/reservationFilters.ts` (`reservationListFilters`) \
  Pinned by: `frontend/src/test/lib/reservationFilters.test.ts` (`maps each period onto the half-open window at the anchor`); `frontend/src/test/pages/ReservationsPageFilters.test.tsx` (`paging keeps the period anchor fixed`)
- **RES-LIST-11.** A saved filter value that no longer exists (status, period, or a
  removed category) falls back to All and is never sent. A saved category is checked
  against the configured categories by the rule of INV-LIST-8 (issue #2226): only a read
  of that list that succeeded can say it is gone; it then stays stored, and
  applies again if the category is configured again, until the person picks a category or
  clears the filters (OPS-PREF-15). While
  the list is loading (the reservations query waits, and the page shows its loading state
  and no reservation) or its read has failed, or answered
  without a list, the category stays saved. After a failed
  read the page asks for the reservations without the Category filter and shows, beside
  it, `Could not load categories.` with the reason and Retry, and, when a category is
  saved, `Your saved Category filter is not applied until the categories load.` That error stays, its button reading
  `Retrying...` while the list is read again, until it is read. The select
  shows the saved category meanwhile, an explicit All or Clear filters erases it at any
  moment, and it applies, from the first page and under a fresh period anchor
  (RES-LIST-10), once a read succeeds and has it.
  From the first keystroke that makes the search box's text differ from the search applied
  until it is applied, 300 ms after the last keystroke, and then, as after a changed
  filter, sort, page, or "All reservations" toggle, while the request is out, the
  reservations listed do not answer the filters shown (issue #2252): their selection boxes
  and each row's Cancel and Release ignore a click but keep the focus (`aria-disabled`),
  an earlier selection is dropped, no bulk action is offered, and an open confirmation of
  a row's Cancel closes. Confirm, of a row's Cancel or of a bulk action, acts only while
  its dialog is open. While the request is out the rows are also dimmed (`aria-busy`),
  under a `Loading reservations...` status only a screen reader gets. A row's Details
  stays live.
  A text typed and erased before the saved preferences are read is a choice too
  (INV-LIST-8).
  An empty previous view shows `Loading reservations...` instead.
  A background read of the same view (a poll, a return to the window) dims nothing and
  keeps the selection.
  Unclassified (`none`) is not an entry of the list and is sent without a check. \
  Enforced in: `frontend/src/lib/reservationFilters.ts` (`parseSavedReservationFilter`); `frontend/src/hooks/useCheckedFilter.ts` (`checkFilter`, `useCheckedFilter`); `frontend/src/components/ui/FilterListError.tsx` (`FilterListError`); `frontend/src/lib/rowsOnScreen.ts` (`rowsOnScreen`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `frontend/src/test/lib/reservationFilters.test.ts` (`drops a stale status or period and a non-string field`); `frontend/src/test/pages/ReservationsPageFilters.test.tsx` (`never sends a stale saved value`); `frontend/src/test/hooks/useCheckedFilter.test.ts` (`checks a value against a list that is %s`, `applies %j whatever state the list is in`, `stays failed with its reason while a failed list is read again, until it is read`); `frontend/src/test/pages/rowsDuringTypedSearch.test.tsx` (`%i ms after a keystroke nothing is selected or sent, and the rows that answer it act`, `a confirmation opened before the keystroke sends nothing %i ms after it`, `a text erased before it applies makes the same rows live again, with nothing selected`, `a saved search that arrives after a text was typed and erased does not leave the rows inert`, `a row control that destroys nothing stays live`, `acts on its own row while the rows answer the filters shown`, `closes at a keystroke, and an erased one does not open it again`, `its Confirm sends nothing once %s closed it`, `Confirm of the closed bulk confirmation sends nothing, and of the open one acts`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is no search, applied and saved, when the first read answers $when`, `is no search, applied and saved, when the first read ends in $how and $again reads again`, `a text $what ends as the last one, applied and saved once`); `frontend/src/test/pages/savedFilterChecked.test.tsx` (`a %s change keeps the saved value in what is saved, and no later save drops it`, `a typed search keeps the saved value in what is saved`, `an explicit All erases the saved value for good`, `Clear filters is offered for the saved value alone, and erases it`, `while the list loads, holds the rows, shows no error, and saves nothing by itself`, `a failed list shows the rows unfiltered under the error, and Retry applies the saved filter`, `while a Retry runs, the error, its sentence, and the focus on its button stay, and the rows stay live`, `a return to the window that reads a failed list again never removes the error`, `while the list loads, rows fetched before are not shown under another filter`, `while the list loads, no row can be selected and no bulk action is offered`, `after a failure, another filter's rows are asked for at once, and until they come the old ones cannot be selected`, `while a changed filter's rows load, a status says so and a focused %s box keeps the focus`, `a background read of the same view dims nothing and keeps the selection`, `an empty previous view says it is loading, undimmed, not that nothing matches`, `when Retry applies the saved filter, the list goes back to its first page`, `with no saved value, a failed list shows the error without the saved-filter sentence`, `a value the loaded list lacks is not sent, and a save of another filter does not name it`, `a saved Unclassified is sent while the category list is failed: it is not checked`, `an answer with no category list is a failed read, so the saved value is kept`, `a Retry that applies the category takes a fresh period anchor, as choosing it does`); `tests/e2e/test_reservations_filters_playwright.py` (`test_a_saved_category_filter_outlives_a_failed_category_list`)
- **RES-LIST-12.** A heading click cycles ascending, descending, then back to the
  default, and the choice persists per user. \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`cycles a heading through ascending, descending, and back to the default on a third click`, `persists the chosen sort through the preferences store`)
- **RES-LIST-13.** A reservation is in flight when its status is not one the browser
  lists at rest (`PENDING_PROVISION`, or a status this build does not know), or when it
  is `PENDING` with its start passed or `ACTIVE` with its end passed, the instants at
  which section 4 gives the expiration sweep a transition to make; `COMPLETED`,
  `CANCELLED`, and `FAILED` never are (issue #1331). A window boundary that passes while
  nothing is polling is seen at the next read (a refocus, a mutation, a remount). The
  browser dates each transition in flight from the record, never from when the page
  opened: a `PENDING` from its start, an `ACTIVE` from its end, and a
  `PENDING_PROVISION` or unknown status from `updated_at`, the row's latest write, which
  is at or after the moment it entered that status (its start when an answer has no
  `updated_at`). \
  Enforced in: `frontend/src/lib/statusPolling.ts` (`RESERVATION_STATUSES_AT_REST`, `reservationInFlight`, `reservationInFlightSince`) \
  Pinned by: `frontend/src/test/lib/statusPolling.test.ts` (`lists every known status at rest except PENDING_PROVISION`, `decides whether %s is in flight`, `treats the start instant itself as passed`, `dates a reservation in flight for %s`)
- **RES-LIST-14.** While any row on the page shown is in flight (RES-LIST-13), the list
  re-reads that same page, with its sort and filters, every 4 seconds, and stops once no
  row is; it stops too after a read fails, and polls only while the browser tab is
  visible. Once every row in flight has been in flight for more than 15 minutes, dated
  as RES-LIST-13 says, it re-reads every 30 seconds instead, since such work can stay in
  flight for hours (RES-SWEEP-2, RES-SWEEP-8); a time that does not parse counts as
  recent. A re-read keeps the selection and the open detail dialog. Each open view adds
  one list read per 4 seconds while a row is in flight, or per 30 seconds once all of
  them are past 15 minutes (issue #1331). \
  Enforced in: `frontend/src/api/reservations.ts` (`usePaginatedReservations`); `frontend/src/lib/statusPolling.ts` (`pollWhileInFlight`, `statusPollInterval`, `newestInFlightSince`, `STATUS_POLL_INTERVAL_MS`, `STATUS_POLL_SLOW_INTERVAL_MS`, `STATUS_POLL_STALE_THRESHOLD_MS`) \
  Pinned by: `frontend/src/test/api/reservationPolling.test.tsx` (`refetches the same page while a listed row is in flight, and stops once none is`, `stops polling the list when a fetch fails, instead of looping on the error`, `does not poll a page whose rows are all at rest`, `keeps the list at 4 seconds while any in-flight row is recent, and slows it once none is`); `frontend/src/test/lib/statusPolling.test.ts` (`polls every 4 seconds while the last answer is in flight`, `polls every 30 seconds once the work has been in flight past the threshold`, `does not poll in the error state, even over an earlier answer in flight`, `polls every 30 seconds past 15 minutes in flight`, `picks the interval for work in flight since %s`, `takes the most recent start of several, null for none, and NaN over any number`); `frontend/src/test/pages/ReservationsPage.test.tsx` (`refreshes the list while a row provisions, keeping the open dialog and the selection, then stops`)
- **RES-LIST-15.** The list's Topology column shows each row's topology by its NAME,
  read for the page shown in one request per 100 distinct topology ids through cabling's
  `GET /topologies` `id` filter (TOPO-LIST-7), never one per row; the read follows a
  rename, since it is keyed under the topologies the app reads again after any topology
  change. The name sits in a `<bdi>` holding `containedText` of it, cut to the cell, with
  the whole name in the cell's `title` (issue #1854). Where the name cannot be had the
  cell says so in words, never with the id: `Loading` while the read is out, `Deleted
  topology` for an id the answer leaves out, `Name not available` when the read failed,
  answered a shape it cannot read, or answered a topology it did not ask for (a cabling
  that ignores the `id` filter answers its first page, which says nothing about the ids it
  leaves out), and `Unnamed topology` for an empty name; a row with no topology shows `-`. An answer that arrived is kept over a later failed re-read. The
  column beside it, headed `Type`, holds the row's `topology_type`. Neither column sorts
  (RES-LIST-3) (issue #2140). \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`TopologyCell`, `ReservationRow`, `ReservationsPage`); `frontend/src/api/topologies.ts` (`fetchTopologyNames`, `useTopologyNames`, `TOPOLOGY_NAMES_CHUNK`); `frontend/src/lib/topologyNames.ts` (`topologyNameText`, `TOPOLOGY_NAME_LOADING`, `TOPOLOGY_DELETED`, `TOPOLOGY_NAME_UNAVAILABLE`, `UNNAMED_TOPOLOGY`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`heads the name column Topology and the type column Type, and has no Topo ID heading`, `names each row's topology from one read of the page's distinct ids, never the id`, `holds the name in a <bdi> as contained text, with the whole name in the cell's title`, `says Deleted topology for an id the read leaves out`, `says Name not available after %s, never Deleted topology`, `says Loading while the read is out`, `asks nothing when no row on the page has a topology`); `frontend/src/test/lib/topologyNames.test.ts` (`is null for a row with no topology, whatever the read`, `answers the name the read holds`, `says Deleted topology for an id the read answered without`, `says Unnamed topology for an empty name`, `says Loading with no answer yet, and Name not available after a failure`, `keeps an answer that arrived over a later failed re-read`, `never answers the id, for any id and read`, `asks 100 distinct ids per read and joins the answers`, `fails on an answer it cannot read rather than reading it as no topologies`, `fails on an answer that holds a topology it did not ask for, rather than calling the rest deleted`); `tests/e2e/test_reservations_topology_name_playwright.py` (`test_a_regular_user_reads_the_topology_name_and_a_deleted_one_in_words`)
- **RES-LIST-16.** `id`, repeated, at most 100 (`RESERVATION_LIST_MAX_IDS`), keeps only
  the reservations whose id equals one of those ids, never a prefix or a text match, and
  narrows the caller's set like every other filter (RES-LIST-2): with `all=true`, which
  stays admin only (a regular user gets RES-LIST-1's 403), any user's reservation;
  without it, only the caller's own. An id with no such reservation is left out of the
  answer and a repeated id counts once. More than 100, or an id that is not a UUID, is
  422; no `id` is no filter. The page's admin lookup of one reservation reads through it
  (RES-VIEW-4, TOPO-UIFORK-11, and the reservations a Connections sharing refusal names,
  `topology.md`; issue #2164), and so does the Grants page's read of the reservations its
  grants name (IAM-ACL-16, `identity-and-access.md`; issue #2152). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_my_reservations`, `RESERVATION_LIST_MAX_IDS`); `services/reservations/app/services/reservation_service.py` (`_apply_list_filters`, `ReservationListFilters`) \
  Pinned by: `services/reservations/tests/test_reservation_list_filters.py` (`test_id_filter_returns_only_that_row_for_an_admin_whoever_owns_it`, `test_id_filter_is_equality_never_a_prefix`, `test_id_filter_takes_repeated_ids_and_counts_a_repeat_once`, `test_many_rows_whose_purpose_holds_the_id_never_hide_the_row`, `test_id_filter_with_all_is_refused_for_a_regular_user`, `test_id_filter_never_shows_a_regular_user_another_users_row`, `test_id_filter_refuses_an_id_that_is_not_a_uuid`, `test_id_filter_takes_100_ids_and_refuses_101`, `test_id_filter_narrows_with_the_other_filters`); `tests/integration/test_admin_edits_any_reservation.py` (`test_an_admin_edits_a_regular_users_active_reservation`)
- **RES-LIST-17.** A filter or sort changed before the saved preferences are read is
  held, not sent, whether their read is still out or has failed, and is saved merged over
  the stored values once a read succeeds; stored filters that arrive then apply from the
  first page and under a fresh period anchor (RES-LIST-10; OPS-PREF-12, issue #2253). \
  Enforced in: `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `mergeUnsavedFilter`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is not sent while the read is %s, then saved once over what was stored`, `stored filters that arrive late apply from the first page`, `a late read takes a fresh period anchor for a saved period`)

**Out of scope.** The `/api/v1` facade forwards only `skip` and `limit` by decision
(`integration.md`).

### 8.10 One reservation and the calendar

**What it does.** The owner opens a reservation by id. Anyone signed in sees the
calendar of everyone's reservations in a window, limited for non-admins to reservations
whose devices they can all see.

**Surfaces.** User interface `frontend/src/components/reservations/ReservationDetailModal.tsx`
(its Inventory tab is `frontend/src/components/reservations/ReservationInventoryTab.tsx`)
and `frontend/src/pages/ReservationCalendarPage.tsx`; routes `GET /{id}` and
`GET /calendar`.

**Rules.**

- **RES-VIEW-1.** `GET /{id}` answers only the owner; anyone else gets 404. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`get_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_user_b_cannot_get_user_a_reservation`)
- **RES-VIEW-2.** That includes an admin who does not own the reservation. By decision
  ([ROLES.md](../ROLES.md): owner only for every role); other services read this answer
  as an ownership check (execution's `_user_owns_reservation`, the assistant's first
  read, AI-CONV-1), so it stays owner only now that an admin may edit any reservation
  (issue #2164). The user interface reads another user's reservation for an admin
  through the list instead (RES-VIEW-4). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_by_id`) \
  Pinned by: `services/reservations/tests/test_owner_scoped_access.py` (`test_non_owner_admin_get_by_id_is_404`)
- **RES-VIEW-3.** The detail modal's Inventory tab lists the booked devices; expanding
  one shows its ports and, for each port, the device and port it is cabled to, read from
  every connection of the device across all pages. A failed ports read shows the shared
  load error (`Could not load this device's ports.` with Retry) in place of the port
  table, never `No ports`, which needs a successful empty answer; a device whose ports
  read answered empty shows `No ports` whatever its connections read did. For a device
  with ports, a failed connections read shows `Could not load this device's
  connections.` with Retry in place of the table, never a column of `-` that reads as
  unconnected, and until both reads have answered the panel shows `Loading ports...`. A
  failed connections refresh while the table shows keeps the peers and shows `Could not
  refresh this device's connections.` with the reason and Retry above the table, with no
  alert (issue #1590). \
  Enforced in: `frontend/src/components/reservations/ReservationInventoryTab.tsx` (`DevicePortsDetail`); `frontend/src/api/connections.ts` (`useDeviceConnections`) \
  Pinned by: `frontend/src/test/components/ReservationInventoryTab.test.tsx` (`expanding a row loads its ports and shows the no-ports state`, `expanding a row renders ports and links connected peers`, `a device with no ports shows No ports even when its connections read fails`, `a failed connections refresh keeps the peers under a refresh notice, with no alert`); `frontend/src/test/pages/pageLoadFailureFollowUp.test.tsx` (`a %s failure shows the load error with its reason, never the empty text`, `shows the port as unconnected only after the connections read answered`, `while the connections read is on its way, no port reads as unconnected`)
- **RES-VIEW-4.** When the caller owns the reservation, or is an admin or superadmin,
  the detail modal reads it and shows that answer once it arrives, re-read while it is
  in flight (RES-LIST-13), every 4 seconds and every 30 seconds once in flight for more
  than 15 minutes, as RES-LIST-14 says, and not after a failed read; until it answers,
  or when it fails, the modal shows the list row it was opened from, and after a failure
  `Could not refresh this reservation.` with the reason and Retry above it. Each read sends
  one request. The owner's read, and an admin's or superadmin's read of their own
  reservation, is `GET /{id}`. An admin's or superadmin's read of a reservation the
  clicked row shows to be another user's is the admin lookup alone, `GET /?all=true`
  with the exact `id` filter (RES-LIST-16), and never `GET /{id}`, which answers only
  the owner (RES-VIEW-2); the returned row whose id is the one asked for is the answer,
  and a lookup with no such row is a failed read (issue #2164: an admin's edit starts
  from the stored row, as the owner's does). A regular user who does not own the
  reservation (a block on the calendar) sends no read, sees the clicked row unchanged,
  and it does not refresh in the modal; their Wiring tab then never counts the
  reservation in flight, since it polls only on its own rows and the fork version
  (`provisioning-and-wiring.md`, WIRE-STATUS-9). A new answer keeps the open tab. The
  topology editor, which knows only the reservation's id, reads it by id and, for an
  admin or superadmin, on a 404 through the same admin lookup; it never polls (issue
  #1331, TOPO-UIFORK-11). \
  Enforced in: `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/api/reservations.ts` (`useReservation`, `fetchReservationAsAdmin`, `fetchOtherUsersReservationAsAdmin`, `fetchAnyReservation`); `frontend/src/lib/reservationStatus.ts` (`reservationReadAs`, `ReservationReadMode`) \
  Pinned by: `frontend/src/test/components/ReservationDetailModal.test.tsx` (`a regular user who does not own the reservation sends no read`, `an %s who does not own the reservation reads it through the admin lookup alone and shows it`, `an %s's lookup that answers another reservation is not shown: the snapshot stays`, `an %s's own reservation is read by id alone, with no lookup`, `the owner's modal sends the by-id read alone (the twin of the cases above)`, `shows the reservation read by id over the clicked row's snapshot`, `keeps the snapshot when the read fails`, `keeps the open tab when the live answer arrives`, `does not poll the rows on a frozen copy for a viewer who does not own it`, `polls the rows while the owner's live read says PENDING_PROVISION`, `re-reads the owner's reservation every interval while in flight, and stops at rest`); `frontend/src/test/lib/reservationStatus.test.ts` (`an %s reads another user's known row through the lookup alone, and by id otherwise`); `frontend/src/test/api/reservationPolling.test.tsx` (`refetches while PENDING_PROVISION and stops once ACTIVE`, `treats a status this build does not know as in flight`, `never polls for a caller that does not ask (the topology editor)`, `re-reads a reservation provisioning since long ago every 30 seconds, not every 4`, `switches from 4 to 30 seconds once the work passes the threshold`); `frontend/src/test/components/failedReadTable.test.tsx` (`the reservation behind the dialog`)
- **RES-VIEW-5.** The detail modal names each of the reservation's devices, in its
  Devices list and in its Activity table, by the device's name, through THE shared name
  source `useDeviceNames` (issue #2141), which every reservation screen uses but the
  Inventory tab (RES-VIEW-8): the
  device listing (here the page's own, passed in; elsewhere the hook walks it), which for
  a non-admin holds only DUTs and so leaves out the instance devices a dynamic request
  booked and a switch granted to their group, although they may read them
  (`inventory.md`), completed by ONE batch read (`POST /inventory/devices/batch`, which
  applies the caller's visibility with no DUT filter) for exactly the ids the listing
  lacks, sent once the listing has answered or failed (all the ids when it failed) and
  keyed on those ids sorted, so a new render or another order of the same ids asks
  nothing again; nothing is asked when the listing names every id. The dialog's own batch
  read asks for every device of the reservation instead (`readEach`), because its answer
  also says which names are links (RES-VIEW-12); a name it answers is shown over the
  listing's. When a refresh of a batch read fails, its last answer stays. A name that is empty
  or only white space counts as none. Where no name can be had the label is words in
  gray, never any part of the id (`reservationDeviceLabel`): `Loading name` while a read
  naming it is out; `Unnamed device` for a device the batch read returned with a name
  that is empty or only white space (one the caller may read); once the batch read answered without it, `Hidden device` for a
  non-admin (a device they may not see, or one that no longer exists: the batch cannot
  tell them apart) and `Unknown device` for an admin, whose reads hold every device that
  exists; `Unknown device` when the reads failed. No read returns more to a non-admin
  than before: the batch read answers only devices the caller may already read one by
  one. On a reservation that has ended the name it kept stands in for `Hidden device` and
  `Unknown device` (RES-VIEW-10). \
  Enforced in: `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`); `frontend/src/lib/deviceLabels.ts` (`reservationDeviceLabel`, `LOADING_NAME_LABEL`, `HIDDEN_DEVICE_LABEL`, `DeviceNameState`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/components/reservations/ActivitySection.tsx` (`ActivitySection`) \
  Pinned by: `frontend/src/test/hooks/useDeviceNames.test.tsx` (`names from the listing and asks the batch read once for exactly the ids it lacks`, `asks nothing when the listing names every id`, `asks the batch read for every id for a caller that needs each device, and answers those it returned (issue #2582)`, `keeps the batch read's last answer when a refresh of it fails`, `does not ask again on a new render, a new array, or another order of the same ids`, `waits for the listing before asking the batch read, and is pending meanwhile`, `is pending while the batch read is out, and failed once it fails`, `asks the batch read for every id when the listing fails`, `labels an id the batch read answered without, for a %s, %s`, `takes a given map in place of the listing, and reads no listing`, `asks nothing and is not settled while disabled`, `treats a name of only white space as none, and asks the batch read for it`, `a %s reads Unnamed device for a device the batch read returns with a name of only white space, never Hidden device`, `never answers any part of an id as text, in any state`); `frontend/src/test/lib/deviceLabels.test.ts` (`says Hidden device to a non-admin and Unknown device to an admin for an id the batch read answered without`, `says Loading name while a read is out (admin %s)`, `says Unknown device when no name could be had (admin %s)`, `says Unnamed device for a device returned with no name (admin %s)`, `the words are fixed`); `frontend/src/test/components/ActivitySection.test.tsx` (`names a device the batch read returns, for its owner who is a %s, in both places`, `says Hidden device to a regular user for an id the batch read answered without`, `says Hidden device to a regular user on someone else's reservation (the calendar's dialog) when the batch read leaves the device out`, `says Unknown device to an admin for an id the batch read answered without (one that no longer exists)`, `says Unknown device, not Hidden device and never the id, when the batch read fails`, `says Loading name, never the id, while the batch read is out`, `asks one batch read for every device, also when the listing names each, and shows the newer name`); `services/inventory/tests/test_dynamic_visibility.py` (`test_the_owners_listing_leaves_out_the_instance_device_the_batch_read_names`, `test_owner_sees_the_instance_device_their_live_reservation_holds`)
- **RES-VIEW-6.** Another page opens one reservation's detail dialog on the Reservations
  page by navigating there with the reservation in the history state
  (`openReservationState`); the page reads that state on every navigation (keyed on the
  location's key), also when it is already showing, opens the dialog on it at once, and
  replaces the history entry with one without it, adding no entry, so a reload or a
  return to the entry opens nothing. A booking the list does not show opens too.
  A state that does not hold an object with a non-empty string `id` and a `device_ids`
  list opens nothing. The dialog reads the stored reservation again (RES-VIEW-4). \
  Enforced in: `frontend/src/lib/openReservation.ts` (`openReservationState`, `reservationToOpen`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`opens the reservation another page asked for in its navigation state, once, and drops the request from history`, `opens the booking when Open reservation navigates to the page that is already showing, and adds no history entry`, `opens the booking when arriving from the editor, and a refresh of the consumed entry opens nothing`, `opens a booking the list does not show: the dialog reads it by id`, `opens nothing for %s`)
- **RES-VIEW-7.** The detail dialog's Routes tab is headed `Possible routes between these
  devices`, with the note `The shortest chains of lab cables between each pair of booked
  devices: one route for each sequence of devices passed through, shown on the ports of
  the first such chain found, at most 256 routes per pair. What HERD wired for this
  reservation, and on which ports, is on the Wiring tab.` above its route cards: it asks
  the batch pathfind (TOPO-PATH-1) for every pair of the reservation's devices with no
  port named, and the pathfind collapses chains through the same devices into one route
  (TOPO-PATH-4), so a route can run through other ports than a link drawn on the
  topology, and parallel cables between two devices show as one route. \
  Enforced in: `frontend/src/components/reservations/ReservationRoutesTab.tsx` (`ReservationRoutesTab`, `ROUTES_TAB_HEADING`, `ROUTES_TAB_NOTE`) \
  Pinned by: `frontend/src/test/components/ReservationRoutesTab.test.tsx` (`says what it shows: possible routes, one per device sequence, with the wiring on the Wiring tab, and asks pathfind with no port`)
- **RES-VIEW-8.** The detail dialog's Routes and Inventory tabs name every device by
  its name, for every role, and in words where no name can be had (issue #2141). The
  Routes tab names them through the shared name source of RES-VIEW-5, with its labels;
  the Inventory tab does not use that source. The Routes tab asks it once its routes
  are in, for every booked device and every hop the routes pass, so the tab sends at most
  one batch read; a route card's two ends and each hop show the label, and a hop the
  server redacted (no `device_id`, TOPO-PATH-9) keeps `Hidden device` and is asked about
  nothing. On the Inventory tab a device row's title comes from that device's own read
  (`GET /inventory/devices/{id}`, which answers every device the caller may read):
  `Loading name` while it is out, `Unnamed device` for a name that is empty or only white
  space, and on a 404 `Hidden device` for a non-admin and `Unknown device` for an admin,
  `Unknown device` on any other failure. The title stands beside the button that opens
  the row's ports (`<name>, ports`), and is a link by RES-VIEW-12. Each expanded row's `Connected To` column names
  the far end of each cable as the device page and the Inventory list do, from the cable
  list alone, by one rule for every viewer and in every status (`topology.md`,
  TOPO-CONN-15 and TOPO-CONN-16, issue #2154): a device the viewer may not see is named
  when the row's device is a device under test and reads `Hidden device` when it is
  anything else, such as a switch or a dynamic instance. On a reservation that has ended
  the name it kept stands in for `Hidden device` and `Unknown device` in the Routes tab's
  labels and an Inventory row's title, never in the `Connected To` column (RES-VIEW-10). \
  Enforced in: `frontend/src/components/reservations/ReservationRoutesTab.tsx` (`ReservationRoutesTab`, `hopLabel`); `frontend/src/components/reservations/ReservationInventoryTab.tsx` (`ReservationInventoryTab`, `rowNameState`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`) \
  Pinned by: `frontend/src/test/components/ReservationRoutesTab.test.tsx` (`names the instance device and the granted switch from one batch read, for the ids the listing lacks only`, `says Unknown device to an admin for an id the batch read answered without`, `says Loading name while the batch read is out and Unknown device when it fails, never the id`, `keeps Hidden device for a hop the server redacted, and asks nothing for it`, `renders a reachable route card with device names and hop count`); `frontend/src/test/components/ReservationInventoryTab.test.tsx` (`a %s's row whose device read answers %d reads %s, never the id`, `a row says Loading name while its device read is out`, `a row whose device read answers a name of only white space reads Unnamed device`); `frontend/src/test/lint/reservationDeviceNames.test.ts` (`no file but the shared source and the listed ones calls a raw name read`, `no reservation screen cuts a device's id`, `every honest cut still matches its line, so the list never outlives its reason`); `tests/integration/test_device_names_for_regular_users.py` (`test_a_regular_users_reads_name_the_granted_switch_and_the_one_they_may_not_see`); `tests/e2e/test_device_names_regular_user_playwright.py` (`test_a_regular_user_reads_device_names_on_the_calendar_routes_and_inventory_tabs`)
- **RES-VIEW-9.** Withdrawn (issue #2154): it described a route of this service that
  named the switches at the far ends of a reservation device's cables and no longer
  exists. The cable list, `GET /api/cabling/connections`, names the far ends of a device
  under test's cables, and of any other device's only those the caller may read
  (`topology.md`, TOPO-CONN-15).
- **RES-VIEW-10.** Every reservation answer carries `device_names`, the names RES-CREATE-24
  keeps, by device id: only once the reservation is `COMPLETED`, `CANCELLED`, or `FAILED`,
  and only for a device whose name is known; `{}` otherwise. Until it has ended inventory
  refuses to delete a device it holds (`inventory.md`), so its current name can be read and
  no other is needed. Only the reservation's owner and admins are answered it: every route
  but the calendar answers no one else, and the calendar empties it on another user's row
  for a non-admin, who gets that row only while every device of it is visible to them, so
  can read each name it has now (RES-CAL-3; a row with a deleted device they do not get at
  all). The screens show a kept name where `useDeviceNames` (RES-VIEW-5), or a row's own
  read on the Inventory tab (RES-VIEW-8), has none to give: the read answered without the
  device, or failed. A name a read answers always wins, so a renamed device that exists
  reads by its new name to anyone who may read it. To the owner a kept name stands in both
  for a device that was deleted and for one they may no longer see. Inventory never tells a
  non-admin which of the two it is (INV-VIS-6), so neither does the screen, and in both the
  name is one they could read when the device joined. For a device that still exists but is
  now hidden from them this departs from item 3 of issue #2150, by the project owner's
  decision of 2026-12-22, because they read that name when they booked, a name given to the
  device after it was hidden never reaches them, and inventory answers a regular user the
  same for a hidden device and a deleted one. `Hidden device` and `Unknown device` stay
  where no name was kept, and `Hidden device` for a device hidden from the owner of a
  reservation that has not ended. \
  Enforced in: `services/reservations/app/models/reservation.py` (`Reservation`, `ENDED_STATUSES`); `services/reservations/app/schemas/reservation.py` (`ReservationResponse`); `services/reservations/app/routers/reservations.py` (`_withhold_from_other_users`); `frontend/src/lib/deviceLabels.ts` (`reservationDeviceLabel`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`) \
  Pinned by: `services/reservations/tests/test_kept_device_names.py` (`test_the_names_are_answered_only_once_the_reservation_has_ended`, `test_another_regular_user_is_answered_no_kept_name`); `frontend/src/test/lib/deviceLabels.test.ts` (`with a kept name, %j reads %s, for either role`, `a kept name of only white space is none`); `frontend/src/test/hooks/useDeviceNames.test.tsx` (`labels a device by its kept name only where the reads have none, and never as a read name (issue #2150)`); `frontend/src/test/components/ActivitySection.test.tsx` (`names a deleted device, in both places, by the name the reservation kept, to its owner who is a %s (issue #2150)`); `frontend/src/test/components/ReservationInventoryTab.test.tsx` (`a row whose device read answers %d reads %s when the reservation kept the name vm-1 (issue #2150)`, `a kept name never names the far end of a cable that the viewer may not read (issues #2150, #2154)`); `frontend/src/test/components/ReservationRoutesTab.test.tsx` (`names a deleted device by the name the reservation kept (issue #2150)`); `tests/integration/test_dynamic_resources.py` (`test_an_ended_reservation_names_its_torn_down_instance_device`); `tests/e2e/test_deleted_device_names_playwright.py` (`test_a_deleted_devices_name_stays_on_the_dialog_the_calendar_and_the_report`)
- **RES-VIEW-11.** Every reservation answer carries `device_added_at`, the time each device
  joined the reservation, by device id: only while the reservation is `ACTIVE`, the one
  status live edit works in, and `{}` otherwise. A device removed and added again has the
  time it was added again, and a device that stays through an edit keeps its own. Live edit
  compares it with the time a fork version was saved to tell a device taken off the canvas
  from one added since (`topology.md` TOPO-UIFORK-17, issue #2320); both times are set by the
  database, one server for both services in the shipped stack. It is answered to those `device_names` is (RES-VIEW-10): the owner and admins, and
  the calendar empties it on another user's row for a non-admin. \
  Enforced in: `services/reservations/app/models/reservation.py` (`Reservation`); `services/reservations/app/schemas/reservation.py` (`ReservationResponse`); `services/reservations/app/routers/reservations.py` (`_withhold_from_other_users`) \
  Pinned by: `services/reservations/tests/test_kept_device_names.py` (`test_the_join_times_are_answered_only_while_the_reservation_is_active`, `test_another_regular_user_is_answered_no_join_time`, `test_a_device_removed_and_added_again_joined_again`); `tests/integration/test_device_set_patch_wiring.py` (`test_a_device_added_again_joined_after_the_version_that_draws_it`)
- **RES-VIEW-12.** In the detail dialog a device's name is a link to the device's page
  (`/inventory/<id>`), in the Details tab's Devices list and as an Inventory row's title,
  where the dialog's reads say that page opens for the viewer, by one rule
  (`opensDevicePage`) for every viewer, status, and kind of device (issue #2582): the tab's
  own read, which applies the visibility the page's read does, answered the device, and,
  for a dynamic instance, the reservation is `PENDING_PROVISION` or `ACTIVE`. The Details tab takes the dialog's batch
  read (RES-VIEW-5), never the listing, which can name a device minutes after it is gone;
  an Inventory row takes its device's own read, the one the page makes, and a 404 takes the
  link away also over an earlier answer. So the holder reaches the page of each instance
  their live reservation holds, which their Inventory page does not list (`inventory.md`,
  INV-VIS-4, INV-VIS-9); an instance of an ended reservation has no link for anyone, also
  for an admin while its device still waits for its deletion; a device that was not
  answered (hidden, deleted, the read still out, or failed with no earlier answer) is
  plain text. A failed refresh keeps the links of the last answer. The link's text is the
  device's label, never its id: its name, or `Unnamed device`. It is judged on the last
  reads, so a device that goes between a read and the click opens a page that says
  `Device not found`. \
  Enforced in: `frontend/src/lib/devicePage.ts` (`opensDevicePage`); `frontend/src/lib/reservationStatus.ts` (`holdsItsInstances`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`); `frontend/src/components/reservations/ReservedDeviceName.tsx` (`ReservedDeviceName`); `frontend/src/components/reservations/ReservationDevicesList.tsx` (`ReservationDevicesList`); `frontend/src/components/reservations/ReservationInventoryTab.tsx` (`DeviceRow`, `answeredNotFound`) \
  Pinned by: `frontend/src/test/components/ReservedDevicePages.test.tsx` (`links exactly the devices whose page opens, while %s`, `offers an admin no page of a destroyed instance that an older device list still names, after %s`, `opens the instance's page for its holder by %s`, `links a readable device that has no name by the words that stand for it`, `offers no page while the read is out, and the page once it answers`, `offers no page when the first read gets %s`, `keeps the page through a failed refresh, and drops it once a refresh answers without the device`, `drops the instance's page when the reservation ends with the dialog open, whatever the last device read said`, `offers the instance's page when provisioning ends with the dialog open`, `an answer that comes after another reservation was opened gives that one no page`, `a click on the name opens the page and not the ports, and a click on the rest of the row toggles them once`); `frontend/src/test/lib/devicePage.test.ts` (`while %s, an instance that was read opens: %s; a physical device that was read always does`); `services/inventory/tests/test_dynamic_visibility.py` (`test_who_may_read_the_page_of_each_device_of_a_reservation`, `test_a_destroyed_instance_has_no_page_for_anyone`); `services/reservations/tests/test_dynamic_gating.py` (`test_held_devices_lists_a_row_by_its_own_status_alone`); `tests/e2e/test_reservation_device_pages_playwright.py` (`test_the_holder_opens_their_instances_page_and_an_ended_reservation_offers_none`)
- **RES-CAL-1.** The calendar returns every user's reservations overlapping
  `[range_start, range_end)`. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`list_calendar_reservations`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_calendar_returns_cross_user_reservations`, `test_calendar_boundary_exclusion`, `test_calendar_visibility_is_the_callers_and_judged_per_row`); `services/reservations/tests/test_reservation_service_unit.py` (`test_calendar_returns_exactly_the_rows_overlapping_the_half_open_window`)
- **RES-CAL-2.** A window wider than `CALENDAR_MAX_SPAN_DAYS` (default 366) is 422; 0
  disables the cap; a negative value stops the service at startup (RES-CONFIG-1). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`list_calendar_reservations`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_calendar_span_over_max_rejected`); `services/reservations/tests/test_reservation_service_unit.py` (`test_list_calendar_span_guard_disabled_when_zero`)
- **RES-CAL-3.** For a non-admin the calendar keeps only reservations all of whose
  devices are visible to them. When the visibility lookup cannot be answered (transport
  error, non-200, or a body that is not `{"device_ids": [<str>, ...]}`) the calendar
  fails closed: 503 `Could not verify device visibility; reservations were not returned.
  Retry the request.` and no rows. Admins are unfiltered and never trigger the lookup.
  By decision (issue #1000, 2026-10-05, superseding the fail-open accepted in #131). The
  calendar page shows a could-not-load state on the refusal, not the empty-range
  message. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_calendar_reservations`, `_fetch_visible_device_ids_strict`); `frontend/src/pages/ReservationCalendarPage.tsx` (`ReservationCalendarPage`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_calendar_non_admin_visibility_filtering`, `test_calendar_non_admin_fails_closed_when_visibility_is_unanswerable`, `test_calendar_admin_is_unfiltered_and_never_asks_for_visibility`, `test_calendar_non_admin_with_a_real_answer_is_filtered`, `test_calendar_visibility_is_the_callers_and_judged_per_row`); `services/reservations/tests/test_reservation_service_unit.py` (`test_calendar_visibility_subset_and_empty_set`, `test_calendar_visibility_keeps_a_row_only_when_all_its_devices_are_visible`); `frontend/src/test/pages/ReservationCalendarPage.test.tsx` (`ReservationCalendarPage`)
- **RES-CAL-4.** `range_start` and `range_end` are each taken as the instant they name:
  a value with an offset is converted to UTC and a value without one is taken as UTC.
  The window (RES-CAL-1) and the span cap (RES-CAL-2) compare those instants, so one
  window returns the same rows in every written form, the two bounds in the same form
  or not. Unlike the list filters (RES-LIST-8), a bound with no offset is accepted. A
  bound whose instant has no UTC equivalent (an offset near year 1 or year 9999) is 422
  `<parameter> must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z
  once converted to UTC`, never a 500. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_calendar_reservations`, `_as_utc`); `services/common/herd_common/timeutil.py` (`to_utc_instant`) \
  Pinned by: `services/reservations/tests/test_reservation_create_utc.py` (`test_the_calendar_window_is_judged_by_the_instant_in_every_form`, `test_the_calendar_answers_422_for_a_bound_with_no_utc_equivalent`)
- **RES-CAL-5.** On the calendar page, blocks of one device row that would cover each
  other on screen are drawn in sub-lanes (issue #1903). A block is drawn from its start
  clamped to the window, for its clamped duration but never narrower than 0.5% of the
  row's time track; a block that the minimum width would carry past the window's end
  (one that starts less than 0.5% of the window before its end, or at or after its end)
  is moved left to end at the track's right edge, so every block whose times parse lies
  inside the track, its left at least 0% and its left plus its width at most 100%
  (issue #1919). The button carries no padding of its own (the label inside it does),
  so it is drawn exactly that wide. Two blocks intersect when those drawn extents do,
  the move to the right edge included, judged as instants rather than percents; an
  extent is half-open, so two blocks whose times only touch do not intersect, while two short blocks apart in time
  can, through the minimum width. Taken in order of start, end, and id, each block gets
  the lowest lane not held by a block it intersects, so no two blocks in one lane
  intersect, in the day, week, and month views and at any track width, and a row has
  as many lanes as the most blocks intersecting at one instant; a block whose start or
  end does not parse takes lane 0 and holds no lane. A row with one lane keeps its
  geometry: a 40 px minimum track, each block inset 4 px from its top and bottom, at
  the same left and width. Two things change in it: the button's classes (it no longer
  carries `px-1 truncate`, it carries `overflow-hidden`, and its label is an inner span
  with `block truncate px-1`), and a block whose width comes to less than 8 px, which
  the button's padding used to floor at 8 px, is now drawn at its own width (a
  minimum-width block in the week view of a 1,280 px wide window: 6.08 px, was 8 px). A
  row with N lanes has a minimum track of 40N + 4 px, its blocks 36 px tall and 4 px
  apart, and the device label cell stretches with it. Every status is laid out
  alike. A row's blocks stay in the answer's start-time order in the document, so the
  tab order follows time, not lanes; their labels, colours, titles, and click (the
  detail modal) are unchanged. The lanes are computed once per answer and window, in
  O(n log n) for a row of n blocks. \
  Enforced in: `frontend/src/lib/calendarLanes.ts` (`calendarBlockExtent`, `assignLanes`, `laneRowMinHeightPx`, `laneBlockPosition`); `frontend/src/pages/ReservationCalendarPage.tsx` (`buildRowLayouts`, `ReservationCalendarPage`) \
  Pinned by: `frontend/src/test/lib/calendarLanes.test.ts` (`draws a very short block at the minimum width, and its extent says so`, `the extent in ms is the drawn percent scaled by the range, in every view`, `two equal ranges take two lanes, the lower id on top, whatever the input order`, `two blocks with one start take two lanes, the earlier end on top, whatever the input order`, `a block whose time does not parse stays in lane 0 and holds no lane`, `a partial overlap takes two lanes, the earlier start on top`, `three blocks over one instant take three lanes`, `a chain (A meets B, B meets C, A misses C) takes two lanes, not three`, `blocks whose times only touch share a lane, in every view`, `touching blocks at arbitrary instants never cross by a rounding error`, `two short blocks that miss in time but meet at the minimum width take two lanes`, `a freed lane is reused lowest first, not the one freed first`, `a block starting in the last 0.25% of the week is drawn ending at the track's right edge`, `a block the minimum width would carry past the end is drawn ending at it, in every view`, `a short block one millisecond clear of the last floor width keeps its own start`, `every block lies inside the track and its instants are its percents, over a grid of starts and lengths in every view`, `two short blocks both in the last 0.5% are drawn at one place and take two lanes, in every view`, `a block near the end meets what it is drawn over, not what its own times cover`, `rows crowded into the last two floor widths keep the invariant as drawn, in every view`, `random rows: no two blocks in one lane intersect, lanes are lowest-free, and the count is optimal`, `a row of 3000 blocks keeps the invariant and the optimal count`, `a row grows by one 36 px block and a 4 px gap per lane`, `lanes never overlap vertically and the last ends one inset above the row's bottom`); `frontend/src/test/pages/ReservationCalendarPage.test.tsx` (`two equal ranges: two buttons at the same horizontal place in different lanes, each opening its own reservation`, `a partial overlap takes two lanes and keeps each block's own horizontal place`, `three blocks over one instant take three lanes and the row grows to hold them`, `rows with no overlap are drawn exactly as before: 40 px track, class-based position, the same left and width`, `a reservation on two devices takes a lane in each row by that row's overlaps alone`, `every status goes through the same lanes, cancelled and finished ones included`, `the blocks of a row stay in time order in the document (tab order), whatever their lanes`, `lanes are laid out once per row for an answer, not again when the page re-renders`, `a block's inset is on its label, so the button draws no wider than its width`, `a block in the last 0.25% of the week is drawn inside the track, and the lanes judge it where it is drawn (issue #1919)`); `tests/e2e/test_reservations.py` (`test_calendar_overlapping_blocks_are_each_visible_and_clickable`); `tests/e2e/test_reservation_calendar_edge_playwright.py` (`test_a_block_in_the_last_minutes_of_the_week_is_drawn_inside_its_track`)
- **RES-CAL-6.** The calendar page draws its device rows once, in their final order
  (issues #2137 and #2141). Each row is labelled through the shared name source of
  RES-VIEW-5, for every device the answer's rows hold: the device listing and one batch
  read for the ids it lacks, so a regular user's own instance devices and a granted
  device that is not a DUT are named (RES-CAL-3 kept only rows whose devices they may
  see, so the batch read names every one that still exists). The rows are sorted with
  the named rows first, by name, then the rest by their label and then by id, and the
  timeline is drawn only once the names have settled (the listing and, when it is asked,
  the batch read have each answered or failed), or `CALENDAR_NAMES_WAIT_MS` (15 seconds
  from when the calendar was asked for the window and status filter on screen) has
  passed without that; until then the page shows the same `Loading calendar...` line it
  shows while the calendar itself loads. Names are a label, never a gate: where no name
  can be had the row shows the words of RES-VIEW-5 (`Loading name` for a read still out
  past the bound, `Hidden device` or `Unknown device` once answered without it,
  `Unknown device` after a failure), in gray, with the same words as its tooltip, never
  any part of the id, so a failed or forbidden device read never hides a booking. A
  deleted device, which no read names (an admin's past rows), reads by the name its
  reservations kept (RES-VIEW-10), a name like any other in the sort, and, when they kept
  different ones, by that of the reservation created last; `Unknown device` when none was
  kept.
  The wait is held per calendar request: a new window or status filter shows the
  loading line while the calendar loads, then waits for its own rows' names, so its rows
  are drawn once too. Once a request's timeline is drawn, no refetch takes it away or
  shows the loading line again; names that answer only after the rows were drawn (late,
  on a refetch after a failure, or for a device a refetch added) name them and so
  re-sort them, the one case in which the rows move while the bookings stay the same. An
  empty range says `No reservations in this range` without waiting for the names, and a
  calendar that cannot be loaded shows its error (RES-CAL-3) without waiting either. \
  Enforced in: `frontend/src/pages/ReservationCalendarPage.tsx` (`ReservationCalendarPage`, `CALENDAR_NAMES_WAIT_MS`, `DeviceRowLabel`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`) \
  Pinned by: `frontend/src/test/pages/ReservationCalendarPage.test.tsx` (`draws nothing but the loading line until the device list answers, then the rows once, in name order`, `when the device list fails, the batch read names every row, and the rows are drawn once in name order`, `fails open: when both reads fail, the rows are drawn with words, never an id, in id order`, `draws the rows with Loading name when the names have not settled within the bound`, `never blanks a drawn timeline while either list refetches, a failed device list included`, `a device the listing does not hold is named through the batch read, and the rows wait for it`, `a %s's row for a device the batch read answered without reads %s, after the named rows`, `a deleted device's row is named, and sorted, by the name its latest booking kept (issue #2150)`, `a new window waits for its own rows' names, so its rows are drawn once too`, `an empty range says so at once: only rows wait for the names`); `tests/e2e/test_reservations.py` (`test_calendar_overlapping_blocks_are_each_visible_and_clickable`)

**Out of scope.** Utilization reports (`GET /reports/utilization` and its CSV) live in
this service but belong to `operations-and-observability.md`.

### 8.11 Purpose category and purpose classification

**What it does.** A reservation can carry a purpose category from a configured list. The
owner or an admin sets it at any time, even after the reservation ends. When a
reservation finishes, a background job asks the AI orchestrator to suggest a category;
admins review suggestions on the Purpose Review page and accept, override, or dismiss
them.

**Surfaces.** User interface `frontend/src/components/reservations/ReservationDetailModal.tsx`
(category and Classify now) and `frontend/src/pages/admin/PurposeReviewPage.tsx`; routes
`GET /purpose-categories`, `PATCH /{id}/purpose-category`, and the five `/admin/purpose`
routes in section 5; background work `purpose_classify_loop` every
`PURPOSE_CLASSIFY_INTERVAL_SECONDS`.

**Rules.**

- **RES-PURPOSE-1.** A category, at create or by PATCH, must be in `PURPOSE_CATEGORIES`;
  the list is a plain string list, so a stored value survives being removed from it.
  Any other value is 422 `Unknown purpose_category; allowed: <list>`, which names the
  allowed values and never the submitted one (OPS-VALID-7 in
  `operations-and-observability.md`; issue #1459: it read `Unknown purpose_category
  '<value>'; ...`, and a lone surrogate in the value made the 422 a 500). A value
  holding a lone surrogate is now refused before the route runs, with the shared 422,
  one `string_unicode` item at `["body"]` (OPS-VALID-6), and nothing is written. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`validate_purpose_category`); `services/common/herd_common/error_details.py` (`unknown_value_detail`) \
  Pinned by: `services/reservations/tests/test_purpose_category.py` (`test_create_reservation_with_unknown_purpose_category_is_422`, `test_patch_purpose_category_unknown_category_is_422`, `test_create_with_a_lone_surrogate_category_is_422_not_500`, `test_patch_with_a_lone_surrogate_category_is_422_and_changes_nothing`); `services/reservations/tests/test_service_wiring_as_deployed.py` (`test_the_list_a_category_must_be_in_is_the_one_the_string_gives`); `tests/integration/test_purpose_category_flow.py` (`test_purpose_category_unknown_value_rejected_through_facade`, `test_a_lone_surrogate_in_a_facade_create_is_a_422_not_a_500`)
- **RES-PURPOSE-2.** The owner or an admin may set or clear the category in any status,
  including terminal; anyone else gets 403 (not 404). The dialog's select always holds the
  stored category, so it reads as what it is while the list of categories is out, when it
  could not be read (then with the reason and Retry beside it), and after the category was
  taken out of the list; the create dialog and the review page show a list that could not
  be read the same way (issue #2399). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`set_purpose_category`); `frontend/src/lib/purposeCategories.ts` (`purposeCategoryChoices`); `frontend/src/components/reservations/PurposeCategoryRow.tsx` (`PurposeCategoryRow`); `frontend/src/hooks/usePurposeCategoryEdit.ts` (`usePurposeCategoryEdit`) \
  Pinned by: `services/reservations/tests/test_purpose_category.py` (`test_patch_purpose_category_by_admin`, `test_patch_purpose_category_allowed_on_completed_reservation`, `test_patch_purpose_category_by_third_user_is_403`, `test_patch_purpose_category_writes_only_the_named_row`, `test_patch_purpose_category_by_a_third_user_is_403_and_writes_nothing`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`, `a stored category (issue #2399)`, `say so in Accept as... when the category list %s`); `tests/e2e/test_failed_reads_playwright.py` (`test_a_classified_reservation_reads_as_classified_while_the_list_fails`)
- **RES-PURPOSE-3.** A null category clears the category, its setter, and its time
  together. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`set_purpose_category`) \
  Pinned by: `services/reservations/tests/test_purpose_category.py` (`test_patch_purpose_category_null_clears_all_three_fields`)
- **RES-PURPOSE-4.** `purpose_classify_requested_at` is stamped, once, in the same
  transaction as every terminal transition, seven today: cancel, release,
  auto-complete, provision-result failure, the dynamic timeout, the elapsed-window
  failure, and the create-path flip failure (RES-CREATE-15). Afterwards only the sweep moves
  it, forward (RES-PURPOSE-6, RES-PURPOSE-19). Only a stamped row is ever
  classified by the sweep. A unit test enumerates every terminal status
  compare-and-swap in the service and fails when one has no matching stamp. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`stamp_purpose_classify_requested`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_marker.py` (`test_cancel_reservation_stamps_marker`, `test_release_reservation_stamps_marker`, `test_expiry_autocomplete_stamps_marker`, `test_provision_result_failed_stamps_marker`, `test_timeout_backstop_failed_stamps_marker`, `test_stamp_is_idempotent_on_cancel`, `test_create_flip_failure_stamps_marker`, `test_every_terminal_status_write_stamps_the_marker`, `test_no_terminal_status_is_written_outside_the_cas_helpers`); `services/reservations/tests/test_expiration_hold_invariant.py` (`test_expired_pending_row_is_failed_not_activated`)
- **RES-PURPOSE-5.** Each sweep tick takes up to `PURPOSE_CLASSIFY_BATCH_SIZE` stamped
  rows with no suggestion and fewer than `PURPOSE_CLASSIFY_MAX_ATTEMPTS` attempts,
  oldest stamp first, each chosen when the one before it was answered. A row refused for
  its owner's daily quota takes none of those places, and the tick asks for no other row of
  that owner. A row whose category a person has set is taken like any other: the
  review list compares the category with the suggestion (RES-PURPOSE-9). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_purpose_classify_reconcile`, `_next_to_classify`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_reconcile_skips_rows_at_attempt_cap`, `test_reconcile_respects_batch_size`, `test_reconcile_oldest_requested_first`, `test_reconcile_ignores_rows_not_yet_requested`, `test_reconcile_batch_is_filled_only_by_eligible_rows`, `test_a_row_whose_category_a_person_set_is_still_classified`, `test_an_owner_over_the_quota_waits_and_nobody_waits_for_them`, `test_more_owners_over_the_quota_than_a_tick_takes_rows_stop_nobody`)
- **RES-PURPOSE-6.** These endings end the tick with no attempt counted for any row, however
  long they last: a feature-off answer (403 with the disabled marker, or
  404), a 403 without the marker, a call that ended with no answer for any cause but the
  read timeout of RES-PURPOSE-7, and a 429 or a 5xx other than 500 whose `reason`
  (AI-PURPOSE-14) is `not_configured`, `provider_unreachable`, or `provider_error`, or is
  missing or no word of the set. The calls with no answer are those that never reached
  ai-orchestrator (a refused connection, a name that does not resolve, a connect timeout, no
  pooled connection free in time, a request not sent whole in time) and those whose answer was
  lost on the way, where nothing says whether the row had a part in it: an attempt counted
  wrongly is lost for good, a tick ended wrongly costs one interval. So while an
  ai-orchestrator of before issue #2648 runs beside this service, a row whose own answer is a 502
  ends the tick that asks for it; no row loses an attempt to it. A 403 whose body does
  not parse (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit)
  carries no marker (issue #1577). A refusal of the request itself
  (`request_refused`) does not end the tick, and a tick in which the provider refused every
  request it was sent has no attempt counted either (RES-PURPOSE-19).
  Such an ending is an outage, or one row's own at every tick: a model endpoint that
  answers that row's prompt with a 5xx, a 429, or a 403, or drops the connection. Nothing in
  it says which, so no attempt is counted for it, and the row does not stay in front: unless
  the feature is off, a tick that ends before the provider answered for any row (RES-PURPOSE-19)
  gives the row it ended on the present time as its `purpose_classify_requested_at`, which puts
  it behind every waiting row. Each time its turn comes such a row ends one tick when it is asked
  first, and a few where the provider answered before it, and it is asked again without end. A row that ended a tick in which the provider had answered stays
  where it is and is asked first in the next one, so a rate limit passes no row over. Nothing
  else of the row moves, `updated_at` included. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_purpose_classify_reconcile`); `services/reservations/app/services/purpose_service.py` (`send_to_back_of_queue`, `PURPOSE_CLASSIFY_ROW_OUTCOMES`, `_STATUSES_WITH_A_REASON`, `_OUTCOME_OF_REASON`, `_refusal_reason`, `_outcome_of_refusal`, `_ask_for_suggestion`, `classify_purpose_one`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_reconcile_403_structured_marker_ends_tick_without_touching_any_row`, `test_reconcile_transient_status_ends_tick_without_bump`, `test_reconcile_403_bad_token_is_not_feature_off`, `test_reconcile_transport_error_ends_tick_without_bump`, `test_a_port_nobody_listens_on_costs_no_row_an_attempt`, `test_classify_one_maps_each_answer_to_its_outcome`, `test_reconcile_ends_or_continues_the_tick_by_answer`, `test_an_hour_of_outage_costs_no_row_an_attempt`, `test_an_outage_that_begins_after_a_refused_row_costs_only_that_row`, `test_every_word_of_the_orchestrator_has_its_row`, `test_a_row_that_ends_every_tick_by_itself_stops_nobody`, `test_rows_that_each_end_a_tick_cost_the_others_one_tick_each`, `test_a_row_that_meets_a_rate_limit_after_an_answer_keeps_its_place`); `services/reservations/tests/test_purpose_classify_sweep_live_pg.py` (`test_an_hour_without_the_orchestrator_costs_no_row_an_attempt`, `test_a_row_that_ends_every_tick_by_itself_stops_nobody`)
- **RES-PURPOSE-7.** One row never stands in the way of the rows behind it (issue #2648).
  A request that was sent whole and had no answer within `PURPOSE_CLASSIFY_TIMEOUT_SECONDS`
  (`httpx.ReadTimeout`), a 429 or a 5xx other than 500 whose `reason` (AI-PURPOSE-14) is
  `answer_unusable`, `answer_cut`, or `model_timeout`, any other non-200 (a 500 included), or
  a 200 whose body is not a usable suggestion counts one attempt on that row, stores nothing, and the tick continues to
  the next row. A refusal whose `reason` is `owner_quota` counts none: it comes before any
  model is asked, spends nothing, and ends with the day (issue #706), so the owner's rows
  wait with their attempts as they are, however long it lasts, and the tick continues with
  the rows of other owners. So the sweep asks for one row at most `PURPOSE_CLASSIFY_MAX_ATTEMPTS` times
  in which the model answered and the reply arrived here, each of at most two answered model requests (four where
  the endpoint refuses a forced tool choice, AI-PROV-21), until a backfill gives it its
  attempts back. The count is
  made in the database, so two that end at the same moment are two. A refusal is logged as
  one WARNING with its `reason`, and the action `purpose_classify_row_refused` when it
  counts, `purpose_classify_owner_waits` for the owner's quota,
  `purpose_classify_request_refused` for a refused request (RES-PURPOSE-19), and
  `purpose_classify_transient` when it ends the tick. Nothing is stored that the store, Postgres's `json` operators, or the
  response models refuse later: a 200 is a usable suggestion only when its body parses
  to a JSON object whose `top_category` is a string (issue #1543), nested no deeper than
  32 levels (the response models refuse nesting past about 255 levels, and the JSON encoder that stores the column refuses it past its recursion limit), holding no number that is not finite
  (`NaN`, `Infinity`, or a literal such as `1e400` that overflows a float; Postgres
  refuses the stored text), and holding no string, dict keys included, with a NUL or an
  unpaired surrogate (Postgres's `->` and `->>` refuse both, and the response models
  refuse the surrogate; a surrogate pair, a noncharacter, and any other control
  character are stored). Every other 200 is the same failure: a body that does not
  parse (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit,
  issue #1577), a list, a string, a number, a boolean, a JSON `null`, or an object that
  breaks any part of the rule above. It is logged as one WARNING with the fixed action
  `purpose_classify_bad_body`, a fixed `reason` (`not_json`, `too_deep`, `wrong_shape`,
  or `bad_text`), and the parsed top-level type's name as `body_type`, never body or
  exception text. The shared read of issue #1577 refuses a number that is not finite
  and an unpaired surrogate before the shape check, so those two are logged `not_json`
  with `body_type` null, however deep the body; `bad_text` is a NUL. An object with a
  string `top_category` is judged for depth first, with the one depth walk
  (`nested_deeper_than`, issue #1906), so one nested past 32 levels that also holds a
  NUL is logged `too_deep`, never `bad_text`. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`classify_purpose_one`, `_read_classify_body`, `_suggestion_refusal`, `_unstorable_text`, `PURPOSE_CLASSIFY_ROW_OUTCOMES`, `OWNER_QUOTA_SPENT`, `_OUTCOME_OF_REASON`, `_WHAT_FOLLOWS`, `_outcome_of_refusal`, `_bump_purpose_classify_attempts`); `services/reservations/app/tasks/expiration.py` (`_run_purpose_classify_reconcile`, `_next_to_classify`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_reconcile_timeout_bumps_attempts_and_does_not_end_tick`, `test_reconcile_500_increments_attempts`, `test_classify_one_maps_each_answer_to_its_outcome`, `test_reconcile_ends_or_continues_the_tick_by_answer`, `test_reconcile_unusable_200_reaches_the_attempt_cap_without_stalling`, `test_classify_one_logs_an_unusable_200_with_fixed_fields_only`, `test_the_unusable_200_table_covers_every_json_type_and_reason`, `test_a_body_too_deep_with_another_problem_is_refused_too_deep`, `test_a_row_refused_for_its_own_reason_lets_the_others_through`, `test_a_batch_of_refused_rows_gives_way_once_their_attempts_are_used`, `test_an_owner_over_the_quota_waits_and_nobody_waits_for_them`, `test_more_owners_over_the_quota_than_a_tick_takes_rows_stop_nobody`, `test_a_refusal_is_logged_once_with_its_word_and_nothing_of_the_body`); `services/reservations/tests/test_purpose_classify_sweep_live_pg.py` (`test_every_owners_row_is_reached_past_every_refused_one`, `test_two_refusals_at_the_same_moment_are_two_attempts`, `test_another_writer_between_the_question_and_the_count_loses_nothing`); `tests/integration/test_purpose_review_flow.py` (`test_a_refused_reservation_does_not_stop_the_one_behind_it`)
- **RES-PURPOSE-8.** A 200 whose body is a usable suggestion (RES-PURPOSE-7) stores it
  verbatim as the suggestion; it never writes `purpose_category`. Migration 0019 resets
  every stored suggestion that RES-PURPOSE-7's rule would refuse today, as a copy of
  that rule frozen in the migration: stored text Python cannot parse (an integer over
  4,300 digits, or nesting past the decoder's recursion limit), anything but a JSON
  object with a string `top_category`, nesting deeper than 32 levels, a number that is
  not finite, or a NUL or an unpaired surrogate in any string or key. It also resets a
  suggestion time or dismissal left with no suggestion. A reset makes the suggestion,
  its time, and its dismissal SQL NULL and keeps the stamp and the attempt count, so the
  sweep classifies the row again (issue #1543); every other row is left as it was.
  Until `make migrate` runs it, such a row still answers 500 on the routes that read
  it. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`classify_purpose_one`, `_store_suggestion`); `services/reservations/migrations/versions/0019_purpose_suggestion_unusable_reset.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_reconcile_stores_suggestion_on_200`, `test_classify_one_maps_each_answer_to_its_outcome`); `services/reservations/tests/test_purpose_suggestion_unusable_reset_migration.py` (`test_upgrade_resets_exactly_the_unusable_rows_and_runs_twice`, `test_upgrade_resets_every_unusable_row_across_batches`, `test_upgrade_honours_db_schema`); `services/reservations/tests/test_purpose_classify_trigger.py` (`test_a_row_stored_before_the_fix_answers_after_migration_0019`); `services/reservations/tests/test_purpose_suggestion_reset_live_pg.py` (`test_migration_0019_resets_exactly_the_unusable_suggestions_on_postgres`)
- **RES-PURPOSE-9.** The review list holds rows with an undismissed suggestion whose
  category is unset or differs from the suggestion's `top_category`. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`list_purpose_review_items`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_review_list_excludes_confirmed_agreeing_row`, `test_review_list_includes_confirmed_disagreeing_row`, `test_review_list_excludes_dismissed_row`)
- **RES-PURPOSE-10.** Accept with a null body takes the suggestion's `top_category`;
  with a value, that value (validated as RES-PURPOSE-1); the accepting admin becomes the
  setter. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`accept_purpose_suggestion`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_accept_with_null_uses_top_category`, `test_accept_with_chosen_value_overrides_top_category`, `test_accept_unknown_category_value_is_422`, `test_accept_with_a_lone_surrogate_category_is_422_and_changes_nothing`, `test_accept_changes_only_the_named_row`, `test_accept_and_dismiss_read_the_named_rows_suggestion`)
- **RES-PURPOSE-11.** Dismiss sets only `purpose_suggestion_dismissed_at` and keeps the
  suggestion. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`dismiss_purpose_suggestion`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_dismiss_sets_dismissed_at_and_keeps_suggestion`, `test_dismiss_changes_only_the_named_row`, `test_accept_and_dismiss_read_the_named_rows_suggestion`)
- **RES-PURPOSE-12.** Backfill stamps every terminal row with no stamp and no
  suggestion, and resets the attempt count of every capped row with no suggestion; it
  returns the sum. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`backfill_purpose_classification`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_backfill_marks_terminal_rows_without_suggestion`, `test_backfill_resets_capped_rows_without_suggestion`, `test_backfill_counts_newly_marked_and_reset_rows_together`)
- **RES-PURPOSE-13.** Classify now runs the same single-row classifier immediately,
  ignores the attempt cap, and answers 200 with the outcome word for every outcome except
  feature-off. An answer of the model that cannot be used (`answer_unusable`, `answer_cut`)
  is `unusable`, for which the user interface says that the AI's answer could not be used and
  that it may be cut off at `AI_MAX_TOKENS`; `model_timeout` and `owner_quota` are answered
  `transient`, and `request_refused` is answered `failed`. A 200 whose body is not a usable suggestion (RES-PURPOSE-7) is `failed`
  and stores nothing, so afterwards the review list (filtered or not), accept, dismiss,
  and the owner's `GET /{id}` and `GET /` answer as for a row with no suggestion, and
  Classify now can be run on it again (issues #1543 and #1577). \
  Enforced in: `services/reservations/app/routers/purpose_review.py` (`trigger_purpose_classify`); `services/reservations/app/services/purpose_service.py` (`outcome_for_classify_now`); `frontend/src/lib/purposeClassify.ts` (`PURPOSE_CLASSIFY_OUTCOME_MESSAGES`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_trigger.py` (`test_trigger_ignores_the_attempt_cap`, `test_trigger_200_timeout_bumps_attempts`, `test_trigger_503_feature_off`, `test_trigger_answers_the_outcome_word_for_every_answer`, `test_every_reader_answers_after_classify_now_gets_an_unusable_200`); `frontend/src/test/lib/purposeClassify.test.ts` (`the sentence of an answer that could not be used (RES-PURPOSE-13)`)
- **RES-PURPOSE-14.** Every purpose review route is admin-only. \
  Enforced in: `services/reservations/app/routers/purpose_review.py` (`require_admin`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_review_list_is_admin_only`, `test_accept_is_admin_only`, `test_backfill_is_admin_only`, `test_every_purpose_review_route_refuses_a_non_admin`); `services/reservations/tests/test_purpose_classify_trigger.py` (`test_trigger_is_admin_only`)
- **RES-PURPOSE-15.** The review list is ordered by `purpose_suggested_at`, newest first,
  then by reservation id. The id is unique, so the order is total, and paging through a
  queue that does not change in between neither repeats nor skips a row. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`list_purpose_review_items`) \
  Pinned by: `services/reservations/tests/test_purpose_review.py` (`test_review_list_is_newest_suggestion_first_then_by_id`)
- **RES-PURPOSE-16.** The user interface shows one of the seven shipped categories by
  its fixed label (`QA and regression`) and any other category by its words, each
  underscore-separated word capitalized (`lab_upgrade` reads `Lab Upgrade`), whatever
  the category is named: a configured category named like a member every JavaScript
  object inherits (`toString`, `constructor`, `__proto__`) reads as its words too
  (`ToString`) in the category tag, the Classify now toast, and the Reporting page's
  purpose bars, confirmed and `(suggested)`, never as built-in text (issue #1772). \
  Enforced in: `frontend/src/lib/purposeCategories.ts` (`purposeCategoryLabel`, `humanizePurposeCategory`); `frontend/src/lib/ownValue.ts` (`ownValue`); `frontend/src/lib/purposeClassify.ts` (`purposeClassifySuccessMessage`) \
  Pinned by: `frontend/src/test/lib/ownValue.test.tsx` (`purposeCategoryLabel and PurposeCategoryTag with a category named like an inherited member`, `ownValue`); `frontend/src/test/components/inheritedMemberFallbacks.test.tsx` (`lookup tables give their fallback for a key named like an inherited member`); `frontend/src/test/pages/ReportingPagePurpose.test.tsx` (`ReportingPage Purpose section, categories named like inherited members`)

- **RES-PURPOSE-17.** A reservation whose stored `purpose_suggestion` is nested deeper
  than 63 levels (`JSON_OBJECT_MAX_DEPTH`, the suggestion itself being level 1) is
  answered by inventory's INV-DEV-19 rule, through the same helper
  (`answer_stored_object`): the suggestion without the top-level keys whose values make
  it too deep, every other key as stored and in the stored order, and
  `purpose_suggestion_withheld` true; every other reservation answers it false. Every
  route that answers a reservation reads it so: the review list, accept, dismiss, the
  detail, both lists, the calendar, the category PATCH, a create, a PATCH, and a
  release. Each answer of such a reservation logs one WARNING, `Reservation <id> has a
  stored purpose_suggestion nested deeper than 63 levels; answered without the keys
  that nest past it`, with `action` `purpose_suggestion_withheld` and `reservation_id`,
  naming no key and no content. The review list's `total` and paging, and every other
  reservation in a list, are unaffected, and a read never changes the row. No route
  stores such a suggestion (RES-PURPOSE-7 bounds it at 32 levels, below this read
  bound, so a suggestion stored today is always answered whole) and migration 0019
  reset every deeper one (RES-PURPOSE-8): only a row written outside both, by an
  instance older than issue #1543 running beside a migrated one or by hand, can be
  one, and past 255 levels every answer of it was a 500, the review list's for its
  whole page (issue #1904). No route writes a suggestion from a request: accept with a
  null body takes the stored `top_category` (RES-PURPOSE-10), never the answered copy,
  so one nested past the bound, which the answer leaves out, is refused with the 422
  of RES-PURPOSE-1 and nothing is written; dismiss sets only its time and Classify now
  answers 409 `already_suggested`. The review page marks such a row `Values withheld`
  with the marker of INV-DEV-20 and disables its Accept when the answer holds no string
  `top_category` (Accept as and Dismiss stay), saying why in the row as the text `The
  suggested category is not shown`, which the button names as its description; it
  groups a row with no string `top_category` under `Suggestion not shown` when the
  flag is true and under `No suggestion` otherwise, each apart from any category's
  group. The reservation detail marks it the same way and shows the top category only
  when the answer holds a string one, and a share only beside a shown top category:
  the probability of the distribution entry that names it, never the first entry's,
  and none when no entry does. A flag that is false or missing shows no marker. No browser end-to-end test covers this: no route stores
  such a suggestion, so no test can seed one through the stack. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`answer_stored_suggestion`, `PurposeReviewItem`, `ReservationResponse`); `services/common/herd_common/json_depth.py` (`answer_stored_object`, `answerable_object`); `services/reservations/app/services/purpose_service.py` (`accept_purpose_suggestion`); `frontend/src/pages/admin/PurposeReviewPage.tsx` (`PurposeReviewRow`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/lib/purposeClassify.ts` (`suggestionDistribution`, `suggestionTopCategory`, `suggestionTopShare`) \
  Pinned by: `services/reservations/tests/test_purpose_suggestion_depth.py` (`test_the_review_list_answers_a_suggestion_stored_past_the_bound_beside_a_shallow_one`, `test_every_reservation_answer_reads_a_suggestion_stored_past_the_bound_withheld`, `test_a_suggestion_stored_at_the_bound_is_answered_whole_with_no_warning`, `test_a_reservation_with_no_suggestion_answers_the_flag_false`, `test_a_suggestion_with_two_keys_past_the_bound_is_answered_with_one_warning`, `test_an_answer_validated_once_more_keeps_the_flag_and_logs_nothing`, `test_accept_null_on_a_withheld_suggestion_takes_the_stored_top_category`, `test_accept_null_refuses_a_top_category_left_out_of_the_answer_and_writes_nothing`, `test_classify_now_on_a_withheld_suggestion_is_409_and_writes_nothing`); `services/reservations/tests/test_purpose_suggestion_reset_live_pg.py` (`test_a_suggestion_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one`); `frontend/src/test/pages/PurposeReviewPage.test.tsx` (`an item answered with purpose_suggestion_withheld (RES-PURPOSE-17, #1904)`); `frontend/src/test/components/ReservationDetailModalPurposeCategory.test.tsx` (`marks a suggestion answered with keys withheld, showing only what the answer holds (RES-PURPOSE-17)`, `says the category is not shown when the withheld answer has none`, `shows no marker when the flag is false or missing`, `shows the top category's own share when the first entry is another category`, `shows no share when the top category is withheld but the distribution is kept`, `shows no share when the top category is absent from the distribution`, `says the category is not shown when the answer's top category is not a string`); `frontend/src/test/lib/purposeClassify.test.ts` (`suggestionTopCategory`, `suggestionDistribution`, `suggestionTopShare`)
- **RES-PURPOSE-18.** The review page names each reservation's owner by username, from the
  list of every account; `Loading name` while that list is out and `Unknown user` when it
  failed or does not hold the account, never any part of the id, which is the words'
  tooltip (issue #2152). \
  Enforced in: `frontend/src/pages/admin/PurposeReviewPage.tsx` (`PurposeReviewPage`); `frontend/src/lib/nameLabels.ts` (`userLabel`); `frontend/src/components/ui/NameOrWords.tsx` (`NameOrWords`) \
  Pinned by: `frontend/src/test/pages/adminPagesNameThings.test.tsx` (`shows words %s, the id only in their tooltip`, `shows the name the list holds`); `frontend/src/test/lib/nameLabels.test.ts` (`names it, and says words for each state without a name`)
- **RES-PURPOSE-19.** A refusal whose `reason` is `request_refused` (the provider's 400, 413,
  or 422, AI-PURPOSE-14) is the row's own or everybody's, and nothing in it says which: a
  prompt longer than the context window is the row's, a parameter or a model name that the
  endpoint refuses with a 400, or an account it does not serve, is every row's. The tick goes
  on, and what the provider did with the other rows of the tick decides when it ends. Where it
  answered for another row, usably or not, each refused row has one attempt counted. So an
  endpoint that begins to refuse everything in the middle of a tick costs the rows after that
  moment one attempt, and the ticks after it cost none. Where it
  answered for none, no attempt is counted, however long that lasts; and when the tick had no
  place left, the refused rows get the present time as their `purpose_classify_requested_at`,
  which puts them behind every waiting row, so that as many of them as a tick takes never
  stop the others; nothing else of them moves, `updated_at` included. A refused request spends no tokens. Classify now answers it `failed` and
  counts no attempt. Each refusal is logged as one WARNING with the action
  `purpose_classify_request_refused`, and a tick that counts or moves rows as one more,
  `purpose_classify_requests_settled`, with their ids and `counted`. \
  Enforced in: `services/reservations/app/services/purpose_service.py` (`settle_refused_requests`, `send_to_back_of_queue`, `REQUEST_REFUSED`, `PROVIDER_ANSWERED_OUTCOMES`, `outcome_for_classify_now`); `services/reservations/app/tasks/expiration.py` (`_run_purpose_classify_reconcile`) \
  Pinned by: `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_a_refused_request_is_the_rows_own_when_the_provider_answered_another`, `test_an_answer_that_is_not_the_providers_says_nothing_of_a_refused_request`, `test_a_provider_that_refuses_every_request_costs_no_row_an_attempt`, `test_more_refused_requests_than_a_tick_takes_stop_nobody`, `test_a_refused_request_is_settled_when_an_outage_ends_the_tick`); `services/reservations/tests/test_purpose_classify_trigger.py` (`test_trigger_answers_the_outcome_word_for_every_answer`)

**Out of scope.** The classifier, its prompt, and its feature gate are
ai-orchestrator's (`ai-features.md`, [AI_PURPOSE_CLASSIFICATION.md](../AI_PURPOSE_CLASSIFICATION.md)).
Reporting by category is `operations-and-observability.md`.

### 8.12 The reservation's side of the topology fork

**What it does.** When a reservation goes live, HERD gives it a private, editable copy of
its topology. The API and the user interface let the owner or an admin read and edit it
through the reservation (issue #2164). When cabling refuses to
make the copy, the reservation says why and its owner is notified, and notified again
once the copy is made after all. When the reservation
ends, the copy is frozen as the as-built record.

**Surfaces.** User interface `frontend/src/components/reservations/ReservationDetailModal.tsx`
(Edit topology, View as-built) and the live-edit mode of
`frontend/src/pages/TopologyEditorPage.tsx`; the seven `/{id}/fork` and `/{id}/wiring`
routes in section 5, which forward to cabling or execution with the internal token;
events `herd.reservations.wiring_changed`, `herd.reservations.wiring_refused`, and
`herd.reservations.wiring_unblocked`; the
fork reconcile and pending-prune reconcile on the expiration loop.

**Rules.**

- **RES-FORK-1.** On every transition into `ACTIVE`, a reservation with a parent topology, or
  one whose dynamic requests made instances, asks cabling to create its fork with its own
  device set as `member_device_ids`, three attempts. The fork draws the instances
  (RES-FORK-29). A reservation with neither gets no fork until first read. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_make_fork_of_started_booking`, `_create_reservation_fork_best_effort`, `_create_reservation_fork`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_fork_posts_to_cabling`, `test_no_fork_is_created_at_activation_with_no_topology_and_no_instance`); `services/reservations/tests/test_expiration.py` (`test_activation_threads_booking_user_into_fork`); `services/reservations/tests/test_fork_instances.py` (`test_whichever_step_makes_the_fork_names_every_instance_once`, `test_a_reservation_with_no_dynamic_request_is_asked_about_as_ever`, `test_one_instance_that_fails_fails_the_reservation_and_nothing_is_drawn`, `test_a_callback_after_the_end_makes_no_fork`, `test_a_booking_that_starts_with_neither_makes_no_fork`)
- **RES-FORK-2.** A cabling 409 or 422 on fork create is not retried within that call, a
  refused device set number aside (RES-FORK-28).
  It is logged `reservation_fork_membership_refused` with cabling's status code, the
  fixed `reason` of RES-FORK-21, and, for the membership shape, the named device ids
  that are UUID strings (never cabling's detail): at WARNING when the stored refusal
  changed (the first refusal, or a different one) or could not be written, at INFO when
  cabling repeated what is stored or the row is no longer `ACTIVE`. The reservation stays
  `ACTIVE`, unwired, and the refusal is stored on it (RES-FORK-21). A port claim
  (`port_claimed`: a 409 whose detail is an object with a non-empty `conflicts` list of
  well-formed entries) is not final: the sweep's missing-fork backstop (RES-FORK-14)
  asks cabling again at the reservation's turn in its rotation while the reservation is
  `ACTIVE`, never spending its give-up counter, and a create that then succeeds stages
  the initial wiring (RES-FORK-3). Every other 409 or 422 is final: remembered in process memory so the
  sweep stops retrying it until the process restarts. While the stored refusal is a port
  claim, neither an earlier final refusal nor failed calls stop the sweep asking; such a
  row whose create fails (not a refusal) is logged at ERROR at each of its turns. A 409
  or 422 whose body cannot be
  read (it does not parse, or is not an object) is final the same way, with an empty
  detail and the reason `other` (issue #1577). A reservation that ends between the
  sweep's select and its create can still get a fork, ACTIVE in cabling, since the end's
  own archive call may run before the fork exists: the next tick's archive step
  (RES-FORK-12) archives it before that tick's backstop runs, so a port it held is free
  for that tick's retries, and execution does not act on the initial wiring event staged
  for it, since the reservation is no longer `ACTIVE` (`provisioning-and-wiring.md`
  WIRE-GATE-2). A 2xx whose body cannot be read (it does not parse, or is
  not an object with an integer `version_number`) is not retried, stages nothing, and
  counts as a failed create, logged at WARNING with `action`
  `reservation_fork_create_answer_unusable` and the fixed `reason` only; the sweep's
  wiring heal (RES-FORK-13) stages the fork once the active-fork listing reports it. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`ForkMembershipRefused`, `_fork_create_refused`, `_fork_membership_refused`, `_create_reservation_fork`, `_create_reservation_fork_best_effort`, `_log_fork_create_refused`); `services/reservations/app/tasks/expiration.py` (`_backstop_missing_forks`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_fork_best_effort_membership_refused_is_not_retried`, `test_fork_best_effort_port_claim_409_is_not_retried_and_left_for_the_sweep`); `services/reservations/tests/test_fork_backstop_giveup.py` (`test_membership_refused_reservation_is_never_retried`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_a_fork_refusal_whose_body_it_cannot_use_is_still_final`, `test_a_fork_create_answer_it_cannot_use_is_a_logged_failure`); `services/reservations/tests/test_wiring_refusal.py` (`test_activation_records_each_reason_on_its_row_alone`, `test_every_other_refusal_or_malformed_answer_is_other_and_final`, `test_an_identical_refusal_writes_nothing_and_logs_at_info`, `test_a_changed_refusal_is_written_and_warned_again`, `test_a_refusal_never_logs_or_stores_cablings_text`, `test_the_sweep_asks_again_every_tick_for_a_port_claim_and_wires_once_freed`, `test_a_final_refusal_is_asked_once_and_not_again`, `test_a_final_refusal_that_became_a_port_claim_is_asked_again`, `test_failed_calls_never_stop_the_retry_of_a_port_claim`, `test_the_second_of_two_bookings_on_one_port_is_wired_after_the_first_ends`, `test_a_fork_made_for_a_booking_that_ended_meanwhile_is_archived_on_the_next_tick`)
- **RES-FORK-3.** After a successful fork create, a delta-less `reservation.wiring_changed`
  for the returned version is staged with the ledger advance, unless the ledger already
  holds that version or a later one. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_create_reservation_fork_best_effort`, `stage_wiring_changed`) \
  Pinned by: `services/reservations/tests/test_wiring_changed_staging.py` (`test_activation_stages_initial_wiring_heal_after_fork_create`, `test_activation_staging_is_ledger_guarded`, `test_activation_stages_nothing_when_fork_create_fails`)
- **RES-FORK-4.** Every fork and wiring route is owner-or-admin; any other caller gets
  404 and no upstream call is made. An admin's or superadmin's `PUT /{id}/fork/canvas`
  (the editor's autosave of the draft) on another user's reservation is judged by
  RES-PATCH-7's rule before cabling is called (issue #2164): each device the canvas names
  (a node's `data.device.id` that parses as a UUID) that is not already on the
  reservation is judged for the OWNER. An owner who is an active admin or superadmin is
  not judged; for any other owner a device outside their visibility is 403 `The
  reservation's owner does not have access to one or more of the devices being added`,
  and a role or visibility read that cannot be answered is RES-PATCH-7's 503; either way
  cabling is not called and nothing is stored. The owner's own draft, an admin's or
  superadmin's draft of their own reservation, and a draft naming only devices already on
  the reservation read neither the owner's role nor their visibility. The editor's palette
  marks in advance the devices this check would refuse, from the judge's own answer
  (RES-PATCH-16, TOPO-UI-3, TOPO-UIFORK-11). Save and restore
  are not judged: a save is refused by cabling for a device not on the reservation
  (RES-FORK-7's `member_device_ids`), and a restore takes no canvas from the caller: it
  brings back one of the fork's own stored versions. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_load_owned_or_admin`, `update_reservation_fork_canvas`, `_owner_visible_device_ids_reader`); `services/reservations/app/services/reservation_service.py` (`judge_fork_canvas_devices_for_owner`, `fork_canvas_device_ids`, `_judge_added_devices_for_owner`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_get_fork_other_user_404_and_no_cabling_call`, `test_get_fork_admin_allowed_for_other_owner`, `test_lazy_create_posts_the_reservations_own_parent_topology_and_rereads`, `test_put_canvas_other_user_404_and_no_cabling_call`, `test_put_canvas_admin_allowed_for_other_owner`, `test_save_other_user_404_and_no_cabling_call`, `test_save_admin_allowed_for_other_owner_and_stamps_the_admin`); `services/reservations/tests/test_fork_version_endpoints.py` (`test_restore_other_user_404_and_no_cabling_call`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_a_caller_who_is_neither_owner_nor_admin_gets_404_and_no_upstream_call`, `test_the_owner_or_any_admin_reaches_the_upstream_for_the_reservation_named`); `services/reservations/tests/test_admin_fork_canvas_owner_rule.py` (`test_canvas_device_ids_reads_each_device_nodes_id_in_order_with_duplicates`, `test_canvas_device_ids_names_no_device_for_a_malformed_canvas_or_node`, `test_an_admins_draft_naming_a_device_the_owner_cannot_see_is_403_and_stores_nothing`, `test_an_admins_draft_naming_only_devices_the_owner_can_see_is_stored`, `test_an_admin_owners_draft_is_stored_whatever_its_devices_without_a_visibility_read`, `test_an_unreadable_owner_role_refuses_the_draft_with_503`, `test_an_unreadable_owner_visibility_refuses_the_draft_with_503`, `test_an_admins_draft_naming_only_devices_on_the_reservation_reads_nothing`, `test_the_owners_own_draft_reads_nothing_whatever_its_devices`); `tests/integration/test_admin_edits_any_reservation.py` (`test_an_admins_fork_draft_is_judged_for_the_owner`)
- **RES-FORK-5.** Reading the fork works in any status; on a cabling 404 an `ACTIVE`
  reservation lazily creates the fork (also with no parent topology) and re-reads, while
  any other status answers 404 `Fork not found`. A failed or refused lazy create,
  including a cabling 409, answers 503. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_fork`); `services/reservations/app/services/reservation_service.py` (`_lazy_create_reservation_fork`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_get_fork_lazy_creates_on_active_miss`, `test_get_fork_lazy_creates_with_no_parent_topology`, `test_get_fork_ended_reservation_no_fork_404_and_no_lazy_create`, `test_lazy_create_posts_the_reservations_own_parent_topology_and_rereads`, `test_a_refused_or_failed_lazy_create_answers_503_with_cablings_status`, `test_a_lazy_create_that_cannot_reach_cabling_answers_503`, `test_a_fork_miss_outside_active_is_404_fork_not_found_with_no_create`)
- **RES-FORK-6.** Canvas PUT, save, and restore require `ACTIVE`; otherwise 409 and no
  upstream call. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`FORK_EDIT_REQUIRES_ACTIVE`, `FORK_SAVE_REQUIRES_ACTIVE`, `FORK_RESTORE_REQUIRES_ACTIVE`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_put_canvas_non_active_409_pinned_wording`, `test_save_non_active_409_pinned_wording`); `services/reservations/tests/test_fork_version_endpoints.py` (`test_restore_409_body_is_structured_error_shape`)
- **RES-FORK-7.** Save stamps `created_by` with the caller and `member_device_ids` with
  the reservation's devices (not from the client), read as the save is sent (RES-FORK-28). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_forward_fork_save`, `ForkSaveBody`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_save_active_forwards_and_stamps_created_by`)
- **RES-FORK-8.** After cabling accepts a save, `reservation.wiring_changed` with
  cabling's `released` and `built` arrays is staged with the ledger advance in one
  commit; a staging failure is logged and the save still answers 200 (the sweep heals
  it). A refused save stages nothing. A 2xx save answer that parses but is not an
  object with an integer `version_number` and `released` and `built` each absent, null,
  or a list of objects is relayed unchanged and stages nothing, logged at WARNING with
  `action` `wiring_changed_stage_failed` and no body text; one that does not parse is
  RES-FORK-10's 503 (issue #1577). After the staging, whether it committed or not, a
  save whose answer passed that shape check is recorded as activity in a transaction of
  its own (RES-ACTIVITY-10); an answer that failed it records nothing. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`save_reservation_fork`, `_usable_save_answer`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_save_stage_wiring_changed_failure_still_returns_200`); `services/reservations/tests/test_wiring_changed_staging.py` (`test_save_handler_relays_body_and_stages_event`, `test_save_handler_archived_409_stages_nothing`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_a_save_answer_of_the_wrong_shape_relays_and_stages_nothing`, `test_a_save_answer_of_the_declared_shape_stages_its_version`, `test_an_upstream_2xx_of_another_json_type_relays_unchanged`)
- **RES-FORK-9.** Restore forwards to cabling and stages no event. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`restore_reservation_fork_version`) \
  Pinned by: `services/reservations/tests/test_fork_version_endpoints.py` (`test_restore_does_not_stage_wiring_changed`)
- **RES-FORK-10.** A cabling 4xx is relayed with its status and unwrapped detail (but for
  the one RES-FORK-26 answers as a 503); a 5xx
  becomes 503 carrying cabling's JSON detail when there is one, else `Cabling service is
  unavailable`; a transport failure is 503. An error body that does not parse (not JSON,
  not UTF-8, nested deeper than the decoder's recursion limit, or holding `NaN`,
  `Infinity`, or a string or key with a lone surrogate, which no response can render
  again), or that nests deeper than `JSON_OBJECT_MAX_DEPTH` (63) levels, itself being
  level 1, has no JSON detail: a 4xx keeps its status and answers `Cabling request
  failed`, never the body's text, and a 5xx is `Cabling service is unavailable`. A 2xx
  whose body does not parse in the same sense, or nests deeper than
  `FORK_ANSWER_MAX_DEPTH` (65) levels, is 503 `Cabling
  service is unavailable`, except on save, where cabling most likely committed: 503
  `Cabling answered the save, but its answer could not be read; reload the fork to see
  whether the save was applied`, and the sweep's wiring heal (RES-FORK-13) stages the
  version. The depth is bounded because a relayed 2xx has no response model, so
  FastAPI's encoder walks it in Python frames, and a value the decoder still reads can
  be too deep for it (a 500 before issue #2033). The bound of a 2xx is 65, not the shared 63:
  a fork and a version answer hold the canvas one level down, and cabling accepts and
  answers a canvas of 64 levels (TOPO-SHAPE-2). Any other JSON value of a 2xx is
  relayed unchanged, and a 204 or an empty 2xx relays as null (issue #1577). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_relay_cabling_fork_response`, `_relay_success_body`, `_cabling_detail`, `FORK_ANSWER_MAX_DEPTH`, `FORK_SAVE_ANSWER_UNREADABLE`, `CABLING_REQUEST_FAILED`); `services/common/herd_common/upstream_body.py` (`read_relayed_body`) \
  Pinned by: `services/reservations/tests/test_fork_endpoints.py` (`test_save_port_conflict_409_structured_passthrough`, `test_get_fork_cabling_5xx_with_structured_json_relays_detail`, `test_get_fork_cabling_5xx_with_non_json_body_keeps_generic_message`, `test_get_fork_cabling_unreachable_maps_to_503`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_an_upstream_4xx_is_relayed_with_its_status_and_unwrapped_detail`, `test_an_upstream_5xx_is_503`, `test_a_cabling_5xx_without_a_json_body_is_503_cabling_service_is_unavailable`, `test_an_upstream_transport_error_is_503_failed_to_contact`, `test_an_upstream_2xx_that_does_not_parse_is_503_with_fixed_wording`, `test_an_upstream_2xx_of_another_json_type_relays_unchanged`, `test_an_upstream_204_or_empty_2xx_relays_as_null`, `test_a_deep_cabling_error_body_is_relayed_like_any_body_that_does_not_parse`, `test_an_upstream_4xx_that_is_not_json_answers_fixed_wording`, `test_an_upstream_2xx_at_its_depth_bound_is_relayed_unchanged`, `test_an_upstream_2xx_past_its_depth_bound_is_503_with_fixed_wording`, `test_an_error_detail_is_relayed_at_the_bound_and_fixed_wording_past_it`); `services/common/tests/test_upstream_body.py` (`test_a_relayed_body_is_returned_at_its_bound_and_too_deep_one_level_past`); `tests/unit/test_fork_relay_depth.py` (`test_the_fork_relay_bound_is_the_canvas_bound_plus_its_envelope`)
- **RES-FORK-11.** Every transition into `COMPLETED`, `CANCELLED`, or `FAILED` except
  the create-path flip failure and the elapsed-window failure asks cabling to archive the
  fork, three attempts, after the commit; failure is logged and never undoes the
  transition. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_archive_reservation_fork_best_effort`) \
  Pinned by: `services/reservations/tests/test_fork_archive_reconcile.py` (`test_release_reservation_archives_fork`, `test_expiry_autocomplete_archives_fork`, `test_archive_best_effort_swallows_and_retries`)
- **RES-FORK-12.** Each tick archives any fork cabling reports `ACTIVE` whose reservation
  is terminal; a fork for a reservation this service does not know is skipped and warned
  about once per process. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_fork_archive_reconcile`) \
  Pinned by: `services/reservations/tests/test_fork_archive_reconcile.py` (`test_reconcile_archives_terminal_skips_active_and_unknown`, `test_unknown_reservation_warns_once_per_process_across_ticks`)
- **RES-FORK-13.** Each tick stages a delta-less `reservation.wiring_changed` for every
  `ACTIVE` reservation whose latest fork version in cabling is greater than its ledger
  (missing ledger counts as 0). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_heal_wiring_staging`) \
  Pinned by: `services/reservations/tests/test_wiring_changed_staging.py` (`test_heal_stages_when_cabling_exceeds_missing_ledger`, `test_no_heal_when_in_sync`, `test_terminal_reservation_is_not_healed`)
- **RES-FORK-14.** Each tick asks cabling to create the fork for `ACTIVE` reservations
  with a topology or with dynamic requests that cabling has no fork for, giving up on a reservation after 5 of
  its creates failed until the process restarts. A refusal (RES-FORK-2) is not a failed
  create: a port claim is asked again at its next turn, and a final refusal is not asked
  again. A tick asks at most 5 reservations (`_FORK_BACKSTOP_BATCH`), each with one try
  and no backoff, cancelled after 10 seconds (`_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS`;
  a cancelled try is a failed create). The reservations still due are taken never asked
  first, then least recently asked, then by id, and each one asked is stamped with the
  tick, so while the same K rows stay due each is asked at least once every
  ceil(K / 5) ticks, and a reservation cabling keeps refusing or failing holds one place per round, never the
  batch. So the backstop's cabling waits in one tick are at most
  `_FORK_BACKSTOP_BATCH` x `_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS` = 5 x 10 = 50
  seconds, however many reservations wait and however cabling fails, plus its database
  writes. The rotation, like the give-up counter, lives in process memory. The backstop
  reads a stored refusal's reason (RES-FORK-21) only from a JSON object: a stored value
  of another shape counts as no port claim, so it never stops the tick, every other row
  is still asked, and the row itself is asked like one with nothing stored. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_backstop_missing_forks`, `_FORK_BACKSTOP_MAX_ATTEMPTS`, `_FORK_BACKSTOP_BATCH`, `_FORK_BACKSTOP_CREATE_DEADLINE_SECONDS`, `_fork_backstop_last_asked`); `services/reservations/app/services/reservation_service.py` (`_create_reservation_fork_best_effort`) \
  Pinned by: `services/reservations/tests/test_wiring_changed_staging.py` (`test_sweep_creates_missing_fork_and_stages_initial_wiring`); `services/reservations/tests/test_fork_backstop_giveup.py` (`test_backs_off_after_cap`, `test_the_backstop_bound_is_five_one_try_creates_of_ten_seconds`, `test_a_tick_asks_at_most_the_batch_once_each_and_every_row_in_turn`, `test_rows_cabling_keeps_refusing_never_starve_a_new_row`, `test_a_hung_cabling_holds_a_tick_for_at_most_the_batch_times_the_deadline`); `services/reservations/tests/test_wiring_refusal.py` (`test_the_sweep_asks_again_every_tick_for_a_port_claim_and_wires_once_freed`, `test_a_stored_value_never_shown_as_a_refusal_is_cleared_without_telling`)
- **RES-FORK-15.** When cabling's active-fork listing fails, the whole fork reconcile
  (archive, heal, backstop) is skipped for that tick, a 200 whose body does not parse
  or is not the declared shape included: an object whose `forks` is a
  list of objects each with a UUID string `reservation_id` and an integer
  `latest_fork_version`, and whose `total`, when present, is a non-negative JSON integer
  (not a boolean; issue #1977). A page with no `forks` key, on the first request or a
  later one, is such a failure and not an empty page (issue #2021): cabling always sends
  the key, and `"forks": []` is how an honest empty page reads. A wrong field is refused before it is converted, so its
  text never reaches the failure's log line (issue #1577). The listing is paged by 200
  and ends on a short or empty page, or once the distinct forks read reach `total`; with
  no `total` only the short page ends it. It asks for at most 200 pages (40,000 forks;
  `LIST_WALK_MAX_PAGES`, issue #1991): when the 200th page is full and there is no
  `total` or it is above 40,000, the listing has failed (reason `list_unended`), so a cabling that
  never ends the list costs 200 requests and the tick's reconcile is
  skipped, never run on the forks read. A `reservation_id` the walk has already read is a
  failed listing too (reason `list_repeated`, issue #2021), so a cabling that ignores
  `skip` and answers its first page again fails at the second request instead of
  reaching `total` with the later forks never read. By decision a repeat fails here
  rather than being dropped: cabling lists oldest first (`created_at`, then `id`), so a
  fork whose create starts during the walk lands after the forks read and repeats none. One
  honest repeat is left, a fork whose create began before, and committed after, creates
  already listed; it costs that tick's reconcile, which the next tick runs, where a
  wrong set would drive the archive and the heal. A listing not finished within 60 seconds
  (`ACTIVE_FORK_LISTING_DEADLINE_SECONDS`, equal to the default
  `EXPIRATION_INTERVAL_SECONDS`) is cancelled and has failed too (a
  `TimeoutError`), so the sweep's other steps wait on it no longer. \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_fork_archive_reconcile`, `ACTIVE_FORK_LISTING_DEADLINE_SECONDS`); `services/reservations/app/services/reservation_service.py` (`_fetch_active_forks`, `_usable_active_fork_entry`); `services/common/herd_common/upstream_body.py` (`is_page_total`, `list_walk_pages`, `LIST_WALK_MAX_PAGES`) \
  Pinned by: `services/reservations/tests/test_fork_archive_reconcile.py` (`test_reconcile_survives_fetch_failure`); `services/reservations/tests/test_upstream_answer_unusable.py` (`test_an_active_fork_listing_it_cannot_use_skips_the_tick_reconcile`, `test_an_honest_active_fork_listing_is_read`); `services/reservations/tests/test_fetch_active_forks.py` (`test_an_absent_total_pages_until_a_short_page`, `test_a_full_page_with_a_total_that_is_not_a_count_is_refused`, `test_a_total_of_zero_or_the_count_ends_the_walk_after_a_full_page`, `test_a_listing_that_does_not_end_within_the_bound_is_unusable`, `test_a_listing_that_ends_within_the_bound_is_returned_whole`, `test_a_total_of_the_wrong_type_is_refused_on_the_first_page`, `test_the_walk_takes_its_bound_from_the_shared_constant`, `test_a_cabling_that_repeats_its_first_page_is_unusable`, `test_one_repeated_fork_on_a_short_last_page_is_unusable`, `test_an_honest_two_page_listing_is_returned_whole`, `test_a_page_without_a_forks_list_is_unusable_and_an_empty_one_ends_the_walk`); `services/reservations/tests/test_fork_listing_bound.py` (`test_a_page_without_the_forks_key_does_nothing_this_tick_and_the_next_tick_runs`, `test_a_listing_that_repeats_its_first_page_skips_the_tick_reconcile`, `test_an_endless_listing_skips_the_tick_reconcile_after_the_bound`, `test_a_listing_past_its_deadline_skips_the_tick_reconcile`, `test_a_listing_inside_its_deadline_is_read`, `test_the_sweep_tick_runs_its_next_step_after_an_endless_listing`, `test_the_listing_deadline_is_60_seconds`); `services/common/tests/test_upstream_body.py` (`test_the_page_bound_is_200_pages`, `test_the_walk_reads_the_bound_when_it_starts`)
- **RES-FORK-16.** The removed-device prune stages cabling's `released` delta at the
  version cabling appended, also when that list is empty (`changed` true, TOPO-FVER-4);
  cabling's "no fork" (a 404 with the detail `Fork not found`) keeps the marker only while a
  fork can still appear (ACTIVE with a topology), a 409 (archived) clears it, and a 5xx, a
  transport error, or any other error answer keeps it, another 404 included, which says
  nothing about the fork (issue #2283). So does a 2xx whose
  body does not parse (not JSON, not UTF-8, or nested deeper than the decoder's
  recursion limit) or is not the declared shape (an object with a boolean `changed`,
  and, when it is true, an integer `version_number` and `released` absent, null, or a
  list of objects); it is logged at WARNING with `action`
  `reservation_fork_prune_answer_unusable` and the fixed `reason` only (issue #1577).
  The every-tick retry of such a prune has no cap of its own; RES-FORK-17's rotation
  bounds how long it can keep other markers waiting (#1528). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_prune_removed_devices_from_fork`, `_says_no_fork`, `_prune_removed_devices_from_fork_best_effort`, `_fork_may_still_appear`) \
  Pinned by: `services/reservations/tests/test_upstream_answer_unusable.py` (`test_a_prune_answer_it_cannot_use_keeps_the_marker_and_logs_a_fixed_action`); `services/reservations/tests/test_pending_fork_prune.py` (`test_a_404_that_does_not_say_no_fork_keeps_the_marker_for_the_sweep`, `test_wrapper_no_fork_keeps_marker_while_fork_may_appear`, `test_wrapper_archived_409_clears_marker`, `test_wrapper_failure_keeps_marker`); `services/reservations/tests/test_wiring_changed_staging.py` (`test_patch_remove_calls_prune_devices_and_stages_released_delta`)
- **RES-FORK-17.** Each tick takes up to 20 reservations with a pending prune marker, one
  attempt each, at the marker's devices that the reservation does not hold (RES-FORK-27), in a rotation (#1528): ordered by
  `pending_fork_prune_attempted_at` ascending with NULLS FIRST (a row never taken comes
  first), then `updated_at`, then `id`, and every row the tick takes is stamped with the
  tick's time before it is handled, whatever follows (an attempt that fails, raises, or
  converges; the heal; the terminal clear; the bad-entry clear). The stamp is one UPDATE of
  that column keyed by id: it never moves
  `updated_at`, the status, or the marker, so a status compare-and-swap committed meanwhile
  survives it. Nothing else writes it: an edit of the devices moves no row in the order. The
  bound, with M marked rows and no new marker meanwhile: a row at place p in the order is
  taken no later than tick
  ceil(p / 20) (on it exactly while no row ahead of it leaves), because each tick's 20
  rejoin behind every row it did not take; so every marked row is taken at least once in
  every ceil(M / 20) consecutive ticks, and S rows whose prune keeps failing delay any other
  marked row by at most ceil(S / 20) ticks (each holds one place per round, never the
  batch). A row never taken is ahead of every row already taken, so rows that have already
  failed delay it by zero ticks; in #1528's case, 20 failing rows older than a 21st, the
  21st is taken on tick 2 at the latest (under the old order, `updated_at` alone, which a
  failed prune never moves, it was never taken). An edit that takes devices off also tries
  their prune itself, with everything else the marker names, after its commit
  (RES-FORK-27). How often in a row an attempt can fail has no bound.
  The bound assumes the stamps are written (a stamp that fails is logged at ERROR with
  `action` `reservation_fork_prune_attempt_stamp_failed` and the row is
  still handled, keeping its place) and that the service's clock does not step back between
  ticks (a row stamped before it did waits behind the others until the clock has passed its
  stamp) and, with more than one reservations instance, that their clocks agree; the ticks
  counted are those of any one instance. An attempt that raises out of the tick ends that
  tick for the rows after it, which keep their places; it was stamped first, so it cannot
  end the next one.
  A marker on a non-ACTIVE reservation is
  cleared without a prune, and one holding nothing actionable is healed (RES-FORK-20).
  On an `ACTIVE` row, marker entries that do not parse as a UUID are cleared in the
  same tick without a prune, and the row's other entries are retried as usual
  (RES-FORK-16). Entries are matched as UUIDs, never by spelling: an entry in any
  spelling the stdlib `uuid.UUID` parser accepts (case, braces, the `urn:uuid:`, `urn:`,
  and `uuid:` prefixes, 32 hex digits, dashes in any place) is pruned as its canonical
  id, and the clear after a converged prune removes every stored entry whose text parses
  to an id that prune settled, so the row leaves the batch; an entry that does not parse is cleared
  by its text. The clear rewrites only a non-empty list: any other stored value is left
  exactly as stored, for the heal (RES-FORK-20) (issue #1554). \
  Enforced in: `services/reservations/app/tasks/expiration.py` (`_run_pending_prune_reconcile`, `_pending_prune_stmt`, `_PENDING_PRUNE_BATCH`); `services/reservations/app/services/reservation_service.py` (`_clear_pending_fork_prune`, `_parse_prune_marker_entry`, `_stamp_pending_prune_attempt`); `services/reservations/app/models/reservation.py` (`Reservation`); `services/reservations/migrations/versions/0020_pending_fork_prune_attempted_at.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_pending_fork_prune.py` (`test_sweep_retries_pending_prune_and_clears_on_success`, `test_sweep_terminal_reservation_clears_marker_without_prune`, `test_each_tick_retries_the_oldest_batch_oldest_first_and_the_rest_next_tick`, `test_non_uuid_entries_are_cleared_and_every_valid_entry_is_kept_and_pruned`, `test_a_spelled_entry_is_pruned_once_then_cleared_and_leaves_the_batch`, `test_the_clear_matches_entries_by_uuid_and_keeps_the_rest`, `test_a_terminal_row_with_spelled_entries_clears_to_sql_null`, `test_the_clear_leaves_a_marker_that_is_not_a_list_for_the_heal`); `services/reservations/tests/test_pending_prune_rotation.py` (`test_twenty_rows_that_keep_failing_cannot_hold_the_batch_from_a_newer_marker`, `test_rows_that_keep_failing_delay_another_marker_by_at_most_ceil_s_over_20_ticks`, `test_every_marked_row_is_taken_at_least_once_in_every_ceil_m_over_20_ticks`, `test_every_row_the_tick_takes_is_stamped_whatever_branch_follows`, `test_only_the_rows_the_tick_takes_are_stamped`, `test_the_stamp_writes_its_column_alone_and_leaves_updated_at`, `test_the_stamp_is_one_update_of_its_column_keyed_by_id`, `test_a_status_cas_committed_between_the_select_and_the_stamp_survives_it`, `test_a_failed_stamp_is_logged_and_the_row_is_still_attempted`, `test_the_order_is_attempt_time_nulls_first_then_updated_at_then_id`, `test_the_statement_spells_nulls_first_for_postgres`); `services/reservations/tests/test_pending_prune_attempt_time_migration.py` (`test_upgrade_adds_a_nullable_column_every_existing_row_reads_as_null`, `test_downgrade_drops_the_column_and_keeps_the_rows`, `test_offline_sql_on_postgres_is_one_add_and_one_drop_of_a_timestamptz`, `test_the_migration_adds_the_column_the_model_declares`, `test_reservations_chain_is_linear_and_0021_revises_0020`); `services/reservations/tests/test_pending_fork_prune_live_pg.py` (`test_the_rotation_order_and_the_starvation_case_on_postgres`, `test_the_stamp_waits_for_a_concurrent_status_cas_and_keeps_what_it_wrote`); `services/reservations/tests/test_prune_spares_booked_devices.py` (`test_a_removal_settles_all_that_is_owed`, `test_a_removal_overtaken_by_an_add_tries_what_else_is_owed`, `test_an_edit_moves_no_row_in_the_sweeps_rotation`)
- **RES-FORK-27.** An edit of an `ACTIVE` reservation's device set tells cabling its number
  before it commits, and a prune never touches a device the reservation holds at the moment
  the prune is carried out: not its wires, not its node on the stored draft, and no version
  is saved without it (issue #2379).
  - The edit's call, `PUT /internal/forks/{id}/device-set`, is its last step before the
    commit, under the row lock of RES-PATCH-15 and after its status guard, whether the
    reservation has a fork yet or not. When cabling does not take the number within 5
    seconds, all told (it does not answer, or answers anything but 204), the edit is 503 and
    changes nothing: no device, no other field, no marker, no event. This holds for an edit
    that takes devices off as for one that adds them. An edit that changes no device, and
    an edit of a `PENDING` reservation, make no such call.
  - When cabling was told a higher number already, by an edit that never committed, the
    edit takes the next number after that one and tells it again.
  - From cabling's answer on, no save, create, or prune made for an earlier set changes the
    fork (TOPO-ORDER-3), so one that arrives later is refused, and is sent again for the set
    there is then (RES-FORK-28).
  - A prune is an attempt at every device the marker names, also what an earlier edit left
    owed, less every device the reservation holds, and carries the number of the set it was
    judged against. With nothing left to prune cabling is asked nothing. This is so for the
    attempts an edit makes after its commit (at most three) and for the sweep's. An attempt
    holds no lock across a call.
  - What an attempt settled leaves the marker: what was pruned, what the reservation holds,
    and, where no fork can appear any more, what there was no fork to prune from. It is
    cleared under the row lock, and only while the reservation's number is still the one the
    attempt carried; otherwise the marker stays as it is, and the next attempt settles it. A
    prune that fails leaves the marker.
  - Of attempts that overlap with no edit between them, each is carried out, and all but the
    first find nothing to release.
  - An edit takes every device the reservation holds after it out of the marker, in its own
    transaction. The marker is read under the row lock, not as first read.
  - A refused edit leaves the dialog open with the choice in it, and its message starts with
    `The reservation was not changed. Try again in a minute.`, as for every 503 of a PATCH a
    dialog or a Commit that adds devices sends. For the devices a Commit takes off, the
    message says that they are still on the reservation (TOPO-UIFORK-2).
  - What a failed prune still owed for a device added again is kept, not released: its
    wires stay ACTIVE and its node stays on the draft, as if it had not been removed. A
    prune that was carried out before the device was added again stands, and the device
    is then like any other added one (RES-PATCH-12). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`update_reservation`, `_commit_reservation_edit`, `_tell_device_set`, `_write_prunes_owed_after_edit`, `_union_prune_marker`, `_devices_marked_for_a_prune`, `_prune_removed_devices_from_fork`, `_clear_pending_fork_prune`); `services/cabling/app/routes/forks.py` (`tell_device_set_internal`, `prune_fork_devices_internal`) \
  Pinned by: `services/reservations/tests/test_prune_spares_booked_devices.py` (`test_a_device_added_again_is_never_pruned`, `test_the_other_device_still_owed_is_pruned_and_the_one_added_again_is_not`, `test_a_second_removal_does_not_prune_a_device_added_back_before_it`, `test_one_edit_that_adds_the_owed_device_and_removes_another`, `test_a_device_removed_again_after_it_was_added_again_is_pruned`, `test_a_dynamic_instance_stays_owed_when_another_device_is_added_again`, `test_a_dynamic_instance_added_again_is_not_in_conflict_with_its_own_reservation`, `test_an_edit_cabling_does_not_answer_changes_nothing`, `test_an_edit_cabling_answers_anything_else_changes_nothing`, `test_an_add_that_loses_its_status_guard_leaves_the_prune_owed`, `test_an_edit_stands_when_there_is_no_fork_yet`, `test_an_edit_waits_for_cabling_no_longer_than_its_bound`, `test_a_removal_takes_a_device_held_all_along_out_of_the_marker`, `test_an_add_leaves_a_marker_that_does_not_name_the_device_as_it_was`, `test_the_add_judges_the_marker_under_its_lock_not_as_first_read`, `test_an_add_that_commits_before_the_sweep_reads_the_marker_is_seen`, `test_an_add_that_commits_while_the_prune_is_on_its_way_outruns_it`, `test_a_swap_that_adds_the_owed_device_outruns_the_prune_on_its_way`, `test_a_device_removed_again_during_the_prune_that_left_it_out_is_settled`, `test_a_debt_another_attempt_settled_is_not_pruned_again`, `test_a_settled_device_is_left_out_of_an_attempt_at_what_is_still_owed`, `test_a_settled_device_is_not_cleared_when_there_was_no_fork_yet`, `test_a_device_removed_again_after_it_was_judged_held_is_settled`, `test_a_removal_that_finds_no_fork_settles_all_that_is_owed`, `test_there_is_no_attempt_when_nothing_is_owed`, `test_an_end_of_a_prune_that_a_newer_one_outran_clears_nothing`, `test_a_device_removed_again_before_its_first_prune_ended_stays_owed`, `test_a_device_removed_again_after_there_was_no_fork_yet_stays_owed`, `test_a_held_device_an_old_marker_names_is_owed_its_prune_once_removed`, `test_an_attempt_sends_no_prune_for_what_another_settled`, `test_a_removal_that_a_sweep_outran_finds_its_device_settled`, `test_two_attempts_settle_one_debt_in_whatever_order_their_steps_come`, `test_a_prune_on_its_way_is_outrun_by_an_add_after_another_attempt_settled_it`, `test_a_removal_settles_all_that_is_owed`, `test_a_removal_overtaken_by_an_add_tries_what_else_is_owed`, `test_an_edit_moves_no_row_in_the_sweeps_rotation`, `test_the_sweep_settles_a_marker_that_names_a_held_device`, `test_a_device_another_reservation_holds_is_still_pruned_from_this_one`, `test_a_prune_that_cannot_read_what_is_held_is_not_sent`, `test_no_sequence_of_edits_and_ticks_prunes_a_held_device`); `services/reservations/tests/test_prune_spares_booked_devices_live_pg.py` (`test_a_sweep_that_read_the_marker_waits_for_an_open_add_and_spares_the_device`, `test_an_add_waits_for_the_sweeps_read_and_outruns_the_prune_that_follows`, `test_a_sweep_that_read_a_marker_another_settled_prunes_nothing`, `test_a_late_end_of_a_prune_leaves_the_newer_debt`, `test_a_sweep_waits_for_the_read_of_another_and_both_settle`, `test_two_calls_go_past_one_number_together`, `test_two_sweeps_of_one_marker_prune_what_is_due_and_nothing_held`, `test_an_add_that_commits_at_any_step_of_a_sweep_keeps_what_the_fork_holds`); `services/reservations/tests/test_fork_device_set.py` (`test_a_refusal_for_an_edit_that_never_committed_sends_the_same_set_past_it`, `test_an_edit_of_an_active_reservations_devices_tells_cabling_its_number`, `test_an_edit_takes_the_next_number_after_a_higher_one_cabling_was_told`, `test_an_edit_raises_the_committed_number_and_not_the_one_it_read_first`, `test_an_edit_tells_cabling_after_its_last_check_and_keeps_nothing_when_it_fails`); `services/reservations/tests/test_fork_device_set_live_pg.py` (`test_a_save_under_way_during_an_edit_is_judged_by_the_devices_after_it`, `test_a_save_under_way_during_an_edit_is_stored_when_the_devices_after_it_allow_it`, `test_a_prune_that_arrives_after_its_device_was_added_back_changes_nothing`, `test_an_edit_cabling_was_told_of_and_that_changed_nothing_holds_nothing_back`, `test_two_attempts_at_one_prune_settle_it`, `test_an_edit_waits_for_cabling_to_answer_and_is_made_once_it_does`, `test_a_create_under_way_during_an_edit_is_sent_again_for_the_devices_after_it`); `services/reservations/tests/test_pending_fork_prune.py` (`test_union_during_an_inflight_prune_keeps_both_ids_then_clears_to_sql_null`); `tests/integration/test_device_set_patch_wiring.py` (`test_a_device_added_again_keeps_its_line_and_its_place_when_its_prune_failed`); `frontend/src/test/lib/windowConflict.test.ts` (`says first that nothing was changed for a 503, and for no other status`); `frontend/src/test/components/EditDevicesModal.test.tsx` (`says that nothing was changed when a service HERD needs did not answer`)
- **RES-FORK-28.** Every change of an `ACTIVE` or `PENDING` reservation's device set raises
  its number, in the same transaction. A fork save, a fork create, and a prune carry the
  number of the set they were made for.
  - `reservations.device_set_number` starts at 0 and goes up by one when devices join and by
    one when devices leave, from the value committed under the row lock. The two writers of
    the set raise it, so every writer does, a create and a provision result included. A
    number names one set; one set can have had several numbers.
  - Each of these calls reads the set, its number, and the status together, under the row
    lock, in a transaction that ends before the call. Each of the three tries of a fork
    create reads them anew.
  - When cabling answers that it was told a higher number (TOPO-ORDER-3), the call reads
    them again and is sent again. If the stored number is still lower than the one cabling
    names, no edit committed with that one, and the reservation's number goes one past it,
    for the same set, without moving `updated_at`.
  - A call refused three times in a row is given up. A save answers 503 `{"error":
    "fork_device_set_changed", "message": "The reservation's devices kept changing, so
    nothing was stored. Try again."}` and stages nothing; a create and a prune are failed
    tries like one cabling did not answer, so no create is refused for good by it
    (RES-FORK-2) and the marker stays.
  - All tries of one save fall under the one time limit of RES-FORK-26, which starts with the
    first, and the reads and calls of one try of a create at activation under one of 10
    seconds. A save is not sent again once the reservation is no longer `ACTIVE`: it answers
    the 409 of RES-FORK-6.
  - A save that was sent before the reservation ended can still store one version until the
    fork is archived (RES-FORK-12), at most 20 seconds after it was sent. Execution applies
    no wiring for a reservation that has ended.
  - A cabling from before this rule ignores the number on a save, a create, and a prune, and
    has no route for the edit's call, so until it is upgraded an edit of an `ACTIVE`
    reservation's devices answers 503 `Cabling device set returned 404`, or, from a cabling
    that has no fork validation either (RES-PATCH-8), `Cabling validation returned 404` when
    the reservation has a topology. \
  Enforced in: `services/reservations/app/models/reservation.py` (`Reservation`); `services/reservations/app/services/fork_device_set.py` (`for_device_set`, `device_set_to_send`, `told_number`, `DeviceSet`, `DeviceSetKeptChanging`, `DEVICE_SET_TRIES`); `services/reservations/app/routers/reservations.py` (`_forward_fork_save`); `services/reservations/app/services/reservation_service.py` (`_create_reservation_fork`, `_lazy_create_reservation_fork`, `_send_fork_create`, `_prune_removed_devices_from_fork`); `services/common/herd_common/fork_device_set.py` (`FORK_DEVICE_SET_CHANGED_ERROR`); `services/reservations/migrations/versions/0027_device_set_number.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_fork_device_set.py` (`test_a_change_of_the_set_raises_its_number`, `test_devices_that_join_raise_the_number_once`, `test_only_the_two_writers_of_the_set_write_a_membership`, `test_the_set_is_read_with_its_number_and_status`, `test_a_number_goes_past_one_cabling_was_told_and_it_lacks`, `test_there_is_no_set_to_send_for_no_reservation`, `test_a_request_reads_through_its_own_session_and_ends_its_transaction`, `test_only_a_refusal_of_the_number_names_one`, `test_a_refused_call_is_sent_again_for_the_set_there_is_now`, `test_a_call_refused_each_time_is_given_up_and_no_answer_is_made_of_it`, `test_any_other_answer_ends_it`, `test_a_save_carries_the_set_and_its_number_and_is_sent_again_when_refused`, `test_a_save_outrun_each_time_answers_503_and_that_nothing_was_stored`, `test_a_save_is_not_sent_again_for_a_reservation_that_ended_meanwhile`, `test_every_try_of_a_save_falls_under_its_one_time_limit`, `test_a_create_refused_for_its_number_is_never_final`, `test_each_try_of_a_create_reads_the_set_anew`); `services/reservations/tests/test_fork_device_set_live_pg.py` (`test_a_save_under_way_during_an_edit_is_judged_by_the_devices_after_it`, `test_a_save_under_way_during_an_edit_is_stored_when_the_devices_after_it_allow_it`, `test_a_create_under_way_during_an_edit_is_sent_again_for_the_devices_after_it`, `test_a_save_that_draws_a_device_an_edit_added_meanwhile_is_judged_by_the_devices_after_it`, `test_a_create_whose_topology_draws_a_device_an_edit_added_meanwhile_makes_the_fork`); `services/reservations/tests/test_device_set_number_migration.py` (`test_every_row_there_is_and_every_row_of_the_release_before_reads_0`, `test_downgrade_drops_the_column_and_an_upgrade_after_it_starts_at_0`); `services/reservations/tests/test_reservation_device_name_migration.py` (`test_reservations_chain_is_linear_and_ends_with_0025_to_0031`)
- **RES-FORK-29.** Cabling is told which devices of a live reservation are instances, and draws
  them in its fork (TOPO-INST-1), whichever step makes the fork and also when it exists (issue
  #2652).
  - Every fork create of a reservation with dynamic requests reads its devices from inventory
    for this service, and names those with a `request_id` in `instances`. A reservation with none
    is asked nothing, and its create carries no such field. A reservation that is not `ACTIVE`
    names none.
  - The reads take at most 3 seconds (`READ_SECONDS`), so that wiring does not wait for them. A
    device that could not be read may be an instance: the fork is made without it, and the
    instances are owed.
  - What is owed is told by the next read of the fork, before it is answered, and by the sweep: at
    most 5 reservations a tick, by id, going on where the tick before stopped. A failed try
    answers the read with the fork as it is. A read whose canvas lacks an instance that was told
    tells it again, as after a cabling from before this rule.
  - What was told lives in process memory, by the device set's number. So each live reservation is
    told once after a restart and once after an edit of its devices. A fork from before this rule
    thus gets its instances at its first read after the upgrade, or within n / 5 ticks, for n live
    reservations with instances. \
  Enforced in: `services/reservations/app/services/fork_instances.py` (`held_instances`, `instances_drawn`, `note_instances_told`, `READ_SECONDS`); `services/reservations/app/services/reservation_service.py` (`_send_fork_create`, `_fork_create_body`, `_lazy_create_reservation_fork`); `services/reservations/app/routers/reservations.py` (`_instances_now_drawn`); `services/reservations/app/tasks/expiration.py` (`_draw_missing_instances`, `_INSTANCE_DRAW_BATCH`) \
  Pinned by: `services/reservations/tests/test_fork_instances.py` (`test_whichever_step_makes_the_fork_names_every_instance_once`, `test_a_fork_from_before_is_completed_once`, `test_the_sweep_reaches_every_fork_from_before`, `test_a_fork_that_keeps_failing_holds_no_other_back`, `test_a_fork_cabling_refused_for_good_is_not_asked_for_again`, `test_a_read_is_answered_when_the_drawing_fails`, `test_an_edit_of_the_devices_is_told_once_more`, `test_a_canvas_that_lacks_what_was_told_is_told_again`, `test_a_reservation_that_is_not_live_gets_nothing`, `test_a_set_read_as_not_live_names_no_instance`, `test_an_unread_device_is_asked_for_again_and_one_that_is_gone_is_not`, `test_a_fork_does_not_wait_for_an_inventory_that_hangs`, `test_instances_cabling_refused_are_owed_to_the_next_sweep`, `test_what_is_kept_goes_with_the_reservation`); `tests/integration/test_reservation_instances_in_the_fork.py` (`test_a_fork_from_before_is_completed_at_its_next_read`)
- **RES-FORK-20.** The pending prune marker is SQL NULL exactly when nothing is pending,
  held by three parts. Every writer stores SQL NULL or a non-empty list, whichever path
  empties the marker (a full clear, a partial clear followed by a full one, a terminal or
  corrupt-entry clear by the sweep) or never sets it. Migration 0018 repaired the stored
  rows once: JSON `null` and an empty list, from before issue #1522, became SQL NULL (its
  downgrade is a no-op). And the reconciler of RES-FORK-17 heals any marker it selects
  that holds nothing actionable (anything but a non-empty list: JSON `null`, an empty
  list, a corrupt non-list value, as a process on the previous code could still write) to
  SQL NULL in the same tick, in any status, without iterating it, so a corrupt value
  never stops the rows after it; the heal reads the marker again under the row lock,
  which it holds until its UPDATE commits (so a concurrent write waits for the heal and
  is never nulled by it), and leaves the marker if a concurrent write made it a
  non-empty list. The heal's write also moves `updated_at` (the model's `onupdate`), as
  the ORM clear always has. A non-list value is logged at
  ERROR by type name only. So the reconciler never keeps a row with nothing pending in
  its batch for more than one tick, and a backlog of emptied rows cannot keep a new
  marker out of it. \
  Enforced in: `services/reservations/app/models/reservation.py` (`Reservation`); `services/reservations/app/services/reservation_service.py` (`_clear_pending_fork_prune`, `_prune_marker_actionable`, `_heal_non_actionable_prune_marker`); `services/reservations/app/tasks/expiration.py` (`_run_pending_prune_reconcile`); `services/reservations/migrations/versions/0018_pending_fork_prune_sql_null.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_pending_fork_prune.py` (`test_every_emptying_path_stores_sql_null_and_is_never_selected`, `test_union_during_an_inflight_prune_keeps_both_ids_then_clears_to_sql_null`, `test_a_new_marker_is_pruned_behind_more_than_a_batch_of_emptied_rows`, `test_a_non_actionable_marker_is_healed_and_the_rows_behind_it_still_run`, `test_a_corrupt_marker_is_logged_at_error_by_type_only`, `test_a_real_marker_written_between_the_select_and_the_heal_survives`, `test_the_heal_leaves_sql_null_and_real_markers_unwritten`); `services/reservations/tests/test_pending_fork_prune_sql_null_migration.py` (`test_upgrade_leaves_exactly_sql_null_or_a_non_empty_list_and_runs_twice`, `test_upgrade_honours_db_schema`); `services/reservations/tests/test_pending_fork_prune_live_pg.py` (`test_every_orm_emptying_write_stores_sql_null_on_postgres`, `test_the_heal_stores_sql_null_for_json_null_and_a_corrupt_marker_on_postgres`, `test_the_heal_holds_the_row_lock_from_its_re_read_to_its_update`, `test_migration_0018_rewrites_empty_markers_to_sql_null_on_postgres`)
- **RES-FORK-18.** Wiring status is readable in any status; wiring retry is refused with
  409 on `PENDING` and `PENDING_PROVISION`; execution's 4xx keeps its status and
  relays its unwrapped JSON detail, and its 5xx or absence is 503. A 4xx whose body
  cannot be relayed (in the sense below) keeps its status and answers `Execution request
  failed`, never the body's text. A 2xx whose body cannot be relayed (not JSON, not
  UTF-8, nested deeper than `JSON_OBJECT_MAX_DEPTH`, 63 levels, itself being level 1,
  or holding `NaN`, `Infinity`, or a string or key with a lone surrogate) is 503
  `Execution service is unavailable`; any other JSON value of a 2xx is relayed
  unchanged, and a 204 or an empty 2xx relays as null (issues #1577 and #2033).
  Execution's own answers nest three levels. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_wiring_status`, `retry_reservation_wiring`, `_relay_execution_response`, `_relay_success_body`, `_cabling_detail`, `EXECUTION_REQUEST_FAILED`); `services/common/herd_common/upstream_body.py` (`read_relayed_body`) \
  Pinned by: `services/reservations/tests/test_wiring_proxy_endpoints.py` (`test_status_allowed_for_completed_reservation`, `test_retry_pre_provision_409_pinned_wording`, `test_retry_execution_frozen_409_passthrough`, `test_retry_execution_unreachable_maps_to_503`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_an_upstream_4xx_is_relayed_with_its_status_and_unwrapped_detail`, `test_an_upstream_5xx_is_503`, `test_an_upstream_transport_error_is_503_failed_to_contact`, `test_an_upstream_2xx_that_does_not_parse_is_503_with_fixed_wording`, `test_an_upstream_2xx_of_another_json_type_relays_unchanged`, `test_an_upstream_204_or_empty_2xx_relays_as_null`, `test_an_upstream_4xx_that_is_not_json_answers_fixed_wording`, `test_an_upstream_2xx_at_its_depth_bound_is_relayed_unchanged`, `test_an_upstream_2xx_past_its_depth_bound_is_503_with_fixed_wording`, `test_an_error_detail_is_relayed_at_the_bound_and_fixed_wording_past_it`)
- **RES-FORK-19.** The detail modal offers Edit topology (an `ACTIVE` reservation) and
  View as-built (an ended one) to the owner and to an admin or superadmin whoever owns
  the reservation, as the API serves them (RES-FORK-4, issue #2164), and only when the
  reservation has a `topology_id` or dynamic requests; a regular user who does not own it sees
  neither. With no topology the editor opens at `/topology/reservation?reservationId=<id>` and
  reads none. A reservation with neither has a fork from its first read and no button to it. \
  Enforced in: `frontend/src/lib/reservationStatus.ts` (`canEditForkAs`, `canViewAsBuiltAs`, `forkDrawsSomething`, `forkEditorPath`, `actsOnReservationAs`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`canEditFork`, `canViewAsBuilt`) \
  Pinned by: `frontend/src/test/components/ReservationDetailModalEditTopology.test.tsx` (`shows Edit topology for the owner of an ACTIVE reservation with a topology_id`, `hides both affordances for a non-owner even with a topology_id`, `hides both affordances when topology_id is null`, `opens the fork of an %s reservation that names no topology and booked instances`, `%s on a %s reservation of a regular user`, `an %s's Edit topology on another user's reservation opens the same fork view`); `frontend/src/test/lib/reservationStatus.test.ts` (`the edit helpers by caller and status (issue #2164)`)

- **RES-FORK-21.** A refused fork create (RES-FORK-2), at activation, by the sweep, or
  lazily on read, is stored on the reservation. `wiring_refusal` holds the reason,
  `port_claimed` (RES-FORK-2's port claim), `device_not_in_reservation` (cabling's
  `fork_device_not_member` 409), `topology_gone` (its `fork_parent_version_gone` 409: the
  version the reservation was booked from is gone, RES-TOPO-9), or `other` (every other 409 or 422, a body that cannot
  be read, and a conflicts list with any malformed entry), and for a port claim the
  conflicting ports, each a `device_id` in canonical UUID form and a `port` of 1 to 255
  characters, each pair once, sorted, at most 50, with the number past that counted;
  never cabling's message and never the other booking's id. `wiring_refused_at` is when
  that value last changed. Both are SQL NULL when there is no refusal. The row is
  written only while it is `ACTIVE` and only when the value differs from the stored one,
  so the sweep hearing the same answer every tick writes nothing and leaves `updated_at`
  where it is; a change moves `updated_at`. A record reads the stored value under a row
  lock (`SELECT ... FOR UPDATE`), so two writers of a refusal, and a status change
  racing one, take turns: the later reads what the earlier committed. A fork create cabling accepts, at
  activation, by the sweep, or on read, clears both, and so does the sweep when cabling's
  active-fork listing names the reservation (one with a topology, the rows the sweep
  reads); these four are the only writers that clear it, and a clear reads the stored
  value under the same row lock, only on an `ACTIVE` row with something stored, and
  tells the owner (RES-FORK-25). Each write is best-effort, in a session of
  its own: a database failure is logged at ERROR with `action`
  `reservation_wiring_refusal_record_failed` and changes nothing activation, the sweep,
  or the fork read do, the read's 503 included (RES-FORK-5); the write and its event
  (RES-FORK-23, RES-FORK-25) then both roll back. Every reservation response
  carries `wiring_refusal`: null unless the reservation is `ACTIVE` and has a stored
  refusal; otherwise `reason`, `retrying` (true for a port claim on a reservation with a
  topology, the rows the sweep asks again), `ports` (the stored conflicts on a device of
  the reservation's own device set as it is now), `other_ports` (every other stored
  conflict, which may name a transit device its owner cannot see (issue #1008), plus
  those past the bound), and `refused_at`. Only the owner or an admin receives it: the
  calendar, the one route that answers another user's reservation to a non-admin,
  answers it as null on every reservation the caller does not own, and every other
  route that answers a reservation answers only its owner or an admin. The v1 facade
  does not carry it.
  Known gap, see #2635. \
  Enforced in: `services/reservations/app/models/reservation.py` (`Reservation`, `wiring_refusal_answer`, `WIRING_REFUSAL_MAX_PORTS`, `WIRING_REFUSAL_PORT_MAX_LENGTH`); `services/reservations/app/services/reservation_service.py` (`_wiring_refusal_record`, `_claimed_ports`, `_record_wiring_refusal`, `_create_reservation_fork_best_effort`, `_lazy_create_reservation_fork`); `services/reservations/app/tasks/expiration.py` (`_backstop_missing_forks`); `services/reservations/app/routers/reservations.py` (`get_calendar_reservations`, `_withhold_from_other_users`); `services/reservations/app/schemas/reservation.py` (`WiringRefusal`, `ReservationResponse`); `services/reservations/migrations/versions/0025_wiring_refusal.py` (`upgrade`) \
  Pinned by: `services/reservations/tests/test_wiring_refusal.py` (`test_a_port_claim_records_each_port_once_canonical_and_sorted_and_never_the_holder`, `test_a_membership_refusal_records_device_not_in_reservation`, `test_every_other_refusal_or_malformed_answer_is_other_and_final`, `test_the_record_keeps_at_most_the_bound_and_counts_the_rest`, `test_activation_records_each_reason_on_its_row_alone`, `test_an_identical_refusal_writes_nothing_and_logs_at_info`, `test_a_changed_refusal_is_written_and_warned_again`, `test_the_sweep_clears_a_stored_refusal_once_cabling_lists_a_fork`, `test_the_sweep_leaves_a_listed_row_with_no_refusal_unwritten`, `test_a_fork_created_at_activation_clears_the_stored_refusal_alone`, `test_only_an_active_row_is_written`, `test_no_refusal_and_a_cleared_refusal_are_sql_null_never_json_null`, `test_a_database_failure_while_recording_is_logged_and_swallowed`, `test_a_database_failure_while_clearing_never_breaks_activation_or_the_sweep`, `test_the_answer_names_only_ports_on_the_reservations_own_devices_and_counts_the_rest`, `test_the_answer_is_null_unless_active`, `test_the_answer_says_retrying_only_for_a_port_claim_the_sweep_can_retry`, `test_a_stored_value_of_another_shape_never_breaks_the_answer`, `test_the_owner_reads_the_refusal_on_the_detail_and_the_list`, `test_the_calendar_shows_a_refusal_to_its_owner_and_an_admin_and_to_no_other_user`, `test_an_ended_reservation_shows_no_refusal`, `test_every_route_that_answers_a_reservation_is_known`, `test_a_refused_lazy_create_records_the_refusal_and_still_answers_503`, `test_a_lazy_create_cabling_accepts_clears_the_refusal`, `test_a_lazy_create_whose_record_fails_still_answers_503`); `services/reservations/tests/test_wiring_refusal_race_live_pg.py` (`test_a_write_racing_a_status_change_waits_and_leaves_the_ended_row_alone`, `test_two_writers_of_one_refusal_take_turns_and_tell_the_owner_once`); `services/reservations/tests/test_wiring_refusal_migration.py` (`test_upgrade_adds_two_nullable_columns_every_existing_row_reads_as_sql_null`, `test_downgrade_drops_both_columns_and_keeps_the_rows_then_upgrades_again`, `test_offline_sql_on_postgres_is_two_adds_and_two_drops`, `test_the_migration_adds_the_columns_the_model_declares`, `test_0025_revises_0024`)
- **RES-FORK-22.** The user interface tells the user why an `ACTIVE` reservation has no
  wiring when its answer carries a `wiring_refusal` (RES-FORK-21): the detail modal and
  its Wiring tab show a notice built from it, never from cabling's text. The Wiring tab
  says the cause, naming each held port by its device's label from the shared name
  source of RES-VIEW-5 (its name, or `Loading name`, `Unnamed device`, `Hidden device`,
  or `Unknown device`, never any part of its id; issue #2141) and only counting
  `other_ports`, and either, while `retrying`, that HERD
  keeps trying in the background, that when the ports the wiring needs are free HERD
  starts setting it up by itself and the notice goes away, and that the owner has
  nothing to do (no promise of when; issue #2135), or, for a final refusal, that it does
  not keep trying by itself and how to recover (for `other`, to correct the topology and
  open the tab again, and to book again if the notice stays, as it does for a reservation
  that stored the version it was booked from, RES-TOPO-9;
  for `topology_gone`, that the topology was deleted and to book again from another); every other tab shows one line and a
  button that opens the Wiring tab. A refusal whose fields it cannot read still says
  wiring was not set up. While `retrying`, the owner's open detail modal polls the
  reservation and the Wiring tab does not read the fork; for a final refusal the tab
  reads the fork once each time it opens, which creates it when the cause was fixed
  (RES-FORK-5). Edit topology is disabled, with the reason, while a refusal shows. \
  Enforced in: `frontend/src/components/reservations/ReservationWiringTab.tsx` (`WiringRefusalNotice`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`WiringRefusalNotice`); `frontend/src/lib/wiringRefusal.ts` (`readWiringRefusal`, `refusalCauseSentences`, `heldPortsSentence`, `refusalNextSentences`, `WIRING_RETRYING_SENTENCES`); `frontend/src/hooks/useDeviceNames.ts` (`useDeviceNames`) \
  Pinned by: `frontend/src/test/lib/wiringRefusal.test.ts` (`says HERD tries again while it retries, and the recovery when it does not`, `writes the words the lookup gives for a device it cannot name, never the id (issue #2141)`); `frontend/src/test/components/ReservationWiringTab.test.tsx` (`names the held port and says HERD tries again`, `names a held port's device the listing lacks through the batch read, and one it answered without in words, never the id (issue #2141)`, `says the topology uses a device outside the reservation, and the recovery`, `says the topology it was booked from was deleted, and to book from another`, `still says wiring was refused, without details, for a refusal it cannot read`, `renders markup in a port name as text`, `reads no fork while the server retries, and reads it once the refusal clears`); `frontend/src/test/components/ReservationDetailModal.test.tsx` (`shows one line on the Details tab whose button opens the Wiring tab`, `disables Edit topology with the reason while wiring is refused`, `re-reads the owner's reservation while the server retries`, `does not re-read it when the server does not retry`, `drops the notice, reads the fork, and shows the rows once the refusal clears`, `recovers a refusal the server does not retry once the Wiring tab's fork read succeeds`, `asks for the fork once per opening of the Wiring tab while a refusal that is not retried holds`)

- **RES-FORK-23.** The owner is told once per refusal. A refusal record written on a
  reservation (RES-FORK-21) whose reason differs from the one stored (nothing stored, a
  clear since, or another reason) stages `reservation.wiring_refused` on
  `herd.reservations.wiring_refused` in the same transaction as the write. Its payload
  is `event`, `reservation_id`, `user_id` (the owner), `reason`, and `retrying` (the
  value the answer's `retrying` has), plus the outbox's `event_id`: never a port, a
  device, the other booking, or cabling's text. A repeat of the stored refusal writes
  and stages nothing, so the sweep's retries and a final refusal asked again after a
  restart tell nobody again; a new list of held ports under the same reason is stored
  without an event; a write that does not happen (the row is not `ACTIVE`, or the
  database fails) stages nothing. Notifications turns the event into one message for
  the owner (`integration.md` INTEG-ROUTE-8), which for a refusal the sweep retries
  also says that HERD starts setting up the wiring by itself once the ports are free and
  tells the owner (RES-FORK-25). It is not a public event: integration's
  webhooks cannot subscribe to it (INTEG-HOOK-3), and the v1 facade does not carry it. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_record_wiring_refusal`, `_wiring_refused_event`, `WIRING_REFUSED_SUBJECT`); `services/reservations/app/models/reservation.py` (`wiring_refusal_retrying`) \
  Pinned by: `services/reservations/tests/test_wiring_refusal.py` (`test_a_new_refusal_tells_the_owner_once_with_the_fixed_reason_only`, `test_the_sweep_asking_again_tells_the_owner_nothing_more`, `test_new_held_ports_under_the_same_reason_are_stored_without_telling_again`, `test_a_different_reason_or_a_refusal_after_a_clear_tells_the_owner_again`, `test_a_port_claim_on_a_reservation_with_no_topology_is_told_as_not_retried`, `test_a_row_not_active_or_a_failed_write_tells_nobody`, `test_the_second_of_two_bookings_on_one_port_is_wired_after_the_first_ends`); `services/reservations/tests/test_wiring_refusal_race_live_pg.py` (`test_two_writers_of_one_refusal_take_turns_and_tell_the_owner_once`, `test_a_write_racing_a_status_change_waits_and_leaves_the_ended_row_alone`); `tests/integration/test_reservation_fork_flow.py` (`test_a_port_claimed_at_activation_is_wired_after_the_holder_ends`)
- **RES-FORK-24.** A save that cabling refuses with a port conflict (a 409 whose detail is
  an object with a non-empty `conflicts` list of objects) answers 409 with cabling's
  detail, every field kept, and adds `purpose` (one line of at most 120 characters, or
  null, `purpose_as_name`; issue #2153), `owner_name`, `start_time`, and `end_time` (the
  holding reservation's, the times as UTC instants) to each conflict whose `reservation_id` names a
  reservation the caller may see under the calendar's rule (RES-CAL-1, RES-CAL-3),
  widened to the caller's own reservations (`may_see_reservation`, the one rule the
  restore and topology save refusals share): every one for an admin, and for a non-admin
  one they own or one all of whose devices are in their visible set, read through `_fetch_visible_device_ids_strict`, asked only when a
  holder is another user's; an empty visible set names no other user's holder, a holder
  with no devices included. When that lookup cannot be answered a non-admin gets no other
  user's holder named; the save is refused all the same. Any other failure while naming
  (a database error, say) leaves cabling's 409 as it was, with no holder named, and logs
  only the error's class name. A conflict whose
  `reservation_id` is not a UUID or names no reservation, and every other 409, are relayed
  as cabling sent them (issue #2068). What this adds to a non-admin is what the calendar
  already shows them of the same booking. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`save_reservation_fork`, `_is_port_claim_detail`, `_name_port_claim_holders`, `PortClaimHolder`); `services/reservations/app/services/reservation_service.py` (`reservations_by_ids`); `services/common/herd_common/reservation_names.py` (`may_see_reservation`, `purpose_as_name`) \
  Pinned by: `services/reservations/tests/test_fork_save_conflict_holders.py` (`test_an_admin_sees_every_holders_name_and_window_and_visibility_is_not_asked`, `test_a_user_who_sees_every_device_of_the_holder_sees_its_name_and_window`, `test_a_user_who_cannot_see_one_device_of_the_holder_gets_cablings_entry_unchanged`, `test_a_user_gets_no_other_users_holder_named_when_visibility_cannot_be_read`, `test_a_user_sees_their_own_holding_reservation_without_a_visibility_lookup`, `test_the_holders_purpose_is_one_bounded_line_or_null`, `test_a_holder_with_no_devices_is_named_only_when_the_caller_sees_some_device`, `test_a_failure_while_naming_leaves_cablings_409_as_it_was`, `test_any_other_409_is_relayed_as_cabling_sent_it`); `services/reservations/tests/test_fork_endpoints.py` (`test_save_port_conflict_409_structured_passthrough`); `tests/integration/test_reservation_fork_flow.py` (`test_a_fork_save_refused_by_a_port_claim_names_the_holder`)
- **RES-FORK-26.** A canvas write that is answered here as failed for running out of time is
  not stored afterwards, unless its commit, or a difference between the two services'
  clocks, uses up the margin below (issue #2425). Cabling carries on when this service stops
  waiting, so each draft, save, and restore forwarded to it carries `apply_by`, the moment
  its commit must start by: 20 seconds after the forward for a save, 10 for a draft or a
  restore.
  Cabling refuses the write after that and changes nothing (TOPO-ORDER-2), and this service
  waits 3 seconds longer for each step of the request (the connection, the sending, and the
  answer). Cabling's refusal is answered as 503 with its detail, since the caller asked for
  nothing wrong and may ask again; a save so refused stages nothing. The two services'
  clocks must agree to within those 3 seconds, less what a commit takes: with cabling's
  further behind, a write can be stored after it was answered as failed, and with cabling's
  ahead, each write has that much less time. In the compose deployment they share one host's
  clock. A connection that breaks before `apply_by` is answered at once, and the write may
  still be stored within its time. The body's optional `write_order` is checked for its
  shape (422) and passed on as it is (TOPO-ORDER-1); an `apply_by` in the caller's body is
  ignored. A cabling from before this rule ignores both fields and takes the write as it
  arrives, and so does this one from a reservations service that sends neither. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`_cabling_canvas_write`, `_relay_cabling_fork_response`, `ForkCanvasBody`, `ForkSaveBody`, `ForkRestoreBody`); `services/reservations/app/services/reservation_service.py` (`FORK_SAVE_APPLY_SECONDS`, `FORK_DRAFT_APPLY_SECONDS`, `FORK_WRITE_MARGIN_SECONDS`) \
  Pinned by: `services/reservations/tests/test_fork_write_order.py` (`test_the_order_is_passed_on_and_the_wait_outlasts_the_time_the_write_has`, `test_a_caller_that_names_no_session_is_forwarded_without_an_order`, `test_a_restore_with_no_body_at_all_is_still_forwarded`, `test_the_callers_own_apply_by_is_not_passed_on`, `test_an_order_out_of_shape_is_422_and_nothing_is_forwarded`, `test_a_write_cabling_gave_up_as_too_late_is_503_with_its_words`, `test_a_canvas_older_than_the_stored_one_stays_a_409`); `tests/unit/test_fork_write_time_limits.py` (`test_a_save_has_more_time_than_cablings_routing_pass`, `test_the_page_waits_for_a_restore_longer_than_reservations_does`)
- **RES-FORK-25.** The owner is told once when a refusal clears. A clear of a stored
  refusal (RES-FORK-21) that writes the row stages `reservation.wiring_unblocked` on
  `herd.reservations.wiring_unblocked` in the same transaction as the write, when the
  value it cleared is a JSON object (the shape the answer shows as a refusal, whatever
  its reason). Its payload is `event`, `reservation_id`, and `user_id` (the owner), plus
  the outbox's `event_id`: no reason, port, device, other booking, or cabling's text.
  Every writer that clears does so because cabling's fork now exists, and the stored
  reasons that can reach each are: activation's create, rarely any (it runs after the
  row commits as `ACTIVE`, so it finds only a refusal that a racing lazy create on read
  or the sweep stored in the gap before its own create succeeded); the sweep's create,
  `port_claimed` at each of its turns, and `device_not_in_reservation` or `other` once
  after a process restart (RES-FORK-2); the sweep seeing the active-fork listing, and
  the lazy create on read, any of the three, since a read can create the fork once its cause is fixed (RES-FORK-22). So the event
  is staged for every reason. Nothing is staged when nothing is stored, when the stored
  value is not an object (the answer never showed it; it is cleared all the same), when
  the row is not `ACTIVE` (an end by cancel, release, completion, or failure leaves the
  stored value as it is and the answer null, and tells nobody), when a refusal is
  replaced by another (RES-FORK-23), or when the write does not happen: a database
  failure rolls the clear and its event back together, and the stored refusal is still
  owed its one event by the next clear. Two clears take turns on the row lock, and the
  later finds nothing stored and stages nothing; the clear's UPDATE repeats the read's
  conditions, so a read made stale by another writer also stages nothing.
  Notifications turns the event into one message for the owner, under the owner's
  `reservation.wiring_refused` preference (`integration.md` INTEG-ROUTE-9,
  INTEG-PREFS-11). The message says HERD is now setting up the wiring, not that it is
  set up: execution builds it afterwards, and a row can still fail
  (`provisioning-and-wiring.md`). It is not a public event: integration's webhooks
  cannot subscribe to it (INTEG-HOOK-3), and the v1 facade does not carry it (issue
  #2135). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_record_wiring_refusal`, `_wiring_unblocked_event`, `WIRING_UNBLOCKED_SUBJECT`, `_create_reservation_fork_best_effort`, `_lazy_create_reservation_fork`); `services/reservations/app/tasks/expiration.py` (`_backstop_missing_forks`) \
  Pinned by: `services/reservations/tests/test_wiring_refusal.py` (`test_every_writer_that_clears_a_refusal_tells_the_owner_exactly_once`, `test_two_writers_clearing_one_refusal_tell_the_owner_once`, `test_a_clearing_writer_with_nothing_stored_tells_nobody`, `test_a_stored_value_never_shown_as_a_refusal_is_cleared_without_telling`, `test_a_refusal_on_a_row_that_ended_is_never_cleared_or_told`, `test_cancel_or_release_ends_the_notice_without_telling`, `test_a_refusal_replaced_by_another_refusal_tells_nothing_of_a_clear`, `test_a_clear_whose_event_fails_keeps_the_refusal_and_is_told_by_the_next`, `test_the_clear_update_keeps_its_conditions_when_its_read_is_stale`, `test_a_lazy_create_cabling_accepts_clears_the_refusal`, `test_the_second_of_two_bookings_on_one_port_is_wired_after_the_first_ends`); `services/reservations/tests/test_wiring_refusal_race_live_pg.py` (`test_two_clears_of_one_refusal_take_turns_and_tell_the_owner_once`, `test_a_write_racing_a_status_change_waits_and_leaves_the_ended_row_alone`); `tests/integration/test_reservation_fork_flow.py` (`test_a_port_claimed_at_activation_is_wired_after_the_holder_ends`)

**Out of scope.** Fork contents, save reconcile, port claims, version history, restore
semantics, and the wiring ledgers are cabling's and execution's (`topology.md`,
`provisioning-and-wiring.md`).

### 8.13 Bulk cancel and release

**What it does.** On the Reservations list a user ticks rows (or all rows on the page)
and cancels or releases them together. One confirmation says how many will run and how
many will be skipped and why; the result reports successes and failures, and failed rows
stay selected.

**Surfaces.** User interface `frontend/src/pages/ReservationsPage.tsx`, logic in
`frontend/src/lib/reservationBulk.ts`, fan-out in `frontend/src/api/reservations.ts`
(`useBulkReservationAction`). There is no bulk route: each selected row is one
`DELETE /{id}` or `PUT /{id}/release`, and each row's outcome is whatever that call
answers.

**Rules.**

- **RES-BULK-1.** A row is eligible by the same `canCancelAs` and `canReleaseAs` used
  by the single-row buttons, so an admin's rows of other users are eligible for both
  (issue #2164); ineligible rows are skipped with the reason `finished`, `not_active`,
  or `not_yours` (a regular user's row of another user), and a locked row (RES-CANCEL-9) with `sent` (`already
  sent`) whatever its status, and none of them is sent; the confirmation counts only the
  rows it will send, and its Confirm is disabled while that count is 0 (a row locked by
  another control while it is open). A row locked in the same task as the Confirm
  click, before the confirmation shows it, is not sent either, and the toast says
  `Nothing was sent: every selected reservation was already sent and the list has not
  been read again yet.` when no row is left to send. \
  Enforced in: `frontend/src/lib/reservationBulk.ts` (`partitionSelection`) \
  Pinned by: `frontend/src/test/lib/reservationBulk.test.ts` (`agrees with the single-row gates for every status, owner and caller kind`, `lets an admin cancel and release across owners (issue #2164)`, `still skips another user's rows as not yours for a regular user, for both actions`); `frontend/src/test/lib/reservationBulk.test.ts` (`skips a locked row as already sent, whatever its status or owner, and names it first (issue #1799)`); `frontend/src/test/removal/reservationLocks.test.tsx` (`a selected row that is locked is skipped as already sent, and the confirmation counts only what is sent`, `when every selected row is locked, the bulk action says so and sends nothing`); `frontend/src/test/removal/reservationLocks.test.tsx` (`a row locked while the confirmation is open leaves nothing eligible: Confirm is disabled and sends nothing`, `a row locked in the same task as the Confirm click: nothing is sent and the toast says why`)
- **RES-BULK-2.** The eligible calls run in parallel with `Promise.allSettled`; every
  fulfilled id leaves the selection and every rejected id stays, a refused one (a 4xx or
  a 503, RES-CANCEL-9) with its reason, any other as one with no usable answer
  (RES-BULK-5). A row
  the backend answers 200 or 204 for without acting (RES-CANCEL-3, RES-RELEASE-3)
  counts as a success. The rows sent are locked as RES-CANCEL-9 says; once the results
  are in, a refused row and a row with no usable answer are unlocked at once, so the
  action can be sent again, and a row the server took stays locked as RES-CANCEL-9 says
  for a success (issue #1799). \
  Enforced in: `frontend/src/api/reservations.ts` (`useBulkReservationAction`); `frontend/src/lib/reservationBulk.ts` (`applySettled`); `frontend/src/pages/ReservationsPage.tsx` (`runBulk`) \
  Pinned by: `frontend/src/test/lib/reservationBulk.test.ts` (`keeps a row refused with %s selected, with the server's reason (issue #1782)`, `keeps a row that got %s selected as unanswered, neither done nor refused (issue #1782)`, `keeps an id with no result and counts it as unanswered, never done`); `frontend/src/test/pages/ReservationsPage.test.tsx` (`keeps failed rows selected, reports the counts and reason, and invalidates once`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/reservationLocks.test.tsx` (`a row whose answer was lost is unlocked at once, so the bulk action is sent again`)
- **RES-BULK-3.** Select-all covers the current page only, and the selection clears when
  the page, sort, any filter, or the All toggle changes. \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`ReservationsPage`) \
  Pinned by: `frontend/src/test/pages/ReservationsPage.test.tsx` (`select-all takes the current page only and goes indeterminate on a partial selection`, `clears the selection when the page changes`, `clears the selection when the sort changes`); `frontend/src/test/pages/ReservationsPageFilters.test.tsx` (`clears the selection on a filter change`)
- **RES-BULK-4.** An admin can bulk-cancel another user's reservation through the real
  stack. \
  Enforced in: `frontend/src/lib/reservationBulk.ts` (`partitionSelection`) \
  Pinned by: `tests/e2e/test_reservations_bulk_playwright.py` (`test_admin_bulk_cancels_another_users_reservation`)
- **RES-BULK-5.** The summary says what may have happened (issue #1782): `Cancelled 3
  reservations` when every row was done, `Cancelled 2, failed 1: reason` when a row was
  refused (the reason only when every refusal shares it), and, for rows with no usable
  answer, `No usable answer came back for 1 reservation, so it may have been cancelled.
  Check the list before trying again.` (alone when nothing was done or refused), in a
  toast that stays until dismissed. The reservations are read again whatever the
  outcome, and the summary does not wait for that read (issue #1799). \
  Enforced in: `frontend/src/lib/reservationBulk.ts` (`summarizeOutcome`, `summarizeBulk`); `frontend/src/lib/removalOutcome.ts` (`bulkAnswerLostSentence`, `toastBulkOutcome`); `frontend/src/api/reservations.ts` (`useBulkReservationAction`) \
  Pinned by: `frontend/src/test/lib/reservationBulk.test.ts` (`says a row with no usable answer may have been acted on (issue #1782)`); `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/removal/refetchWait.test.tsx` (`a success settles, and leaves isPending, while the read it starts is still held`, `a failure reaches the caller while the read it starts is still held`)

**Out of scope.** There is no bulk endpoint, by decision (issue #843).

### 8.14 Event delivery

**What it does.** Every lifecycle change is announced on NATS so other services react;
the subjects and payloads are in section 6. No error from event delivery reaches a
caller.

**Surfaces.** The `outbox` table and the relay started in
`services/reservations/app/main.py`.

**Rules.**

- **RES-EVENT-1.** Every event is written to the outbox in the same database
  transaction as the state change it describes; none is published directly from request
  code. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`enqueue_event`); `services/reservations/app/tasks/expiration.py` (`enqueue_event`) \
  Pinned by: `services/reservations/tests/test_reservation_service_unit.py` (`test_create_reservation_exclusive_enqueues_created_event_in_txn`); `services/reservations/tests/test_expiry_reminder.py` (`test_reminder_stamp_and_event_commit_together`)
- **RES-EVENT-2.** `reservation.wiring_changed` exists if and only if the fork wiring
  ledger advanced: both are written in one commit. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`stage_wiring_changed`) \
  Pinned by: `services/reservations/tests/test_wiring_changed_staging.py` (`test_atomicity_neither_persists_on_failure_between_writes`)
- **RES-EVENT-3.** A heal or activation `wiring_changed` carries `released` and `built`
  as null, not empty lists. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_wiring_changed_payload`) \
  Pinned by: `services/reservations/tests/test_wiring_changed_staging.py` (`test_heal_staging_carries_null_delta`)
- **RES-EVENT-4.** NATS being unreachable at startup is logged and does not stop the
  service or its background tasks: the first connect is bounded
  (`operations-and-observability.md`, OPS-NATS-1) and its failure leaves the service
  running with no NATS connection. Events wait in the outbox, unpublished, until the
  service is restarted with the broker reachable; a connection that was established and
  then lost is recovered by the client's unlimited reconnect. \
  Enforced in: `services/reservations/app/main.py` (`lifespan`); `services/common/herd_common/jetstream.py` (`connect_nats`) \
  Pinned by: `services/reservations/tests/test_main_task_lifecycle.py` (`test_lifespan_starts_without_nats_using_the_real_client`, `test_lifespan_creates_and_cancels_expiration_and_purpose_classify_tasks`)
- **RES-EVENT-5.** The startup warning states what happens to events (issue #1337). A
  failed connect logs `NATS unavailable (<class>); events wait in the outbox until the
  service is restarted with the broker reachable`. A connect that succeeds while
  ensuring the `HERD_RESERVATIONS` stream fails (a create of a missing stream, or an
  update of one that exists, which execution may have created) keeps the connection,
  so the relay publishes: at once when the stream exists, and while it is missing the
  relay stops at the oldest unpublished row, whose failed publish leaves it in the
  outbox for the next tick, and every later row waits behind it
  (`operations-and-observability.md`, OPS-OUTBOX-4, OPS-OUTBOX-6, OPS-NATS-15; issue
  #1972). That case logs `JetStream stream HERD_RESERVATIONS could not be created or
  updated (<class>); the connection is kept; while the stream is missing, the outbox
  relay stops at the oldest unpublished event and retries it every tick, and every later
  event waits behind it`. Neither says events are skipped. Startup
  lines name the outcome and the exception class; the broker URL is not logged,
  and a successful connect logs `Connected to NATS`. \
  Enforced in: `services/reservations/app/main.py` (`lifespan`) \
  Pinned by: `services/reservations/tests/test_main_task_lifecycle.py` (`test_lifespan_starts_without_nats_using_the_real_client`, `test_lifespan_names_a_failed_stream_ensure_apart_from_a_failed_connect`)

**Out of scope.** The relay, deduplication headers, and consumer behavior are shared
infrastructure (`operations-and-observability.md`); what consumers do is in their own
areas.

### 8.15 Answers to other services

**What it does.** Other services ask reservations questions about bookings without a
user in the flow. The routes, callers, and answers are in section 7.

**Surfaces.** The `/internal` routes in section 7, all guarded by `X-Internal-Token`.

**Rules.**

- **RES-INTERNAL-1.** A wrong internal token answers 403; a missing header answers 422. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`internal_token_matches`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_every_internal_route_answers_422_without_the_token_header`, `test_every_internal_route_answers_403_to_a_wrong_token`, `test_internal_status_bad_token_rejected`, `test_internal_status_missing_token_rejected`, `test_internal_active_bad_token_rejected`, `test_internal_active_missing_token_rejected`, `test_active_users_requires_valid_internal_token`, `test_internal_by_topology_bad_token_rejected`, `test_internal_by_device_bad_token_rejected`); `services/reservations/tests/test_dynamic_gating.py` (`test_held_devices_refuses_a_wrong_internal_token`); `services/reservations/tests/test_dynamic_requests.py` (`test_callback_wrong_token_403_wording`, `test_callback_missing_token_rejected`)
- **RES-INTERNAL-2.** `is_active` is true only when the status is `ACTIVE` and now is
  within `[start_time, end_time]`. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_internal_status`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_status_active`, `test_internal_status_outside_window_is_not_active`, `test_internal_status_cancelled_is_not_active`)
- **RES-INTERNAL-3.** `owns_active` is true only when the user owns an `ACTIVE`
  reservation that contains the device and whose window contains now. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`owns_active_reservation_for_device`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_active_owner_with_device_returns_true`, `test_internal_active_non_owner_returns_false`, `test_internal_active_outside_window_returns_false`, `test_internal_active_cancelled_returns_false`, `test_internal_active_answers_only_from_the_users_reservation_holding_the_device`, `test_internal_active_is_true_only_for_an_active_reservation`, `test_internal_active_is_true_only_while_the_window_contains_now`)
- **RES-INTERNAL-4.** `active-users` lists, once each, the owners of `ACTIVE`
  reservations containing the device whose window contains now. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`list_active_reservation_users_for_device`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_active_users_dedupes_same_user_multiple_reservations`, `test_active_users_filters_by_time_window`, `test_active_users_filters_by_status`, `test_active_users_lists_only_the_owner_of_the_reservation_holding_the_device`, `test_active_users_lists_only_owners_of_active_reservations`, `test_active_users_lists_only_owners_whose_window_contains_now`)
- **RES-INTERNAL-5.** `by-topology` and `by-device` return every reservation that
  references the topology or contains the device, in every status and for every owner,
  without pagination. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`list_reservations_for_topology`, `list_reservations_for_device`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_by_topology_returns_matching_reservation`, `test_internal_by_device_returns_matching_reservation`, `test_internal_by_device_returns_only_the_reservation_holding_the_device`)
- **RES-INTERNAL-6.** The literal `active`, `active-users`, `held-devices`,
  `by-topology`, and `by-device` segments are never parsed as a reservation id. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_internal_status`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_active_no_collision_with_int_status_path`, `test_internal_status_no_collision_with_user_get`)
- **RES-INTERNAL-7.** `purpose_classification_pending` is true only when
  `purpose_classify_requested_at` is set, `purpose_suggestion` is null, and
  `purpose_classify_attempts` is below `PURPOSE_CLASSIFY_MAX_ATTEMPTS`: the same
  predicate the purpose sweep selects on, cap included (issue #1067). A capped row is
  therefore not pending; the admin backfill resets its attempts and makes it pending
  again, and the manual Classify now ignores the cap either way. The AI orchestrator's
  idle-conversation sweeper reads it to keep a transcript the classifier has yet to read
  (issue #1039, `ai-features.md` AI-CONV-13). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_internal_status`); `services/reservations/app/schemas/reservation.py` (`ReservationInternalStatus`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_status_reports_purpose_classification_pending`, `test_internal_status_pending_is_false_once_the_attempt_cap_is_reached`, `test_internal_status_pending_again_after_backfill_resets_a_capped_row`)

- **RES-INTERNAL-8.** `held-devices` lists, once each and sorted, every device of the
  user's `PENDING_PROVISION` and `ACTIVE` reservations (the statuses that hold devices),
  and nothing of a `PENDING` or terminal row or of another user's (issue #1030). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`list_devices_held_by_user`) \
  Pinned by: `services/reservations/tests/test_dynamic_gating.py` (`test_held_devices_lists_only_the_users_live_reservations`, `test_held_devices_lists_a_row_by_its_own_status_alone`, `test_held_devices_for_a_user_with_nothing_live_is_empty`, `test_held_devices_refuses_a_wrong_internal_token`)
- **RES-INTERNAL-9.** `POST /internal/names` takes 1 to 100 reservation ids and answers,
  for each that exists, whoever owns it and whatever its status, what names it, its
  `purpose` (one line of at most 120 characters, or null: `purpose_as_name`) and
  `owner_name`, and what decides who may read them, its `user_id` and `device_ids`
  (issue #2153). It filters by nobody's visibility: a caller shows a name only to the
  reservation's owner or where `may_see_reservation` allows it (RES-CAL-3 widened to
  one's own). An id with no reservation is left out. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`list_reservation_names`); `services/common/herd_common/reservation_names.py` (`ReservationName`, `ReservationNamesRequest`, `purpose_as_name`, `may_see_reservation`) \
  Pinned by: `services/reservations/tests/test_reservations.py` (`test_internal_names_answers_what_names_each_reservation_and_who_may_read_it`, `test_internal_names_refuses_no_ids_too_many_and_a_malformed_one`); `services/common/tests/test_reservation_names.py` (`test_a_purpose_as_a_name_is_one_bounded_line`, `test_who_may_read_a_reservations_name`, `test_the_request_is_bounded_and_typed`, `test_a_regular_user_reads_their_own_and_what_they_may_see`)

**Out of scope.** How each caller uses the answer is in that caller's area.

### 8.16 Failure wording for calls to other services

**What it does.** When reservations cannot get an answer it can use from inventory,
cabling, execution, auth, or the AI orchestrator, the error a user sees and the log
line an operator reads say which service and what kind of failure, in fixed words.
The 503 answers of RES-UPSTREAM-1 and RES-UPSTREAM-2, and the messages and `extra`
fields of the log lines of RES-UPSTREAM-2 to RES-UPSTREAM-4, hold none of what the
other service answered and none of the text of the error raised; what a traceback a
log line attaches can hold is RES-UPSTREAM-3.

**Surfaces.** The 503 answers of create, PATCH, and the fork and wiring routes
(section 9); the log lines of the background fork calls, the inventory status
updates, the utilization report's reads, the purpose classify sweep, and the
provision-result callback.

**Rules.**

- **RES-UPSTREAM-1.** A failed call to inventory, cabling, or execution on create,
  PATCH, or a fork or wiring route answers 503 with fixed text: `Failed to contact
  <service> service: <label>` for a call that raised, where the label is `HTTP
  <status>` for an error status raised by `raise_for_status` and the exception's class
  name otherwise; `<call> returned <status>` for an error status (`Cabling validation`,
  `Cabling fork-create`, `Cabling device set`); `Failed to reserve devices in inventory after retries`; or
  one of the fixed constants (the hypervisor check, the unusable answers of issue
  #1577, a missing internal token). The detail never holds the body the service
  answered or the exception's own text. The background fork create, archive, and
  prune raise the same messages (`Cabling fork-create returned <status>`, `Cabling
  fork-archive returned <status>`, `Cabling
  fork prune returned <status>`) for an
  error status, so the traceback their failure lines attach starts with that
  message. For a call that raised, the archive and the prune raise `Failed to
  contact cabling service: <label>`, whose traceback also holds the httpx exception
  it chains; the fork create calls httpx directly, so the traceback of its failure
  line is that httpx exception itself. Either way the httpx exception's text is the
  httpx or OS error text and, for a protocol error, includes one line of what the
  other side sent (RES-UPSTREAM-3). \
  Enforced in: `services/reservations/app/services/upstream_failure.py` (`UpstreamUnavailable`, `unreachable`, `answered`, `failure_label`); `services/reservations/app/services/reservation_service.py` (`_validate_dynamic_requests`, `_validate_topology_connectivity`, `_create_reservation_fork`, `_prune_removed_devices_from_fork`, `_cabling_fork_call`, `_execution_wiring_call`, `_lazy_create_reservation_fork`, `_archive_reservation_fork`, `create_reservation`, `update_reservation`, `INVENTORY_RESERVE_FAILED`, `HYPERVISOR_CHECK_UNAVAILABLE`) \
  Pinned by: `services/reservations/tests/test_upstream_failure_wording.py` (`test_unreachable_names_the_class_and_never_the_text`, `test_an_http_status_error_is_labelled_by_its_status`, `test_answered_names_the_call_and_the_status`, `test_create_names_the_class_when_inventory_cannot_be_reached`, `test_create_names_the_status_when_inventory_answers_an_error`, `test_create_names_only_the_status_of_a_failed_topology_validation`, `test_create_names_the_class_when_cabling_validation_cannot_be_reached`, `test_create_names_the_class_when_a_dynamic_template_cannot_be_read`, `test_a_create_whose_inventory_flip_fails_answers_fixed_wording`, `test_patch_names_the_class_when_inventory_cannot_be_reached`, `test_a_failed_lazy_fork_create_names_only_the_status`, `test_a_fork_route_without_an_internal_token_answers_fixed_wording`, `test_a_wiring_route_without_an_internal_token_answers_fixed_wording`, `test_a_failed_fork_create_logs_only_the_status`, `test_a_failed_fork_archive_logs_only_the_status`, `test_a_failed_fork_prune_logs_only_the_status`, `test_a_fork_call_that_cannot_reach_cabling_logs_only_the_class`, `test_a_fork_create_that_cannot_reach_cabling_logs_the_httpx_exception_itself`); `services/reservations/tests/test_fork_endpoints.py` (`test_a_refused_or_failed_lazy_create_answers_503_with_cablings_status`, `test_a_lazy_create_that_cannot_reach_cabling_answers_503`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_an_upstream_transport_error_is_503_failed_to_contact`)
- **RES-UPSTREAM-2.** A route that catches a `RuntimeError` (create, PATCH, and the
  fork and wiring routes) answers 503 with its message only when it is an
  `UpstreamUnavailable`, the type every message of RES-UPSTREAM-1 has
  (`UpstreamAnswerUnusable` is one). Any other `RuntimeError` answers `A service this
  request depends on is unavailable` and is logged at ERROR with `action`
  `unexpected_runtime_error`, `error_class` (its class name), and `error_location`
  (`<file>:<line>:<function>` of the innermost frame of its traceback, or `no
  traceback`), never its message or the traceback itself. \
  Enforced in: `services/reservations/app/services/upstream_failure.py` (`unavailable_detail`, `SERVICE_UNAVAILABLE`); `services/reservations/app/routers/reservations.py` (`create_new_reservation`, `update_reservation_by_id`, `get_reservation_fork`, `update_reservation_fork_canvas`, `save_reservation_fork`, `get_reservation_fork_version`, `restore_reservation_fork_version`, `get_reservation_wiring_status`, `retry_reservation_wiring`) \
  Pinned by: `services/reservations/tests/test_upstream_failure_wording.py` (`test_unavailable_detail_keeps_a_worded_failure_and_replaces_any_other`, `test_an_unworded_runtime_error_is_logged_by_its_innermost_frame`, `test_a_runtime_error_no_rule_words_answers_the_fixed_detail`); `services/reservations/tests/test_fork_and_wiring_routes.py` (`test_a_runtime_error_no_rule_words_answers_the_fixed_detail`)
- **RES-UPSTREAM-3.** A log line about a failed call names the status code, the
  exception's class name (or the label of RES-UPSTREAM-1), and ids only: a failed
  inventory device status update (`Failed to update device <id> status to <status>
  (<label>)`), cabling's refusal of a fork create (RES-FORK-2), the utilization
  report's inventory, auth, and execution reads (`(<label>)` for a call that raised,
  the class name for any other error of the group read, the status alone for an
  error status of the run count), and an orchestrator 403 that is not the feature-off
  marker (the detail's JSON type, never its text). Every such line that attaches a
  traceback takes its `exc_info` from `traceback_for`: no traceback when the error,
  or any exception it chains (its cause, its context, or a member of an exception
  group), is an `httpx.HTTPStatusError`, whose text is the status line the other
  service sent and the request URL; the line names that status as `HTTP <status>`
  instead. That covers the device status update, the device reads of a release and
  of the auto-expire (`... leaving its status as it is (<label>)`), the active-fork listing of
  the fork reconcile (`could not fetch active forks from cabling (<label>)`), and the
  cycle lines of the expiration and purpose classify loops (`... cycle failed
  (<label>)`). Any other error keeps its traceback, which holds the exception's text:
  for a transport error that is the httpx or OS error text, and for a protocol error
  (`httpx.RemoteProtocolError`) it includes one line of what the other side sent,
  such as a status line or header that could not be parsed. \
  Enforced in: `services/reservations/app/services/upstream_failure.py` (`traceback_for`); `services/reservations/app/services/reservation_service.py` (`_update_device_statuses`, `_create_reservation_fork_best_effort`, `ForkMembershipRefused`, `_release_exclusive_devices_best_effort`, `_hold_added_devices_after_edit`); `services/reservations/app/tasks/expiration.py` (`_run_expiration_cycle`, `_run_fork_archive_reconcile`, `expiration_loop`, `purpose_classify_loop`); `services/reservations/app/services/reporting_service.py` (`fetch_fleet_devices`, `fetch_user_groups_map`, `fetch_execution_run_count`); `services/reservations/app/services/purpose_service.py` (`classify_purpose_one`) \
  Pinned by: `services/reservations/tests/test_upstream_failure_wording.py` (`test_a_create_whose_inventory_flip_fails_answers_fixed_wording`, `test_a_definitive_fork_refusal_logs_the_status_and_device_ids_only`, `test_the_fleet_read_logs_only_the_class`, `test_the_group_read_logs_only_the_class`, `test_the_run_count_read_logs_only_the_class_or_status`, `test_traceback_for_withholds_the_traceback_of_an_error_status_anywhere_in_the_chain`, `test_traceback_for_keeps_the_traceback_of_any_other_error`, `test_traceback_for_ends_on_a_chain_that_loops`, `test_a_release_whose_device_read_and_status_update_fail_logs_no_error_status_text`, `test_a_failed_hold_of_added_devices_logs_no_error_status_text`, `test_an_auto_expire_whose_device_read_fails_logs_no_error_status_text`, `test_a_failed_active_fork_listing_logs_only_the_status`, `test_a_loop_cycle_that_raises_an_error_status_logs_only_its_label`); `services/reservations/tests/test_coverage_gaps.py` (`test_expiration_loop_runs_every_step_and_a_failing_step_skips_none`); `services/reservations/tests/test_reservation_service_unit.py` (`test_fork_best_effort_port_claim_409_is_not_retried_and_left_for_the_sweep`, `test_create_reservation_fork_raises_membership_refused_on_any_409`); `services/reservations/tests/test_purpose_classify_reconcile.py` (`test_reconcile_403_bad_token_is_not_feature_off`)
- **RES-UPSTREAM-4.** A failed provision result is logged at ERROR with `action`
  `reservation_provision_result_failed` and `error_class`: the class name when the
  callback's `error` is exactly execution's form `provisioning failed: <ClassName>`,
  else null (the message then reads `no class name reported`). No other text of
  `error` is logged or stored. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`apply_provision_result`, `_provision_error_class`, `_PROVISION_ERROR_FORM`) \
  Pinned by: `services/reservations/tests/test_upstream_failure_wording.py` (`test_a_failed_provision_result_logs_only_a_class_name`)

**Out of scope.** What a relayed 4xx or 5xx detail of a fork or wiring route holds is
RES-FORK-10 and RES-FORK-18; validation messages built from inventory or cabling data
(device and template names, topology edge and route reasons) are the create rules of
sections 8.1, 8.3, and 8.4. The traceback a log line keeps for a transport or
protocol error holds that error's text, by decision (RES-UPSTREAM-3); the request
line httpx logs itself is configured by `herd_common.logging.setup_logging`, not
worded here.

### 8.17 Declared long-running test

**What it does.** HERD records only what is done through HERD, so a reservation
running a week-long soak, a traffic run, or a reboot loop driven from outside looks
the same as one nobody uses. The holder of a pending or active reservation can declare
that it is running a long unattended test, with an optional short note, change the
note, and clear the declaration. Everyone who can read the reservation sees it, and
the reservations list marks it. The declaration changes nothing about the reservation's
window, its device holds, its expiry, or the sweep.

**Surfaces.** User interface `frontend/src/components/reservations/LongRunningSection.tsx`
on the Details tab of `frontend/src/components/reservations/ReservationDetailModal.tsx`,
and the status cell of `frontend/src/pages/ReservationsPage.tsx`; routes
`PUT /{id}/long-running` (body `LongRunningDeclaration`) and `DELETE /{id}/long-running`
(section 5); columns `long_running_declared_at` and `long_running_note` (section 3,
migration 0022). No event (section 6).

**Rules.**

- **RES-LONGRUN-1.** Only the owner may declare or clear, in every role; anyone else,
  an admin or superadmin who does not own the reservation included, gets 404
  `Reservation not found`, the answer an unknown id gets, whatever the reservation's
  status, and nothing is written. By decision (issue #1943: the holder sets and clears;
  an admin who thinks a declaration is stale talks to the holder). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_write_long_running`); `services/reservations/app/routers/reservations.py` (`declare_reservation_long_running`, `clear_reservation_long_running`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_anyone_but_the_owner_gets_404_and_changes_nothing`, `test_a_non_owner_learns_nothing_of_the_status`, `test_the_owner_writes_only_their_named_reservation`); `tests/integration/test_reservation_long_running.py` (`test_an_admin_who_does_not_own_it_gets_404_and_changes_nothing`)
- **RES-LONGRUN-2.** Both routes write only while the owner's reservation is `PENDING`
  or `ACTIVE` (`LONG_RUNNING_STATUSES`, the two statuses a PATCH edits); in any other
  status they answer 409 `Only a pending or active reservation can declare a
  long-running test` and write nothing. The status is the one the write itself finds
  (RES-LONGRUN-4), so a reservation that left those statuses after the caller last saw
  it is refused. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`LONG_RUNNING_STATUSES`, `LONG_RUNNING_STATUS_REFUSAL`, `LongRunningStatusRefused`, `_write_long_running`); `services/reservations/app/routers/reservations.py` (`declare_reservation_long_running`, `clear_reservation_long_running`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_every_status_is_classified`, `test_set_is_allowed_only_on_a_pending_or_active_reservation`, `test_clear_is_allowed_only_on_a_pending_or_active_reservation`, `test_a_row_that_left_the_status_before_the_write_is_refused_and_unchanged`); `tests/integration/test_reservation_long_running.py` (`test_a_finished_reservation_is_refused_with_409`)
- **RES-LONGRUN-3.** A declaration sets `long_running_declared_at` to the request's
  clock when it is null and keeps its time when it is already set, and always replaces
  the note: a note that is null, absent, empty, or whitespace only (nothing is left
  once `str.strip` has run) is stored as null, any other note exactly as given, never
  trimmed. The note is at most 200 characters (`LONG_RUNNING_NOTE_MAX_LENGTH`, the
  column's width): one more is the 422 `string_too_long` item, and a note holding a NUL
  is the 422 `text_holds_nul` item (`column_text`, CONVENTIONS "Shared helpers"); either
  refusal writes nothing. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`LongRunningDeclaration`); `services/reservations/app/services/reservation_service.py` (`declare_long_running`, `stored_long_running_note`); `services/reservations/app/models/reservation.py` (`LONG_RUNNING_NOTE_MAX_LENGTH`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_a_first_set_stamps_the_request_clock`, `test_a_second_set_keeps_the_first_time_and_replaces_the_note`, `test_a_set_without_a_note_clears_only_the_note`, `test_an_empty_or_whitespace_note_is_stored_as_null`, `test_a_note_is_stored_exactly_as_given`, `test_a_note_of_201_characters_is_a_422_and_writes_nothing`, `test_a_nul_in_the_note_is_a_422_and_writes_nothing`, `test_stored_long_running_note`); `services/reservations/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`); `tests/integration/test_reservation_long_running.py` (`test_declare_read_back_redeclare_clear_read_back`)
- **RES-LONGRUN-4.** Each write is ONE conditional `UPDATE ... WHERE id = :id AND
  user_id = :caller AND status IN ('PENDING', 'ACTIVE')` that sets the two columns and
  leaves every other column as it was, `updated_at` included; never a read followed by
  an ORM set, and not a status write, so it does not go through
  `_claim_status_transition`. A release, cancel, or auto-complete that commits first
  leaves it matching nothing (the 409 of RES-LONGRUN-2, nothing written); a release or
  a PATCH that waits behind it keeps what it writes, and the declaration keeps what it
  wrote. When it matches no row, one read decides the 404 (no such row, or not the
  caller's) or the 409; a read that finds the caller's row back in `PENDING` or
  `ACTIVE` (the sweep's activation takes a `PENDING` row through `PENDING_PROVISION`)
  runs the UPDATE again, three attempts in all, and then answers the 409. The answer is
  the row as this write left it, read in the write's own transaction. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_write_long_running`, `_commit_long_running`, `_LONG_RUNNING_WRITE_ATTEMPTS`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_the_write_is_a_conditional_update_on_id_owner_and_status`, `test_a_set_and_a_clear_write_no_other_column`, `test_a_row_passing_through_provisioning_is_written_on_the_next_attempt`, `test_a_row_that_never_settles_is_refused_after_the_attempts`); `services/reservations/tests/test_reservation_status_cas_live_pg.py` (`test_a_declaration_waiting_on_a_release_answers_409_and_writes_nothing`, `test_a_release_waiting_on_a_declaration_keeps_it`, `test_a_declaration_and_a_patch_in_either_order_keep_both`, `test_a_release_and_a_declaration_released_together_never_leave_a_late_declaration`)
- **RES-LONGRUN-5.** A clear sets both columns to null; on a reservation with nothing
  declared it answers 200 and changes nothing. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`clear_long_running`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_clear_is_allowed_only_on_a_pending_or_active_reservation`, `test_clear_on_an_undeclared_reservation_answers_200_and_changes_nothing`)
- **RES-LONGRUN-6.** `ReservationResponse` carries `long_running_declared_at` and
  `long_running_note`, both null when nothing is declared, on every route that answers
  a reservation: the detail, both lists, the calendar, a create, a PATCH, a release, the
  category PATCH, an accept or dismiss on the purpose review, and the two long-running
  routes. So anyone who can read the reservation reads the declaration, as with
  `purpose` (a non-admin who can see every device of another user's reservation sees
  it on the calendar, RES-CAL-1). Neither write stages an event. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationResponse`); `services/reservations/app/services/reservation_service.py` (`_commit_long_running`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_every_reservation_answer_carries_the_declaration`, `test_the_purpose_review_answers_carry_the_declaration`, `test_a_create_answers_the_declaration_as_not_declared`, `test_neither_write_stages_an_event`)
- **RES-LONGRUN-7.** On the detail modal's Details tab, anyone who opens a declared
  reservation sees `Long-running test declared <local time>` and the note, rendered as
  text, never as markup; the owner of a `PENDING` or `ACTIVE` reservation also gets a
  Note field (at most 200 characters), Save (an empty field sends a null note), and,
  while it is declared, Clear, both disabled while either request is out; anyone else
  sees nothing of an undeclared one. Each answer is shown at once, before the reads it
  starts land. An error on Save toasts the server's text through `errorDetail` (else
  `Failed to save the long-running test`); an error on Clear goes through
  `toastWriteFailure` (a refusal shows the server's text, else `Failed to clear the
  long-running test`; no usable answer says it may have been cleared). The
  Reservations list shows a `Long-running test` badge in the Activity cell, beside the
  activity figure, of every declared row (RES-ACTIVITY-12). \
  Enforced in: `frontend/src/components/reservations/LongRunningSection.tsx` (`LongRunningSection`); `frontend/src/lib/reservationStatus.ts` (`canDeclareLongRunningAs`); `frontend/src/lib/longRunning.ts` (`longRunningDeclaredText`, `LONG_RUNNING_NOTE_MAX_LENGTH`); `frontend/src/api/reservations.ts` (`useDeclareLongRunning`, `useClearLongRunning`, `LONG_RUNNING_CLEAR_ANSWER_LOST_TEXT`); `frontend/src/pages/ReservationsPage.tsx` (`ReservationRow`) \
  Pinned by: `frontend/src/test/components/LongRunningSection.test.tsx` (`the owner of an ACTIVE reservation declares one with a note, and the modal shows it`, `an empty note declares with a null note`, `the declared time is shown in local time, and the field starts from the stored note`, `the owner clears a declaration, and the modal shows it undeclared with no Clear`, `a %s's answer is shown at once, while the reads it starts are still out`, `for its owner, a %s reservation offers the control: %s`, `every reservation status is classified`, `a %s who does not own it sees a declaration and its note but no control`, `someone who does not own an undeclared reservation sees nothing of it`, `the note is text, never markup`, `a refused save toasts the server's text and changes nothing shown`, `a failed save with no text toasts the fallback`, `Save and Clear are disabled while a request is out, so a second click sends nothing`); `frontend/src/test/lib/reservationStatus.test.ts` (`canDeclareLongRunningAs`); `frontend/src/test/pages/ReservationsPage.test.tsx` (`marks a declared long-running test beside the activity figure, in that row only (issues #1943, #1946)`); `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `tests/e2e/test_reservation_long_running_playwright.py` (`test_the_owner_declares_and_clears_a_long_running_test`)
- **RES-LONGRUN-8.** The note is never logged: each write logs one line,
  `reservation_long_running_declared` or `reservation_long_running_cleared`, with the
  reservation and user ids only. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_commit_long_running`) \
  Pinned by: `services/reservations/tests/test_long_running.py` (`test_the_note_is_never_logged`)

**Out of scope.** Any activity figure the declaration is meant to sit beside; an
effect on holds, expiry, extensions, or the sweep; approval, expiry, or a limit on how
long a declaration may stay. The v1 facade's reservation view
(`integration.md`) and the AI assistant's reservation seed (`ai-features.md`) name
their fields one by one and carry neither column. A declaration left on a reservation
that then ends stays as the record of it.

### 8.18 Availability over a window

**What it does.** Anyone signed in can ask, before booking, whether a set of devices
is free over a time window, and when each busy one is free again. The answer is the
time-conflict verdict a booking of that window would get: a device answered busy is one
a booking's time-conflict check would refuse (RES-CONFLICT-7). It is not a booking's
only check: a start-now booking of a device that is not `AVAILABLE` is refused before
it (RES-CREATE-11), so a free answer does not promise the booking succeeds. An admin
also sees which reservations hold each busy span; nobody else does.

**Surfaces.** Route `POST /availability` (body `AvailabilityRequest`, answer
`AvailabilityResponse` for a non-admin and `AvailabilityResponseWithHolders` for an
admin). User interface: the create dialog
(`frontend/src/components/reservations/CreateReservationModal.tsx`), the Edit devices
dialog (`frontend/src/components/reservations/EditDevicesModal.tsx`), the end-time edit
(`frontend/src/components/reservations/ReservationStatusTab.tsx`), and the AI commit
dialog (`frontend/src/components/topology-editor/AICommitDialog.tsx`), through
`useAvailability` in `frontend/src/api/reservations.ts` (RES-AVAIL-8). The calendar shows
booked reservations and books nothing, so it does not ask. The ai-orchestrator asks it
with the caller's token when an AI generation is given a window (`ai-features.md`,
AI-GEN-18 and AI-RESOLVE-16).

**Rules.**

- **RES-AVAIL-1.** The body names 1 to 200 `device_ids` (create's bound), deduped in
  order, a `start_time` and an `end_time`, each taken as the UTC instant it names (a
  value with no offset as UTC, as RES-CREATE-20), with the end after the start
  (`end_time must be after start_time`), and an optional `exclude_reservation_id`. The
  window is at most `RESERVATION_MAX_DURATION_SECONDS` long, judged by create's
  `check_max_duration` with create's sentence (`reservation duration exceeds the
  maximum of <N>s`): exactly the cap passes, one microsecond more fails, and a cap of 0
  bounds nothing. The cap bounds the cost of the read behind the answer, which reaches
  that far past each side of the window (RES-CONFLICT-7). It does not bound every
  window a booking is judged over: a PATCH that adds a device judges the reservation's
  whole remaining window and does not check the cap (RES-PATCH-9), so a reservation
  booked under a larger cap is judged over a longer window than this route answers
  for, and a client previewing such a device-add gets this 422 where the PATCH itself
  would be answered. A body that breaks any of
  these is a 422 validation list before any lookup. Neither time is bounded against
  now. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`AvailabilityRequest`, `request_utc_instant`, `check_max_duration`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_a_malformed_request_is_422_before_any_lookup`, `test_a_window_longer_than_the_duration_cap_is_422_with_creates_sentence`, `test_a_window_of_exactly_the_cap_is_answered`, `test_with_the_cap_disabled_any_window_is_answered_and_never_flagged`, `test_two_hundred_devices_is_the_bound_and_is_accepted`, `test_times_are_answered_as_utc_instants_whatever_offset_was_sent`, `test_a_repeated_device_id_is_answered_once`)
- **RES-AVAIL-2.** The answer is `{start_time, end_time, devices}`, the window in UTC
  and one entry per distinct device in request order: `device_id`, `exclusive`, `free`,
  `free_at`, `free_at_is_lower_bound`, `busy`. `busy` is the device's holding windows
  (reservations in RES-CONFLICT-1's statuses, `exclude_reservation_id` left out) read
  over RES-CONFLICT-7's span and joined into runs, overlapping or back-to-back windows
  joining since windows are half-open, keeping each run that meets the requested
  window, unclipped by it, in time order; a run reaches through back-to-back bookings on
  either side of the window as far as the span, and is exact inside it
  (RES-CONFLICT-7). `free` is true exactly when `busy` is empty, and `free_at` is then
  null; otherwise it is the end of the last run, which may be after `end_time`, and from
  `free_at` to `end_time`, when it is earlier, no holding window exists.
  `free_at_is_lower_bound` is true exactly when that last run reaches the span's end
  (`free_at` at or after `end_time + H`); the run may or may not go on past what was
  read, so the device may stay held after `free_at`. When the flag is false, `free_at`
  is exact. When the span has no end (the cap at 0 or too large for a timedelta, or
  `end_time + H` past the datetime range) there is no edge to reach and the flag is
  always false; it is false for a free device too. Every time is UTC. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_availability`); `services/reservations/app/services/reservation_service.py` (`device_holds`, `held_runs`, `DeviceHolds`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_a_non_admin_answer_carries_no_holder_field`, `test_a_run_reaches_past_the_window_and_free_at_says_when_it_ends`, `test_a_gap_inside_the_window_gives_two_runs_and_free_at_is_the_last_end`, `test_a_run_that_reaches_the_reads_edge_is_flagged_in_the_answer_and_the_409`, `test_a_creates_409_flags_free_at_by_the_last_run_alone`, `test_with_the_cap_disabled_any_window_is_answered_and_never_flagged`); `services/reservations/tests/test_availability_runs.py` (`test_held_runs_case_by_case`, `test_the_helper_equals_a_brute_force_reading_of_the_ledger`, `test_free_at_is_a_lower_bound_exactly_when_the_last_run_reaches_the_edge`)
- **RES-AVAIL-3.** Which devices are exclusive, and each instance device's
  dynamic-request id (RES-CONFLICT-9), are read as RES-PATCH-4 reads them, by the same
  helper: from inventory's device batch with the caller's token (`exclusive`, true when
  the key is absent, as on create), and for a device that answer leaves out from the
  internal per-device read. A non-exclusive device is always free with no runs
  (RES-CONFLICT-3). A device neither read answers, an id no device has included, is
  judged exclusive with no request id known, and changes nothing about the others; when
  the batch itself fails every requested device is. A non-admin gets here only with
  devices they can see (RES-AVAIL-4). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`judged_devices_or_all_exclusive`); `services/reservations/app/routers/reservations.py` (`get_availability`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_every_device_is_judged_exclusive_when_inventory_cannot_say`, `test_a_device_missing_from_inventorys_answer_is_judged_exclusive_alone`, `test_a_non_exclusive_device_is_free_whatever_holds_it`, `test_inventory_is_asked_with_the_callers_token`, `test_the_answer_equals_a_creates_verdict_when_inventory_cannot_say`)
- **RES-AVAIL-4.** For a non-admin, visibility is read through
  `_fetch_visible_device_ids_strict` with the caller's JWT before any other lookup. An id
  not in its answer, whether that device is outside their visibility or no device has
  it, refuses the whole request with 403 `You do not have access to one or more requested
  devices`, so the two are answered alike. A lookup that cannot be answered is 503
  `Could not verify device visibility; availability was not checked. Retry the request.`
  with no device facts. An admin or a superadmin is never filtered and never triggers the
  lookup. The route fails closed, like the calendar (RES-CAL-3) and unlike create's
  lenient pre-check (RES-CREATE-8), because its answer reports other people's bookings. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_availability`, `_fetch_visible_device_ids_strict`, `AVAILABILITY_VISIBILITY_UNAVAILABLE`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_an_invisible_device_is_refused_like_a_device_that_does_not_exist`, `test_an_unanswerable_visibility_lookup_is_503_with_no_facts`, `test_the_lookup_is_made_for_the_caller_with_their_token`, `test_an_admin_is_never_filtered_and_never_asks_for_visibility`)
- **RES-AVAIL-5.** An admin's runs carry `reservation_ids`, the holding reservations in
  the order their windows start. A non-admin's answer has no such key and names no
  reservation id, user, owner name, or purpose for any run, also where the calendar
  would show that reservation to them (RES-CAL-1, RES-CAL-3); the two shapes are separate
  response models, so a holder field cannot be filled in a non-admin's answer. The
  window-conflict 409 names no holder for anyone (RES-CONFLICT-6). This is the default
  of issue #1939 (its open question 1, the owner's call). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_availability`); `services/reservations/app/schemas/reservation.py` (`AvailabilityResponse`, `AvailabilityResponseWithHolders`, `BusyRun`, `BusyRunWithHolders`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_a_non_admin_answer_carries_no_holder_field`, `test_an_admin_answer_names_the_holding_reservations`, `test_a_free_device_answers_no_holder_field_for_an_admin_either`)
- **RES-AVAIL-6.** An `exclude_reservation_id` must name a reservation the caller owns,
  or any reservation for an admin; any other, someone else's or an id no reservation
  has, is 404 `Reservation not found`, the same for both, so the parameter cannot probe
  other people's bookings. It is checked after the visibility check of RES-AVAIL-4. The
  excluded reservation's windows do not count, whatever its status, the way the PATCH
  paths exclude the edited reservation (RES-PATCH-4, RES-PATCH-9). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_availability`, `_load_owned_or_admin`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_an_exclude_id_must_be_the_callers_own_reservation`, `test_an_admin_may_exclude_anyones_reservation`, `test_visibility_is_judged_before_the_exclude_id`, `test_the_answer_equals_a_patch_adds_verdict`, `test_the_answer_equals_a_patch_extensions_verdict`)
- **RES-AVAIL-7.** The route only reads: it takes no lock, writes nothing, and answers
  from committed rows, so a booking still being created is not seen until it commits.
  Its two statements (RES-CONFLICT-7) can each see a different set of commits: a
  device the first names busy whose holding window is gone by the second is answered
  free.
  The answer is advice; a create remains the judge and refuses a booking that lost a
  race with RES-CONFLICT-6's body. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_availability`); `services/reservations/app/services/reservation_service.py` (`device_holds`, `_overlapping_device_ids`, `_holding_windows`) \
  Pinned by: `services/reservations/tests/test_availability_routes.py` (`test_the_answer_reads_without_writing`, `test_a_device_named_busy_but_gone_by_the_span_read_is_answered_free`); `services/reservations/tests/test_availability_live_pg.py` (`test_a_booking_holding_its_lock_is_judged_once_it_commits`)

- **RES-AVAIL-8.** The user interface asks before a booking or an edit is saved, and
  only as advice. The create dialog asks for its devices over the typed window once both
  times are set and the end is after the start; the Edit devices dialog asks for the
  candidates on its page and the devices added so far that the reservation does not hold,
  over `[max(now, start), end)` (the window RES-PATCH-9 judges) with
  `exclude_reservation_id` set to the reservation, and asks nothing once that window is
  empty (the end, read to the millisecond, not after its start). Its `now` is read when
  the dialog opens and again one millisecond after the clock passes the earliest
  `free_at` of a busy answer that lies before the end (`nextAvailabilityRecheck`; issue
  #1970), since from `free_at` to the end no holding window exists (RES-AVAIL-2): the
  window then starts at the new `now` and is asked about anew, so a device whose other
  booking ends while the dialog is open becomes addable without a reopen, as the save,
  judged from the server's clock, would accept it. A wait longer than `setTimeout` keeps
  (`MAX_TIMER_DELAY_MS`) is taken in parts. The end-time edit asks for the booked devices
  over `[old end, new end)` (RES-PATCH-4) with the reservation excluded, and only for a
  later end. Every bound these two take from the reservation (its start, its end) is sent
  as the server stored it, never through a `Date`, so a stored time with microseconds is
  not sent a fraction early; the Edit devices start is the stored one while it is not
  before `now` to the millisecond, and `now` otherwise;
  the AI commit dialog asks for the proposed devices over its window while it is open. A
  set larger than 200 distinct ids is asked in requests of 200, and every request must
  answer: one that fails fails the whole check, so part of an answer is never shown as
  the whole. A check is bounded on the client (issue #1971): one that has not answered
  within `AVAILABILITY_TIMEOUT_MS` (15 s, the refresh and login bound) aborts every
  request of it and fails as no answer, a 401 waiting on the token refresh included. A
  check is aborted as soon as its query loses its last observer. In Edit devices that is
  at once when the dialog asks about another device set. In the create dialog, the
  end-time edit, and the AI commit dialog, which wait for `AVAILABILITY_SETTLE_MS`
  below, a check for a window the user has moved on from, or that is followed by
  nothing to ask (a window left incomplete, a refused create, an end-time edit left
  with Cancel), keeps running through the pause and is aborted when the pause ends. A
  closed dialog's check is aborted at once: the Topology page's create dialog, Edit
  devices, and the reservation dialog that holds the end-time edit unmount it, and the
  Reservations page's create dialog and the AI commit dialog, which stay mounted while
  closed, remount it on their `open` key with nothing to ask. A busy device is shown with the `Busy` badge and
  `free from <time>` (`at the earliest` appended when `free_at_is_lower_bound` is true),
  the time in the viewer's zone, and no holder, whatever the caller's role, in the text
  or in any attribute; the Edit devices dialog shows a busy candidate as a plain row with
  no Add control, exposed as a disabled button out of the Tab order whose name is the
  device's name, `busy in this window`, and its free time, and marks a busy device added
  before the answer came in its selected list. A free answer is shown as "not booked in
  this window" (`The device is not booked in this window.` for one device, `None of the
  <N> devices is booked in this window.` for more), not as bookable, since a start-now
  booking is also refused for a device that is not `AVAILABLE` (RES-CREATE-11). In the
  create dialog, the end-time edit, and the AI commit dialog, the checking line, the free
  answer, and the busy list take turns inside one `role="status"` region, so the answer
  is announced whichever it is; while a new window or device set is asked about, the
  previous answer is not shown there (the checking line is), and in Edit devices it stays
  on the rows, so a candidate still busy gains no Add control meanwhile. In those three
  dialogs a changed window is asked about only once it has stayed unchanged for
  `AVAILABILITY_SETTLE_MS` (300 ms, the list pages' search pause; issue #1968), so a
  year typed digit by digit asks once, for the year typed, and never about the years a
  digit passed through; until then the checking line is shown, never the previous
  window's answer or failure. The window the check mounts with is asked about at once:
  the create and AI commit dialogs key it on being open, so a dialog that opens with a
  complete window asks with no pause. The create dialog keeps the check mounted, asking
  nothing, while a refused create's list is shown, so a window typed after a refusal
  waits for the pause too. Edit devices has no typed window and asks for each candidate
  page as it arrives. A failed check
  (any answer of the route's 403, 404, 422, or 503, no answer, an answer of the wrong
  shape, one without the window's `start_time` and `end_time`, or one that does not hold
  exactly one entry per device asked about) is shown as `Could not check availability
  for this window.` with its reason through `loadFailureDetail`, the sentence `You can
  still save; the server checks the devices when you do.`, and Retry; it never disables
  Save, Create, or Commit, and marks no device. A failed check is not retried
  automatically (`retry: false`); the query's ordinary refetch on window focus after its
  stale time, or an invalidation of the `["reservations"]` queries by a reservation
  change, asks again. \
  Enforced in: `frontend/src/lib/availability.ts` (`createAvailabilityRequest`, `editDevicesAvailabilityRequest`, `extensionAvailabilityRequest`, `nextAvailabilityRecheck`, `MAX_TIMER_DELAY_MS`); `frontend/src/api/reservations.ts` (`useAvailability`, `fetchAvailability`, `isAvailabilityResponse`, `AVAILABILITY_MAX_DEVICES`, `answersEachAskedDevice`, `AVAILABILITY_TIMEOUT_MS`); `frontend/src/api/client.ts` (`withClientTimeout`); `frontend/src/components/reservations/WindowAvailability.tsx` (`WindowAvailability`, `BusyDeviceList`, `AvailabilityCheckFailed`, `AVAILABILITY_SAVE_STILL_CHECKED`); `frontend/src/hooks/useSettledAvailabilityRequest.ts` (`useSettledAvailabilityRequest`, `AVAILABILITY_SETTLE_MS`); `frontend/src/components/reservations/EditDevicesModal.tsx` (`busyAnswer`, `busyRowLabel`, `nextAvailabilityRecheck`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`createAvailabilityRequest`); `frontend/src/components/reservations/ReservationStatusTab.tsx` (`extensionAvailabilityRequest`); `frontend/src/components/topology-editor/AICommitDialog.tsx` (`createAvailabilityRequest`) \
  Pinned by: `frontend/src/test/lib/windowConflict.test.ts` (`create: the devices over the typed window, once both times make one`, `edit devices: the devices not held, sorted and deduped, from the later of now and the start, own booking excluded`, `edit devices: nothing to ask with only held devices, or once the end has passed`, `end-time edit: the booked devices over [old end, new end), own booking excluded`, `end-time edit: nothing to ask for an end not later than the stored one, or unreadable`, `says the exact time, or that it is the earliest when the server says it is a lower bound`, `edit devices: a stored start and end with microseconds are sent exactly as stored`, `edit devices: nothing to ask when a stored time cannot be read`, `end-time edit: the stored end is the window's start exactly as stored, microseconds included`, `recheck: one millisecond past the earliest free time still ahead of now and before the end`, `recheck: a free time with microseconds is followed from the millisecond after it`, `recheck: the boundary at now on both sides`, `recheck: a free time at or after the end, a lower bound, or no busy device follows nothing`, `recheck: the timer bound is the longest delay setTimeout keeps`); `frontend/src/test/api/reservations.test.tsx` (`fetchAvailability and useAvailability (issue #1939)`, `asks in requests of at most 200 ids and answers every device in request order`, `useAvailability does not retry a refusal`, `isAvailabilityResponse accepts an admin's answer without reading its holder ids`, `fails the read for an answer with %s`, `fails the read for an answer that %s`, `asks about each device once when the question names one twice`, `fails the whole read when one of its requests fails, never showing part of the answer as the whole`); `frontend/src/test/api/availabilityTimeout.test.tsx` (`bounds the check at 15 seconds, the refresh, login, and canvas batch bound`, `a check that never answers is aborted at the bound and fails as a request that got no answer`, `aborts every request of a read past 200 devices together at the bound`, `a check that answers just before the bound is read as usual and is not aborted`, `a check whose 401 waits on a token refresh that never answers still fails at the bound`, `a check whose caller's signal fires is aborted at once, before the bound`, `useAvailability aborts the request of a window it no longer asks about`, `fires at the bound, or when the caller's signal fires, and lets the caller's signal go after`); `frontend/src/test/components/EditDevicesModal.test.tsx` (`EditDevicesModal availability over the reservation's window (issue #1939)`, `asks over [start, end) for the candidates the reservation does not hold, excluding itself`, `on an ACTIVE reservation asks from now, not from its start`, `asks nothing once the reservation's end has passed`, `a busy candidate shows Busy and when it is free, and has no Add control`, `says the time is the earliest when the server says the device may stay held past it`, `a device added before the answer came is marked busy in the selected list, and Save stays enabled`, `Retry asks again and shows the answer once it comes`, `names a busy candidate's row for the device, that it is busy, and when it is free`, `puts no holder of an admin's answer anywhere in the markup`, `keeps asking about a device added under an earlier search after it leaves the page`, `while a new search's devices are checked, a candidate still busy keeps no Add control`, `a device whose other booking ends while the dialog is open becomes addable once the clock passes that end`, `a timer that fires before the clock reaches the free time waits for the rest of it`, `the wait for a free time runs from the clock when the answer arrives, not from the window's start`, `a free time further ahead than setTimeout can wait asks nothing again early`, `a booking that ends exactly at a stored start with microseconds reads free`); `frontend/src/test/components/CreateReservationModal.test.tsx` (`asks nothing until both times make a window, then asks for the selected devices over it`, `asks nothing for a dialog with no device (dynamic instances only)`, `lists each busy device by name with when it is free, never who holds it`, `puts the busy list in the status region that said it was checking`, `shows no busy list from the previous window while the next window is checked`, `an answer that leaves a selected device out is a failed check, never not booked`, `a failed check says so and Create still posts`, `a check that never answers says it is checking until the bound, then that it failed, and Retry asks again`, `typing a start year digit by digit within the pause asks once, for the year typed, and shows no failed check`, `hides a failed check of the previous window while the next window settles`, `a dialog reopened with a complete window shows its check without the pause`, `a window typed after a refused create waits for the pause like any other change`); `frontend/src/test/hooks/useSettledAvailabilityRequest.test.tsx` (`waits 300 ms, the list pages' search pause`, `asks about the window it mounts with at once`, `asks about a changed window only once it has stayed unchanged for the pause, and says it is pending until then`, `restarts the pause on each change inside it, so only the last window is asked about`, `does not restart the pause for an equal window rebuilt as a new object`, `is not pending once the window is back to the one already asked about`, `lets go of the asked window after the pause once there is nothing to ask, and is never pending for nothing`, `waits the pause for a window that follows nothing to ask, mounted with nothing`); `frontend/src/test/components/ReservationStatusTab.test.tsx` (`asks over [old end, new end) for the booked devices and lists the busy one`, `asks about a typed end once it has settled, never about the value a digit passed through`); `frontend/src/test/components/AICommitDialog.test.tsx` (`asks for the proposed devices over the default window and lists the busy one by name`, `asks nothing while the dialog is closed, and asks once it opens`, `a failed check is said and does not block Commit`, `asks about the window it opens with at once, and about a typed window once it has settled`); `tests/e2e/test_reservation_availability_playwright.py` (`test_edit_devices_shows_a_device_booked_later_in_the_window_as_busy`, `test_the_create_dialog_lists_a_device_booked_in_the_typed_window`, `test_a_check_that_never_answers_is_shown_failed_with_retry`, `test_a_start_year_typed_digit_by_digit_is_asked_about_once`)

**Out of scope.** Offering substitute devices, any change to the AI planner, a waitlist,
and inventory status (`OFFLINE`, `MAINTENANCE`): a device's status now is the create
path's check for a booking that starts now (RES-CREATE-11), not part of this answer.

### 8.19 Activity through HERD

**What it does.** For a reservation the service answers two figures: reserved
device-hours R, the device set times the UTC hours of its measured window, and active
device-hours A, the (device, hour) pairs of those in which at least one counted action
touched the device through HERD. A <= R always, the same action delivered twice
changes nothing, and an action HERD makes on its own (a health poll, a wiring
reconcile, a dynamic-instance step, a device check) never counts. The counted actions
reach this service three ways: execution's `device.activity` events
(`device-configuration.md`, CFG-RUN-11), for a run a person or an API token started, a
scheduled apply firing, and an admin's retry, failed and dry runs included;
inventory's `device.activity` events (CFG-VER-16, issue #1945), for a config version
that commits, a create or a restore, which name no reservation and are attributed by
device and time; and the fork saves this service relays to cabling (RES-ACTIVITY-10),
for the reservation's own devices whose connections the save released or built. A retry counts as `run_retry` whatever
the retried run's own initiator was: a retried wiring or health-poll run counts, though
the run it retries did not. HERD has no console or SSH proxy and reads no counters
from devices, so a session opened directly on a device is not seen, and the answer
says so.

**Surfaces.** Route `GET /{id}/activity` (section 5, answer `ReservationActivity`); the `activity`
object on each item of `GET /` (`ReservationActivitySummary`, RES-ACTIVITY-11);
tables `device_activity_hours` and `activity_ledger_start` (section 3, migration 0024);
the durable consumers `reservations-execution-activity` on `HERD_EXECUTION` and
`reservations-inventory-activity` on `HERD_INVENTORY` (section 10); the fork save
route (section 8.12);
the settings `NATS_ACK_WAIT_SECONDS` and `NATS_NAK_BACKOFF_SECONDS` (section 11); the
contract `services/common/herd_common/activity.py`. In the browser: the Activity column
of the Reservations list and the figure on the detail modal's Details tab
(`frontend/src/pages/ReservationsPage.tsx`, `frontend/src/components/reservations/ActivitySection.tsx`,
RES-ACTIVITY-12). The utilization report's activity section is `operations-and-observability.md`
(OPS-REPORT-18 to OPS-REPORT-22).

**Rules.**

- **RES-ACTIVITY-1.** A reservation counts activity only while its status is `ACTIVE`,
  `COMPLETED`, or `CANCELLED` (`ACTIVITY_STATUSES`); a `PENDING`, `PENDING_PROVISION`, or
  `FAILED` row never held its devices in use and is never attributed or measured. Its
  real window is the half-open `[start_time, real_end)`, where `real_end` is the
  earlier of `end_time` and `ended_at` when `ended_at` is set (RES-STATUS-4), else
  `end_time`: an event at `start_time` counts, one at `real_end` does not. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`ACTIVITY_STATUSES`, `real_end`, `in_real_window`, `attributed_reservations`, `measured_window`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_every_status_is_classified`, `test_the_real_window_is_half_open_and_ends_at_the_earlier_end`, `test_only_a_counting_status_is_measured`, `test_an_event_at_the_start_counts_and_one_at_the_real_end_does_not`, `test_an_event_after_an_early_release_does_not_count`, `test_a_row_that_never_held_its_devices_is_never_attributed`)
- **RES-ACTIVITY-2.** An event that names a reservation counts for that reservation
  only, when it counts activity (RES-ACTIVITY-1), its device set holds the event's
  device, and its real window holds the event's time; otherwise it counts for nothing,
  with no search of other reservations. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`attributed_reservations`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_a_named_reservation_counts_alone_with_no_fallback_search`, `test_a_non_exclusive_device_in_two_overlapping_reservations_counts_for_both`)
- **RES-ACTIVITY-3.** An event that names no reservation counts for every reservation
  that counts activity, holds the device, and whose real window holds the time: at most
  one for an exclusive device, possibly several for a non-exclusive one (RES-CONFLICT-3),
  each bounded by its own R (by decision, issue #1944 open question 2). The attribution
  is one read of `reservations` joined to `reservation_devices` in this schema, which
  reaches each of the two tables through an index, whichever index the planner
  chooses, never by a sequential scan; it calls no other service. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`attributed_reservations`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_a_non_exclusive_device_in_two_overlapping_reservations_counts_for_both`, `test_attribution_reads_one_statement_of_this_schema_only`, `test_active_never_exceeds_reserved_and_equals_a_brute_force_count`); `services/reservations/tests/test_activity_ledger_live_pg.py` (`test_the_write_is_served_by_indexes_on_a_dense_ledger`)
- **RES-ACTIVITY-4.** An event's hour is its `occurred_at` converted to UTC
  (`to_utc_instant`) and truncated to the hour: 10:59:59.999999 and 11:00:00 are two
  hours. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`hour_bucket`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_the_last_instant_of_an_hour_and_the_next_hour_are_different_buckets`, `test_a_bucket_is_the_utc_hour_of_an_offset_time`)
- **RES-ACTIVITY-5.** Each attributed reservation gets one `INSERT ... ON CONFLICT` on
  `(reservation_id, device_id, hour_start)` that keeps the earliest `first_at` and the
  latest `last_at`; the table has no counter, so the same event delivered twice, or
  sent from many sessions at once, leaves one row as it was. The upsert reaches the
  ledger only through its primary key, its conflict arbiter, and scans no table. A
  write touches no other reservation's rows. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`record_activity`, `_upsert`); `services/reservations/app/models/activity_ledger.py` (`DeviceActivityHour`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_the_same_event_twice_leaves_one_row_unchanged`, `test_events_in_one_hour_keep_the_earliest_and_the_latest`, `test_another_reservations_rows_are_untouched`, `test_a_deleted_reservation_takes_its_rows_with_it`); `services/reservations/tests/test_activity_ledger_live_pg.py` (`test_migration_0024_on_a_used_database`, `test_concurrent_upserts_of_one_hour_leave_one_row_and_touch_no_foreign_row`, `test_the_write_is_served_by_indexes_on_a_dense_ledger`, `test_the_per_event_write_costs_cpu_time_linear_in_the_events`)
- **RES-ACTIVITY-6.** Two durables, one per producing stream, each with the same
  handler: `reservations-execution-activity` on `HERD_EXECUTION`, filter
  `herd.execution.*`, dead-letter subject `herd.execution.dlq.reservations`, and
  `reservations-inventory-activity` on `HERD_INVENTORY`, filter `herd.inventory.*`,
  dead-letter subject `herd.inventory.dlq.reservations` (issue #1945). The first also
  carries execution's signs of work (RES-PROGRESS-1). They run on the
  shared runtime (OPS-NATS-16) behind the schema
  gate, on a connection of their own, never the outbox relay's `app.state.nats`, with
  `max_deliver` 5, `ack_wait` `NATS_ACK_WAIT_SECONDS`, and NAK delays from
  `NATS_NAK_BACKOFF_SECONDS`. A body that is not a JSON object is dead-lettered to its
  durable's dead-letter subject and acked; an `event` other than `device.activity` and
  `provision.progress` is acked with nothing written; a `device.activity` payload the contract refuses
  (`parse_activity_event`: a key outside the contract, a missing key, a kind outside the
  set, an id that is not a UUID string, an `occurred_at` without an offset) is
  dead-lettered on its first delivery, its log line carrying the contract's fixed text
  and no value; any other failure (a database error) NAKs with the schedule's delay and
  is dead-lettered at the fifth delivery. One commit per event, after its upserts. \
  Enforced in: `services/reservations/app/services/activity_consumer.py` (`SUBSCRIPTIONS`, `handle_event`, `process_message`, `start_activity_consumer`, `stop_activity_consumer`); `services/reservations/app/main.py` (`lifespan`); `services/common/herd_common/activity.py` (`parse_activity_event`) \
  Pinned by: `services/reservations/tests/test_activity_consumer.py` (`test_the_subscriptions_are_pinned`, `test_the_settings_are_the_shared_knobs`, `test_a_good_event_is_written_and_acked`, `test_a_config_version_event_counts_for_the_reservation_holding_the_device`, `test_each_durable_dead_letters_to_its_own_subject`, `test_an_event_attributed_to_nothing_is_acked_with_nothing_written`, `test_a_malformed_activity_event_is_dead_lettered_on_its_first_delivery`, `test_a_body_that_is_not_an_object_is_dead_lettered`, `test_another_event_is_acked_with_nothing_written`, `test_a_database_error_naks_with_the_schedules_delay`, `test_a_database_error_at_the_last_delivery_is_dead_lettered`, `test_the_handler_commits_once_after_the_write`, `test_start_hands_the_runtime_a_host_apart_from_the_relays_connection`, `test_start_reports_a_start_left_to_the_retry`, `test_stop_without_a_start_does_nothing`, `test_a_malformed_nak_schedule_stops_settings_from_loading`, `test_a_nak_schedule_is_normalized`); `services/reservations/tests/test_main_task_lifecycle.py` (`test_the_lifespan_starts_the_activity_consumer_through_the_schema_gate`); `services/common/tests/test_activity.py` (`test_the_parser_refuses_each_malformed_field_with_fixed_text`, `test_the_parser_refuses_each_missing_key_by_name`, `test_every_refusal_text_is_fixed`, `test_builder_and_parser_round_trip`)
- **RES-ACTIVITY-7.** For a reservation, `since` is the ledger start, `W = [max(start_time,
  since), min(real_end, now))`, `H` the UTC hours `[h, h + 1 hour)` that meet `W` (none
  when `W` is empty, so an `ACTIVE` reservation's current, partial hour is in `H`), and
  `D` its current device set. Reserved device-hours `R = |D| x |H|`; active
  device-hours `A` = the ledger rows with a device in `D` and an hour in `H`, read in one
  query on an index (the primary key leads with `reservation_id`), so `A <= R`. Each device of `D` gets `|H|`, its own
  count, and the latest `last_at` of its counted rows. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`measured_window`, `activity_figures`, `reservation_activity`, `ledger_start`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_a_window_ending_exactly_on_the_hour_has_no_bucket_for_that_hour`, `test_a_window_starting_mid_hour_has_that_hours_bucket`, `test_a_cancel_before_the_start_gives_an_empty_window`, `test_a_reservation_that_ended_before_the_ledger_start_is_not_measured`, `test_an_active_reservation_counts_its_current_partial_hour`, `test_no_ledger_start_measures_nothing`, `test_rows_outside_the_window_are_not_counted`, `test_the_figures_count_only_the_current_device_set`, `test_the_ledger_start_row_exists_on_a_schema_create_all_built`, `test_active_never_exceeds_reserved_and_equals_a_brute_force_count`); `services/reservations/tests/test_activity_ledger_live_pg.py` (`test_concurrent_upserts_of_one_hour_leave_one_row_and_touch_no_foreign_row`, `test_the_ledger_read_is_served_by_the_primary_key`)
- **RES-ACTIVITY-8.** `GET /{id}/activity` answers the owner or any admin (the fork
  routes' rule, `_load_owned_or_admin`); anyone else, and an unknown id, gets 404
  `Reservation not found`. The answer is `reservation_id`, `since`, `measured` (false,
  with both figures 0 and both window bounds null, when the status does not count
  activity, `W` is empty, or the ledger start row is missing, which leaves `since`
  null), `window_start` and `window_end` (`W`), `reserved_device_hours`,
  `active_device_hours`, `devices` (one entry per device of `D` in the order of the
  device ids: `device_id`, `reserved_hours`, `active_hours`, `last_activity_at`),
  `long_running_declared_at` and `long_running_note` (RES-LONGRUN-6), and `scope`, the
  fixed text `activity through HERD; sessions opened directly on a device are not
  seen`. No field names a user or ranks anything, the calendar carries no figure, and
  the only list that does is `GET /`, with the reservation-wide figures alone
  (RES-ACTIVITY-11). \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_reservation_activity`, `_load_owned_or_admin`); `services/reservations/app/schemas/reservation.py` (`ReservationActivity`, `DeviceActivity`); `services/reservations/app/services/activity_service.py` (`ACTIVITY_SCOPE`) \
  Pinned by: `services/reservations/tests/test_activity_route.py` (`test_the_owner_reads_the_figures_of_a_seeded_ledger`, `test_an_admin_reads_any_reservation`, `test_anyone_else_gets_the_answer_an_unknown_id_gets`, `test_a_status_that_never_held_its_devices_is_not_measured`, `test_a_reservation_that_ended_before_the_ledger_began_is_not_measured`, `test_an_early_release_ends_the_window_at_the_release`, `test_the_answer_carries_the_long_running_declaration`, `test_only_the_activity_route_answers_the_per_device_figures`); `tests/integration/test_reservation_activity.py` (`test_an_execute_counts_and_an_early_release_ends_the_window`, `test_another_user_reads_404_and_an_admin_reads_it`)
- **RES-ACTIVITY-9.** Known limit, by decision (issue #1944 open question 5): R and A use
  the reservation's current device set. A device removed mid-reservation keeps its
  ledger rows, which stop counting; a device added mid-reservation counts for every
  hour of `H`, those before it was added included. A reservation cancelled without
  ever having been `ACTIVE` counts activity like any `CANCELLED` row: its real window
  is `[start_time, ended_at)` when the cancel came before `end_time`, and it is
  measured whenever its `W` (RES-ACTIVITY-7) is not empty, so a cancel after its start
  can leave measured hours and a cancel before it leaves none. The owner kept this on
  issue #1974: those hours count because the devices were held from others. Nothing
  records whether a `CANCELLED` row was ever `ACTIVE`, so the surfaces label every
  cancelled reservation's measured hours as counted up to the earlier of the booked
  end and the recorded cancel and possibly held without ever being activated
  (RES-ACTIVITY-12, OPS-REPORT-18). Eligibility (RES-ACTIVITY-1) reads the reservation's status when the
  event is consumed, not when the action happened. \
  Enforced in: `services/reservations/app/services/activity_service.py` (`reservation_activity`, `activity_figures`) \
  Pinned by: `services/reservations/tests/test_activity_ledger.py` (`test_a_removed_device_stops_counting_and_an_added_one_counts_every_hour`, `test_the_figures_count_only_the_current_device_set`)

- **RES-ACTIVITY-10.** A fork save cabling accepted is activity through HERD (issue
  #1945). After `POST /{id}/fork/save` relays a 2xx answer that passed
  `_usable_save_answer` (RES-FORK-8), and after the wiring staging, whether that
  committed or failed and was rolled back, the save is recorded in a transaction of its
  own: the devices are every `device_a_id` and `device_b_id` that is a UUID string in
  the answer's `released` and `built` entries, and the time is one clock read taken
  when cabling's answer arrived. Each such device that the saved reservation holds, at
  that time, under the conditions an event naming the reservation meets
  (RES-ACTIVITY-2: a status that counts activity, the device in its device set, the
  time in its real window), gets one upsert (RES-ACTIVITY-5) for that reservation
  alone, in the time's UTC hour (RES-ACTIVITY-4); a device of the path that is not one
  of the reservation's own (a transit switch) gets none, and no other reservation is
  read or written. One read of `reservations` joined to `reservation_devices`, then the
  upserts, then one commit. A save whose delta names no device reads and writes
  nothing; a refused save and an answer of the wrong shape record nothing; a release
  that lands while cabling answers ends the real window before the answer's time, so
  nothing is recorded. A failure is rolled back and logged once at ERROR with `action`
  `fork_save_activity_failed`, the reservation id, and the exception's class name only
  (`error_class`, no traceback), and the route still answers cabling's body with 200;
  the staging is not touched. An admin's save of someone else's reservation counts like
  the owner's (issue #1945 open question 2, the default). The ledger stores no kind,
  so a save's row cannot be told from an event's. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`save_reservation_fork`, `_record_fork_save_activity_best_effort`, `FORK_SAVE_ACTIVITY_FAILED_ACTION`); `services/reservations/app/services/activity_service.py` (`record_fork_save_activity`, `fork_delta_devices`, `_counting_holders`, `_write_hour`) \
  Pinned by: `services/reservations/tests/test_fork_save_activity.py` (`test_the_delta_devices_are_both_ends_of_every_released_and_built_entry`, `test_an_end_that_is_not_a_uuid_string_names_no_device`, `test_only_the_reservations_own_devices_are_written_never_a_transit_device`, `test_another_reservation_holding_a_delta_device_is_not_written`, `test_an_empty_delta_writes_nothing_and_reads_nothing`, `test_the_save_counts_only_where_the_reservation_counts_activity_then`, `test_two_saves_in_one_hour_keep_one_row_with_the_earliest_and_latest`, `test_a_save_records_its_members_at_the_hour_its_answer_arrived`, `test_the_save_is_recorded_at_the_clock_read_when_cabling_answers`, `test_a_save_with_an_empty_delta_records_nothing`, `test_an_answer_of_the_wrong_shape_records_nothing`, `test_a_refused_save_records_nothing`, `test_a_failed_recording_is_logged_once_by_class_and_the_save_still_answers`, `test_a_failed_write_is_rolled_back_and_leaves_no_partial_rows`, `test_a_failed_staging_still_records_the_activity`, `test_a_staging_that_fails_midway_commits_neither_and_the_recording_still_writes`); `tests/integration/test_reservation_activity.py` (`test_a_fork_save_counts_both_ends_of_the_connection_it_builds`)
- **RES-ACTIVITY-11.** `GET /` puts an `activity` object on every item it lists:
  `since`, `measured`, `reserved_device_hours`, `active_device_hours`, and `scope`, the
  values `GET /{id}/activity` answers for that reservation at the same clock
  (RES-ACTIVITY-7, RES-ACTIVITY-8). The page's figures are read after the
  visibility-scoped query chose its rows (RES-LIST-1), in one read of the ledger start
  and ONE grouped read of the ledger joined to `reservations` on its primary key, with
  the page's measured reservation ids bounding both sides of the join (an `IN` on the
  ledger's `reservation_id` and on `reservations.id`), never one read per row, so the
  planner can reach each table through its primary key and the read does not grow
  with either table; on 100,000 reservations a page of 1, 50, or 500 is read that way,
  with no sequential scan of either table. A page with no measured row reads no ledger. The
  read counts the rows whose hour starts at or after the hour of `since` and before the
  request's clock and meets the reservation's real window `[start_time, real_end)`
  (the hour ends after `start_time` and starts before the real end). Among rows that
  start on a UTC hour boundary those are exactly the rows with an hour in `H`
  (RES-ACTIVITY-7), so A never exceeds R; every writer writes hour-aligned rows, the
  events (RES-ACTIVITY-5) and the fork saves (RES-ACTIVITY-10) alike storing the UTC
  hour of their time (RES-ACTIVITY-4), though no constraint enforces it. Every other
  route that answers a reservation (create, `GET /{id}`, PATCH, release, the purpose category
  PATCH, the long-running routes, the purpose review's accept and dismiss, and the
  calendar, which shows a non-admin other users' reservations) answers `activity` null. \
  Enforced in: `services/reservations/app/routers/reservations.py` (`get_my_reservations`); `services/reservations/app/services/activity_service.py` (`page_activity`, `_ledger_counts_query`, `_hour_ends_after`); `services/reservations/app/schemas/reservation.py` (`ReservationActivitySummary`, `ReservationResponse`) \
  Pinned by: `services/reservations/tests/test_activity_surfaces.py` (`test_a_page_of_fifty_reads_the_ledger_once_and_matches_each_reservations_answer`, `test_a_ledger_row_past_the_real_end_counts_on_neither_surface`, `test_a_ledger_row_before_the_start_counts_on_no_surface`, `test_the_list_counts_from_the_hour_of_since_not_from_since`, `test_the_list_counts_no_ledger_row_at_or_after_the_hour_past_now`, `test_a_page_with_no_measured_row_reads_no_ledger`, `test_a_user_lists_only_their_own_rows_and_an_admin_lists_every_row`, `test_without_a_ledger_start_no_item_is_measured`, `test_every_other_route_answering_a_reservation_leaves_activity_null`); `services/reservations/tests/test_activity_route.py` (`test_only_the_activity_route_answers_the_per_device_figures`); `services/reservations/tests/test_activity_ledger_live_pg.py` (`test_a_list_page_reads_the_ledger_once_by_the_primary_key`, `test_a_list_page_reads_reservations_and_the_ledger_by_primary_key_at_scale`); `tests/integration/test_reservation_activity.py` (`test_the_list_item_and_the_report_rows_carry_an_execute`)
- **RES-ACTIVITY-12.** The browser shows the figure to the holder and admins only. The
  Reservations list's Activity column (a plain heading, RES-LIST-3) shows `<A> of <R> h`
  with the title `<A> of <R> device-hours had activity through HERD`, a dash for an item
  that is not measured or carries no `activity`, and the `Long-running test` badge in
  the same cell when declared. On the detail modal's Details tab, for the owner or an
  admin only (anyone else is sent nothing and sees nothing of it), the figure is read
  from `GET /{id}/activity` and shown as `<A> of <R> device-hours had activity through
  HERD` (or `Not measured`), directly followed, when declared, by `Long-running test
  declared` and the note, then `Measured since <local date>. HERD sees only actions
  taken through HERD; sessions opened directly on a device are not seen.` (the second
  sentence alone when `since` is null), then, on a measured reservation, `Reserved
  hours count each device once for every UTC clock hour the measured booking has reached
  so far. An hour that has begun counts in full.` (RES-ACTIVITY-7), then a table of the devices (name, active
  hours, reserved hours, last activity in local time). By the owner's decision on
  issue #1974, a `CANCELLED` reservation's measured hours are labelled where the figure
  shows: the list cell adds `Cancelled; may never have been activated` and its title
  adds `Cancelled: these hours count up to the booked end or the recorded cancel,
  whichever came first, and may have been held without ever being activated.`, which
  the Details tab shows as its own line. That sentence is true of every cancelled
  reservation: a cancel recorded before `end_time` ends the hours there, while a
  legacy row with no `ended_at` and a cancel after `end_time` count to `end_time`
  (RES-ACTIVITY-1). A cancelled reservation that is not measured carries no label.
  No surface uses the words idle, inactive, unused, or wasted for a reservation. \
  Enforced in: `frontend/src/pages/ReservationsPage.tsx` (`ActivityCell`); `frontend/src/components/reservations/ActivitySection.tsx` (`ActivitySection`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`); `frontend/src/lib/activity.ts` (`activitySentence`, `activityCellText`, `measuredSinceText`, `CANCELLED_HELD_TEXT`, `CANCELLED_HELD_SHORT`, `RESERVED_HOURS_SENTENCE`); `frontend/src/api/reservations.ts` (`useReservationActivity`) \
  Pinned by: `frontend/src/test/pages/ReservationsPageActivity.test.tsx` (`shows A of R h with the full sentence in the title`, `shows a dash for %s`, `shows the long-running test badge in the same cell as the figure, only when declared`, `labels a cancelled row's hours as counted to the earlier end and maybe never activated`, `puts no cancelled label on a cancelled row that is not measured`, `never calls a reservation idle, inactive, unused, or wasted`); `frontend/src/test/components/ActivitySection.test.tsx` (`shows the figure, since when and what HERD cannot see, byte for byte, and the device table`, `puts a declared long-running test and its note directly beside the figure`, `labels a cancelled reservation's hours as counted to the earlier end and maybe never activated`, `puts no cancelled label on a cancelled reservation that is not measured`, `never shows an answer that belongs to another reservation`, `says Not measured, with no table, for a reservation that is not measured`, `says only what HERD cannot see when the ledger start is unknown`, `an admin who does not own the reservation reads it`, `anyone else sees nothing of it, and nothing is asked`, `says when the figure could not be loaded`); `frontend/src/test/lib/activity.test.ts` (`writes the figure as a sentence and as the list cell's short form`, `says since when in the viewer's local date, then what HERD cannot see`, `labels a cancelled reservation's hours as counted to the earlier end and maybe never activated`, `uses none of the words that judge a reservation`); `tests/e2e/test_reservation_activity_playwright.py` (`test_the_list_the_reservation_and_the_report_show_an_execute`)

**Out of scope.** A device-read signal (sessions, counters) through the driver contract;
a config apply job being scheduled (only its firing counts, as an execution run); a
group-level view for non-admins, a comparison of people, a ranking, or preferring
less-used gear in any picker.

### 8.20 The wait for dynamic instances

**What it does.** A reservation with dynamic requests waits in `PENDING_PROVISION` until
execution has made its instances. Execution handles one reservation event at a time, so the
wait can be long without anything being wrong. Reservations therefore listens to what
execution says it is doing (`dynamic-resources.md`, section 8.12) and ends the wait when
nothing is heard (RES-SWEEP-6). The person who booked sees how many instances are made and,
when it fails, why.

With `T` for `PROVISION_TIMEOUT_SECONDS` (900), `Q` for `PROVISION_QUEUE_LIMIT_SECONDS`
(86400), `E` for `EXPIRATION_INTERVAL_SECONDS` (60), and execution's `R` for
`RECIPE_TIMEOUT_SECONDS` (300), each way the work can stop ends the reservation, at its own
`end_time` if that comes first, and otherwise within:

| What happened | Ends within |
|---|---|
| execution is down, whether it had the request in hand or not | `T + E` of its last sign |
| the instances were made, or the request was given up, and the result was lost | `T + E` of execution's closing sign |
| a step of the recipe never returns | `T + E` after the step overran: at most `R + 195` seconds (60 for an install, 120 between steps, 15 to the next sign) after it began |
| the request was lost before execution took it up, and execution is idle | `T + E` of the booking |
| the same, and execution works on other events without a pause | `Q + T + E` of the booking |
| reservations was restarted, or the broker was away | `T + 2E` after it hears again, and never later than `Q + T + E` of the booking unless work on its own instances was heard |

And a booking HERD accepts is given the time it needs: work on its own instances keeps it
waiting however long it takes (50 instances of 24 seconds are 20 minutes; 50 whose three
steps each take the whole `R` are 12.5 hours), and work ahead of it does for `Q`.

**Surfaces.** `services/reservations/app/services/provision_progress.py`; the consumer of RES-ACTIVITY-6; the
`provisioning` field of a reservation answer; the notice in the reservation's dialog.

**Rules.**

- **RES-PROGRESS-1.** A `provision.progress` event that names a reservation writes, while the
  reservation is `PENDING_PROVISION`, the moment it was heard (`provision_progress_at`, this
  service's clock), execution's own time of it (`provision_signed_at`), its stage, and the
  number of instances made. One whose own time is not later than the stored one (a
  redelivery, or one that was overtaken) changes nothing. No sign changes `updated_at`, a
  status, or a reservation in another status. A payload outside the contract is
  dead-lettered on its first delivery with one fixed text. \
  Enforced in: `services/reservations/app/services/provision_progress.py` (`record_progress`, `handle_progress_event`); `services/reservations/app/services/activity_consumer.py` (`handle_event`); `services/common/herd_common/provision_progress.py` (`parse_provision_progress`); `services/reservations/app/models/reservation.py` (`provision_progress_at`, `provision_signed_at`, `provision_stage`, `provision_made`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_a_sign_writes_what_it_says_on_the_reservation_it_names`, `test_a_sign_delivered_late_or_twice_changes_nothing`, `test_a_sign_changes_no_reservation_that_is_not_waiting`, `test_the_consumer_records_a_sign_and_no_activity`, `test_a_sign_outside_the_contract_is_dead_lettered_with_a_fixed_text`); `services/reservations/tests/test_provision_progress_migration.py` (`test_the_migration_adds_the_columns_and_the_downgrade_drops_them`, `test_the_model_has_the_columns_as_the_migration_adds_them`); `services/common/tests/test_provision_progress.py` (`test_anything_else_is_refused_without_its_content`)
- **RES-PROGRESS-2.** Every sign, whatever it names, also moves `provision_progress_at` of the
  other reservations that wait behind that work: `PENDING_PROVISION`, with a dynamic request,
  in no closed stage (`finished`, `gave_up`, `stalled`: execution does nothing more for the
  request unless it says so again), and waiting for less than
  `PROVISION_QUEUE_LIMIT_SECONDS`. A `stalled` sign moves none: it says that the consumer is
  not getting on. Reservations does not know the order of execution's queue, so a
  reservation whose request was lost waits like one that is behind, which is what the limit
  bounds. \
  Enforced in: `services/reservations/app/services/provision_progress.py` (`_keeps_waiting`, `record_progress`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_work_on_one_event_keeps_waiting_what_is_behind_it`, `test_a_step_that_hangs_is_no_sign_for_what_is_behind_it`, `test_the_longest_wait_cannot_be_switched_off`)
- **RES-PROGRESS-3.** A sign and the sweep that meet at one row leave one outcome: the row is
  failed, or it goes on. The sweep's compare-and-swap judges the whole condition of
  RES-SWEEP-6 again, and the sign's update requires `PENDING_PROVISION`. A sign's
  transaction writes the named row first and takes the others with `SKIP LOCKED`, so it
  never waits for a row while it holds one; a row that is skipped is reached by the next
  sign. \
  Enforced in: `services/reservations/app/services/provision_progress.py` (`record_progress`, `overdue`); `services/reservations/app/services/reservation_service.py` (`_claim_status_transition`); `services/reservations/app/tasks/expiration.py` (`_fail_timed_out_provisions`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_a_sign_that_commits_between_the_select_and_the_claim_keeps_the_row`); `services/reservations/tests/test_provision_progress_live_pg.py` (`test_a_sign_beside_the_sweep_is_one_or_the_other_in_every_round`, `test_the_sweep_first_leaves_the_sign_nothing_to_write`, `test_a_sign_first_keeps_the_row_from_a_sweep_that_already_chose_it`, `test_the_sweep_the_callback_and_a_sign_leave_one_end`, `test_signs_from_two_consumers_over_the_same_rows_never_deadlock`, `test_a_sign_while_a_person_edits_the_row_does_not_wait`)
- **RES-PROGRESS-4.** Silence counts only while this process can hear: once a tick the sweep
  asks whether the consumer of `HERD_EXECUTION` runs on a connected broker, and a row is
  failed for silence only after it has answered yes at every tick for
  `PROVISION_TIMEOUT_SECONDS`. So a restart of reservations, or a broker that was away, does
  not fail the reservations execution went on working for. \
  Enforced in: `services/reservations/app/services/provision_progress.py` (`Hearing`, `overdue`); `services/reservations/app/services/activity_consumer.py` (`hears_execution`); `services/reservations/app/tasks/expiration.py` (`expiration_loop`); `services/reservations/app/main.py` (`lifespan`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_silence_counts_only_while_signs_can_be_heard`, `test_hearing_starts_again_after_every_time_it_could_not_hear`, `test_it_hears_while_the_durable_runs_on_a_connected_broker`, `test_it_hears_nothing_before_the_consumer_started`, `test_the_loop_hands_each_cycle_since_when_it_hears`)
- **RES-PROGRESS-5.** The `UPDATE` that fails a reservation with dynamic requests stores why, as
  a fixed code in `provision_failure`: the sweep's `window_ended`, `not_started`,
  `queue_too_long`, `stopped`, `step_overran`, `given_up`, or `result_lost`, by the last
  stage heard, and a failed callback's `create_failed`. A callback whose device another
  reservation holds (RES-DYN-11) stores none. No text of a driver or of another service is
  stored. The sweep logs `provision_timeout_failed` with the code as `reason`. \
  Enforced in: `services/reservations/app/services/provision_progress.py` (`failure_of`); `services/reservations/app/services/reservation_service.py` (`apply_provision_result`, `_claim_status_transition`); `services/reservations/app/models/reservation.py` (`ProvisionFailure`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_the_sweep_judges_the_silence`, `test_a_wait_ends_with_the_reservations_own_time`, `test_the_callback_stores_that_a_create_failed`)
- **RES-PROGRESS-6.** A reservation answer carries `provisioning`, `{state, made, wanted,
  failure}`, for a reservation with dynamic requests: while it is `PENDING_PROVISION`
  (`waiting`, `making`, `retrying`, `finishing`, or `stopped`, with `failure` null), and once
  it is `FAILED` with a stored reason (`failed`). It is null otherwise. `made` is never above
  `wanted`. It is answered to those `device_names` is (RES-VIEW-10): the calendar empties it
  on another user's row for a non-admin. The reservation's dialog says it in words on every
  tab, the count first, and for a failure what happened and what to do. \
  Enforced in: `services/reservations/app/models/reservation.py` (`provisioning_answer`); `services/reservations/app/schemas/reservation.py` (`Provisioning`); `services/reservations/app/routers/reservations.py` (`_withhold_from_other_users`); `frontend/src/lib/provisioning.ts` (`shownProvisioning`); `frontend/src/components/reservations/ProvisioningNotice.tsx` (`ProvisioningNotice`) \
  Pinned by: `services/reservations/tests/test_provision_progress.py` (`test_the_answer_says_how_far_the_instances_are`, `test_a_reservation_without_dynamic_requests_has_no_provisioning`, `test_provisioning_is_the_owners_and_an_admins_alone`); `tests/integration/test_provision_progress.py` (`test_a_waiting_reservation_says_how_many_of_its_instances_are_made`); `frontend/src/test/lib/provisioning.test.ts` (`says how many are made and what %s means`, `says that the instances already made are removed`); `frontend/src/test/components/ReservationDetailModal.test.tsx` (`says on every tab how many instances are made while the reservation waits`, `says why the reservation failed`); `tests/e2e/test_provision_progress_playwright.py` (`test_the_dialog_counts_the_instances_while_the_reservation_waits`)

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list of `{loc, msg, type}`; every
other error carries `detail` as a string or as the object shown. The window-conflict
409 also carries `conflicts` beside its string `detail` (RES-CONFLICT-6). Device holds, the
sweep, and event delivery never return an error to a caller.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 400 | `Cannot update a <STATUS> reservation` | PATCH on a status other than `ACTIVE` or `PENDING`, after the owner check of RES-PATCH-2 | RES-PATCH-1 |
| 400 | `end_time must be after start_time` or `end_time must be in the future` | PATCH with a bad end time | RES-PATCH-3 |
| 400 | the plain-string detail create uses for the same condition | PATCH that adds a device: missing device, mixed types, unavailable device, unreachable edges; on a `PENDING` reservation, or an `ACTIVE` one with no fork yet, unreachable edges on a removal too | RES-PATCH-6, RES-PATCH-7, RES-PATCH-8, RES-PATCH-9 |
| 400 | `The reservation's wiring has unreachable edges in the cabling graph: <edge> (<reason>), ...`, with `unreachable_edges` and `wiring_of` beside it | PATCH adds a device to an `ACTIVE` reservation that has its fork while a line the fork wires has no cable path | RES-PATCH-8, RES-CREATE-23 |
| 400 | `{"error": "topology_device_not_member", "device_ids": [...]}` | PATCH device set leaves unbooked a device the topology draws, on a `PENDING` reservation or an `ACTIVE` one with no fork yet | RES-PATCH-8 |
| 403 | `You do not have access to one or more requested devices` | a non-admin books an invisible device, or adds one to their own `ACTIVE` or `PENDING` reservation, an unknown id included; never for a device the reservation holds | RES-CREATE-7, RES-PATCH-7 |
| 403 | `The reservation's owner does not have access to one or more of the devices being added` | an admin's or superadmin's PATCH of another user's `ACTIVE` or `PENDING` reservation, whose owner is not an active admin or superadmin, adds a device outside the owner's visibility, an id no device has included; an admin's or superadmin's `PUT /{id}/fork/canvas` on such a reservation whose draft names a device not on the reservation and outside the owner's visibility | RES-PATCH-7, RES-FORK-4 |
| 403 | `You do not have access to one or more requested devices` | `POST /availability` by a non-admin naming a device outside their visibility or an id no device has | RES-AVAIL-4 |
| 403 | `Only admins can list all reservations` | `GET /?all=true` as a non-admin | RES-LIST-1 |
| 403 | `Only the reservation owner or an admin may set its purpose category` | purpose-category PATCH by a third user | RES-PURPOSE-2 |
| 403 | `Admin or superadmin role required` | a purpose review route as a non-admin | RES-PURPOSE-14 |
| 403 | `Invalid internal token` | an internal route with a wrong token | RES-INTERNAL-1 |
| 404 | `Reservation not found` | `GET /{id}` or either long-running route by anyone but the owner; `PATCH /{id}`, release, or cancel by a regular user who does not own the reservation; any route on an unknown id | RES-VIEW-1, RES-VIEW-2, RES-PATCH-2, RES-CANCEL-1, RES-RELEASE-1, RES-RELEASE-2, RES-PURPOSE-2, RES-PURPOSE-13, RES-LONGRUN-1 |
| 404 | `Reservation not found` | a fork or wiring route by anyone but the owner or an admin | RES-FORK-4 |
| 404 | `Reservation not found` | `GET /{id}/activity` by anyone but the owner or an admin, or on an unknown id | RES-ACTIVITY-8 |
| 404 | `Reservation not found` | `GET /{id}/owner-device-access` by anyone but the owner or an admin, or on an unknown id | RES-PATCH-16 |
| 404 | `Reservation not found` | an internal status lookup or provision result for an unknown id | RES-INTERNAL-2, RES-DYN-6 |
| 404 | `Reservation not found` | `POST /availability` with an `exclude_reservation_id` the caller may not name (not their own, for a non-admin) or that no reservation has | RES-AVAIL-6 |
| 404 | `Fork not found` | reading the fork of a non-`ACTIVE` reservation that has none | RES-FORK-5 |
| 409 | `{"error": "topology_changed", "message": "...", "current_revision": <n>}` | create names a revision the topology is not at | RES-TOPO-7 |
| 409 | `{"error": "topology_gone", "message": "...", "current_revision": null}` | create names a revision of a topology that is gone | RES-TOPO-7 |
| 409 | `Time conflict: devices [<ids>] already reserved in the requested window`, with `conflicts` beside it | create overlaps another live booking of an exclusive device | RES-CONFLICT-1, RES-CONFLICT-6 |
| 409 | `Time conflict: devices [<ids>] already reserved in the extended window`, with `conflicts` beside it | PATCH extension overlaps another live booking | RES-PATCH-4, RES-CONFLICT-6 |
| 409 | `Time conflict: devices [<ids>] already reserved in the requested window`, with `conflicts` beside it | PATCH-add overlaps another live booking (create's wording) | RES-PATCH-9, RES-CONFLICT-6 |
| 409 | `Reservation changed status during the update (<read> to <now>); nothing was changed` | PATCH lost its status guard to a concurrent transition | RES-PATCH-10, RES-PATCH-15 |
| 409 | `Reservation was changed by another edit during the update; nothing was changed` | a PATCH that sets the end time or changes the device set found its row's end time or device set changed by another edit since it read it | RES-PATCH-15 |
| 409 | `Only a pending or active reservation can declare a long-running test` | either long-running route by the owner on a reservation that is not `PENDING` or `ACTIVE` when the write runs | RES-LONGRUN-2 |
| 409 | `Reservation has no suggestion to accept` | accept or dismiss with no suggestion (same text on dismiss) | RES-PURPOSE-10, RES-PURPOSE-11 |
| 409 | `{"error": "not_eligible"}` | Classify now on a row not yet stamped | RES-PURPOSE-13 |
| 409 | `{"error": "already_suggested"}` | Classify now on a row with a suggestion | RES-PURPOSE-13 |
| 409 | `Fork editing requires an ACTIVE reservation` | canvas PUT on a non-`ACTIVE` reservation | RES-FORK-6 |
| 409 | `Fork save requires an ACTIVE reservation` | save on a non-`ACTIVE` reservation | RES-FORK-6 |
| 409 | `{"error": "reservation_not_active"}` | restore on a non-`ACTIVE` reservation | RES-FORK-6 |
| 409 | `Wiring retry requires a provisioned reservation` | wiring retry on `PENDING` or `PENDING_PROVISION` | RES-FORK-18 |
| relayed 4xx | cabling's or execution's `detail`, unwrapped | the upstream refused a forwarded fork or wiring call | RES-FORK-10, RES-FORK-18 |
| 422 | validation list | create schema violation: device cap, empty booking, window, past start, duration, purpose length, more than 50 dynamic requests | RES-CREATE-1 to RES-CREATE-6, RES-DYN-2 |
| 422 | validation list whose message is `Value error, start_time is too far in the future (more than <bound> after now)` | create, the v1 facade included, with a start later than now plus `RESERVATION_MAX_START_AHEAD_SECONDS` | RES-CREATE-19 |
| 422 | validation list | PATCH with an empty or over-cap `device_ids` | RES-PATCH-6 |
| 422 | validation list | `POST /availability` with no or more than 200 `device_ids`, a malformed id, a missing time, an end not after the start, a window longer than `RESERVATION_MAX_DURATION_SECONDS` (`reservation duration exceeds the maximum of <N>s`, create's sentence), or a time with no UTC equivalent | RES-AVAIL-1 |
| 422 | validation list, one `string_too_long` (`String should have at most 200 characters`) or `text_holds_nul` item at `["body", "note"]` | a long-running declaration whose note is over 200 characters or holds a NUL | RES-LONGRUN-3 |
| 422 | validation list whose message is `end_time must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC` | PATCH `end_time` whose instant has no UTC equivalent (an offset near year 1 or year 9999) | RES-PATCH-3 |
| 422 | validation list whose message is `<field> must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC` | create `start_time` or `end_time` whose instant has no UTC equivalent (an offset near year 1 or year 9999) | RES-CREATE-20 |
| 422 | validation list | list: unknown sort field or direction, unknown status, naive or bad timestamp, search over 200 characters | RES-LIST-3, RES-LIST-6, RES-LIST-8 |
| 422 | `<parameter> must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC` | list: a time bound whose instant has no UTC equivalent (an offset near year 1 or year 9999) | RES-LIST-8 |
| 422 | `<parameter> must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC` | calendar: a `range_start` or `range_end` whose instant has no UTC equivalent | RES-CAL-4 |
| 422 | validation list | calendar without `range_start` or `range_end`; internal route without the token header | RES-CAL-1, RES-INTERNAL-1 |
| 422 | validation list | provision-result callback whose `device_ids` is not a list of UUIDs; the row is unchanged | RES-DYN-7 |
| 422 | `Unknown purpose_category; allowed: <list>` | an unknown category on create, purpose-category PATCH, accept, or the list filter | RES-PURPOSE-1, RES-PURPOSE-10, RES-LIST-7 |
| 422 | `Device <id> not found in inventory`, with `missing_device_ids` beside it (400 on a PATCH) | create or edit names a device that does not exist or that the caller cannot see | RES-CREATE-8, RES-CREATE-9, RES-CREATE-23 |
| 422 | `All devices must share the same topology type. Found: ...` | create mixes physical and cloud devices | RES-CREATE-10 |
| 422 | `The following devices are not available: <names>` | create that starts now names a device not available | RES-CREATE-11 |
| 422 | `{"error": "topology_device_not_member", "device_ids": [...]}` | create leaves a canvas device unbooked | RES-TOPO-2 |
| 422 | `Topology has unreachable edges in the cabling graph: <edge> (<reason>), ...`, with `unreachable_edges` beside it | create on a topology with unreachable edges and no route problem | RES-TOPO-3 |
| 422 | `Topology failed validation (no details reported)` | cabling answered `valid: false` with no details | RES-TOPO-3 |
| 422 | `{"error": "topology_routing_intent_invalid", "invalid_routes": [...], "message": "..."}` | create on a topology with invalid routing intent | RES-TOPO-4 |
| 422 | `Template <id> not found in inventory`, with `missing_template_ids` beside it | a dynamic request names an unknown or hidden template | RES-DYN-1, RES-CREATE-23 |
| 422 | `The following templates are not dynamic templates: <names>` | a dynamic request names a non-dynamic template | RES-DYN-1 |
| 422 | `Hypervisor '<name>' is disabled; these dynamic templates cannot be booked until an admin enables it: <template names>` | a dynamic request names a template whose hypervisor is disabled | RES-DYN-10 |
| 422 | `The hypervisor of these dynamic templates no longer exists: <template names>` | the hypervisor a dynamic template names is gone | RES-DYN-10 |
| 422 | `Calendar window cannot exceed <N> days (requested ...)` | calendar window too wide | RES-CAL-2 |
| 503 | `Failed to contact inventory service: <label>` (`HTTP <status>` for an error status, else the exception's class name) | inventory unreachable or answering an error status on create, a PATCH that adds a device, or the dynamic template check | RES-CREATE-9, RES-PATCH-6, RES-DYN-1, RES-UPSTREAM-1 |
| 503 | `Inventory service returned an answer that could not be read` | inventory answered 200 on create, a PATCH that adds a device, or the dynamic template check with a body that does not parse or is not the declared shape | RES-CREATE-9, RES-PATCH-6, RES-DYN-1 |
| 503 | `Failed to contact inventory service while checking the hypervisor of a dynamic template` | the hypervisor check of a dynamic request cannot be answered | RES-DYN-10 |
| 503 | `Could not verify device visibility; reservations were not returned. Retry the request.` | non-admin calendar while the visibility lookup cannot be answered | RES-CAL-3 |
| 503 | `Could not verify device visibility; availability was not checked. Retry the request.` | non-admin `POST /availability` while the visibility lookup cannot be answered | RES-AVAIL-4 |
| 503 | `Could not verify the reservation owner's device access; the reservation was not changed. Retry the request.` | an admin's or superadmin's PATCH that adds a device to another user's reservation, or `PUT /{id}/fork/canvas` whose draft names a device not on it, or their `GET /{id}/owner-device-access` of another user's reservation, while the owner's role or visibility cannot be read | RES-PATCH-7, RES-FORK-4, RES-PATCH-16 |
| 503 | `Failed to reserve devices in inventory after retries` | the create-path inventory flip exhausted its attempts | RES-CREATE-15, RES-UPSTREAM-1 |
| 503 | `Cabling validation returned <status>` or `Failed to contact cabling service: <class>` | topology validation failed on create or PATCH, or fork validation on PATCH | RES-TOPO-6, RES-PATCH-8, RES-UPSTREAM-1 |
| 503 | `Cabling validation returned an answer that could not be read` | cabling answered topology validation on create or PATCH, or fork validation on PATCH, with a 200 whose body does not parse or is not the declared shape | RES-TOPO-6, RES-PATCH-8 |
| 503 | `Cabling validation did not say which revision of the topology it judged` | create names a revision, and cabling's answer names none it judged | RES-TOPO-8 |
| 503 | `Cabling device set returned <status>` or `Failed to contact cabling service: <class>` | a PATCH that changes the devices of an `ACTIVE` reservation, when cabling answers its number with anything but 204, cannot be reached, or does not answer within 5 seconds; nothing is changed | RES-FORK-27, RES-UPSTREAM-1 |
| 503 | `{"error": "fork_device_set_changed", "message": "The reservation's devices kept changing, so nothing was stored. Try again."}` | a fork save that three edits of the reservation's devices in a row outran | RES-FORK-28 |
| 503 | `{"error": "purpose_classification_disabled"}` | Classify now with the feature off | RES-PURPOSE-13 |
| 503 | cabling's JSON detail, or `Cabling service is unavailable` | cabling answered 5xx to a forwarded fork call, or a 2xx whose body does not parse or nests past 65 levels (the latter two are always the fixed wording) | RES-FORK-10 |
| 503 | `{"error": "fork_write_expired", "message": "The server took too long, so this attempt was not stored. Try again."}` | cabling refused a forwarded canvas write past its `apply_by` | RES-FORK-26 |
| 503 | `Cabling answered the save, but its answer could not be read; reload the fork to see whether the save was applied` | cabling answered a save with a 2xx whose body does not parse or nests past 65 levels | RES-FORK-10 |
| 503 | `Execution service is unavailable` | execution answered 5xx to a wiring call, or a 2xx whose body does not parse or nests past 63 levels | RES-FORK-18 |
| 503 | `Cabling fork-create returned <status>` | a lazy fork create was refused or failed | RES-FORK-5, RES-UPSTREAM-1 |
| 503 | `Failed to contact cabling service: <class>` or the execution equivalent | the upstream of a fork or wiring route is unreachable | RES-FORK-10, RES-FORK-18, RES-UPSTREAM-1 |
| 503 | `internal_api_token not configured; cannot reach cabling forks`, or `...; cannot reach execution` | a fork or wiring route while reservations has no internal token | RES-UPSTREAM-1 |
| 503 | `A service this request depends on is unavailable` | a create, PATCH, fork, or wiring route caught a `RuntimeError` that no rule words | RES-UPSTREAM-2 |

Codes that are success but do nothing: cancel on a finished reservation answers 204
(RES-CANCEL-3); release on a non-`ACTIVE` reservation answers 200 with the unchanged
reservation (RES-RELEASE-3); a provision result on a non-`PENDING_PROVISION`
reservation answers 200 with `applied: false` (RES-DYN-6); clearing the long-running
test of a reservation with none declared answers 200 and changes nothing (RES-LONGRUN-5).

## 10. Interactions with other services

Calls into this area are in section 7; events are in section 6.

Every body read from a peer goes through `herd_common.upstream_body.read_json_body`
(issue #1577). In the "On failure" column, a 200 that cannot be read means one whose
body does not parse (not JSON, not UTF-8, nested deeper than the decoder's recursion
limit, or holding `NaN`, `Infinity`, or a lone surrogate) or is not the declared shape
the row's rule names; it takes the same answer as
the row's other failures unless the row says otherwise.

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out | auth | `GET /internal/admins` (internal token, 5 s) | on an admin's PATCH that adds devices to another user's reservation, or fork canvas PUT naming a device not on it, or `GET /{id}/owner-device-access` of another user's reservation, whether the owner is an active admin or superadmin (RES-PATCH-7, RES-FORK-4, RES-PATCH-16) | Fail closed: 503 and nothing changed, a 200 that cannot be read and a missing internal token included (RES-PATCH-7, RES-FORK-4, RES-PATCH-16) |
| Out | inventory | `GET /device-groups/visible-devices` (caller's JWT) | non-admin visibility on create, on a PATCH that adds devices, and on the calendar; on an admin's PATCH that adds devices to another user's reservation, or fork canvas PUT naming a device not on it, or `GET /{id}/owner-device-access` of another user's reservation, whose owner is not an active admin or superadmin, the OWNER's visibility | Create and PATCH: the pre-check is skipped, and an invisible device being booked or added is still refused through the batch fetch below (RES-CREATE-8, RES-PATCH-7). An admin's add or draft for another owner: fail closed, 503 and nothing changed (RES-PATCH-7, RES-FORK-4), and the owner's device access read 503 (RES-PATCH-16). Calendar: fail closed, 503 and no rows (RES-CAL-3) |
| Out | inventory | `POST /devices/batch` (caller's JWT) | device existence, visibility, type, exclusivity, status on create and on a PATCH that adds devices; the names a removal's kept devices lack (RES-CREATE-24) | Fail closed: 503 on create and on a PATCH that adds devices, a 200 that cannot be read included (RES-CREATE-9, RES-PATCH-6); a removal is never refused for it; on a PATCH end-time extension every device is treated as exclusive |
| Out | inventory | `GET /templates/{id}` (caller's JWT) | dynamic template check | Fail closed: 503, a 200 that cannot be read included (RES-DYN-1) |
| Out | inventory | `GET /hypervisors/{id}/internal` (internal token) | the hypervisor of a dynamic template | 404: the booking is refused with 422. Anything else that is not a usable 200, a 200 that cannot be read included: fail closed, 503 (RES-DYN-10) |
| Out | inventory | `GET /devices/{id}/internal` (internal token) | exclusivity on release and scheduled activation; the type of a kept device the caller's batch left out, on a PATCH that adds devices | Fail toward exclusive: an unreadable device, a 200 that cannot be read included, is treated as exclusive, and its release is left to the next try (RES-HOLD-13); a 404 settles its release (RES-HOLD-5). For a kept device's type: 503 and nothing changed, and a 404 leaves it out (RES-PATCH-6) |
| Out | inventory | `POST /internal/devices/batch` (internal token), every device a live reservation has, 500 a call, once a tick | the held devices shown `AVAILABLE` (RES-HOLD-15) | Nothing is stored for the ones not read, one WARNING, and the next tick reads them; no answer at all ends the tick's status step |
| Out | inventory | `POST /devices/status/batch` (internal token), one call for every device of a transition that gets the same status (RES-HOLD-10) | set `RESERVED` or `AVAILABLE`, each from the other alone (`only_from`, INV-STATUS-14) and with a number (`write_number`, INV-STATUS-15, RES-HOLD-14) | Create path: three attempts then `FAILED`, the whole batch released, and 503 (RES-CREATE-15, RES-HOLD-11). Scheduled activation: three attempts then back to `PENDING`, the whole batch released. Releases: one attempt, logged, the change stands, and the sweep repeats it, one device a call (RES-HOLD-7, RES-HOLD-13); a 404 naming gone devices drops them and sends the rest (RES-HOLD-6). A PATCH's hold: after the commit, three attempts, logged, edit stands (RES-PATCH-10) |
| Out | cabling | `POST /topologies/{id}/validate/internal` (internal token) | topology connectivity, membership, routing intent | 404: treated as nothing to validate (RES-TOPO-5, and a stored version that is gone, RES-PATCH-8), or 409 when the booking names a revision (RES-TOPO-7). Other error, transport, a 200 that cannot be read, or one that names no revision when the booking does: fail closed, 503 (RES-TOPO-6, RES-TOPO-8) |
| Out | cabling | `POST /internal/forks/{id}/validate` (internal token) | whether an `ACTIVE` reservation has a fork, and the fork's lines for its new device set, on a device-set PATCH | 404: no fork, the topology is asked instead. Other error, transport, or a 200 that cannot be read: fail closed, 503 and nothing changed (RES-PATCH-8) |
| Out | cabling | `POST /internal/forks` (internal token) | fork create at activation, by the sweep, or lazily on read | Activation: three attempts; sweep: one try cancelled after 10 seconds, at most 5 reservations a tick in rotation (RES-FORK-14); both logged, reservation stays `ACTIVE`; a 409 or 422 is not retried within the call and is stored on the reservation, and its owner is told once (RES-FORK-23), and told once again when a later create succeeds (RES-FORK-25); a port claim is asked again by the sweep at its turn, every other 409 or 422 is final, whatever its body; a 2xx that cannot be read is one logged failure, not retried (RES-FORK-2, RES-FORK-21). Lazy read: a 409 or 422 stored the same way, 503 to the caller |
| Out | cabling | `GET`, `PUT`, `POST` on `/internal/forks/{id}/...` (internal token) | the forwarded fork routes | 4xx relayed with its JSON detail, else `Cabling request failed`; 5xx and transport 503; a 2xx that does not parse or nests past 65 levels 503, any other 2xx relayed (RES-FORK-10) |
| Out | cabling | `POST /internal/forks/{id}/archive` (internal token) | freeze the as-built record | Three attempts, logged; the sweep retries every tick while cabling reports the fork `ACTIVE` |
| Out | cabling | `PUT /internal/forks/{id}/device-set` (internal token, 5 s) | the number of the device set an edit of an `ACTIVE` reservation is about to commit | Fail closed: 503 and nothing changed (RES-FORK-27) |
| Out | cabling | `POST /internal/forks/{id}/prune-devices` (internal token) | release removed devices' wiring | Retried by the pending-prune marker every tick until converged or terminal; a 2xx that cannot be read, or a 404 other than `Fork not found`, keeps the marker (RES-FORK-16) |
| Out | cabling | `GET /internal/forks` (internal token, paged by 200, at most 200 pages, 60 seconds in all) | sweep's active-fork listing | The tick's archive, heal, and missing-fork steps are skipped, a 200 that cannot be read, a repeated fork, a listing not ended within 200 pages, and one past 60 seconds included (RES-FORK-15) |
| Out | execution | `GET /internal/reservations/{id}/wiring-status`, `POST .../wiring/retry` (internal token, 30 s) | wiring proxies | 4xx relayed with its JSON detail, else `Execution request failed`; 5xx and transport 503; a 2xx that does not parse or nests past 63 levels 503, any other 2xx relayed (RES-FORK-18) |
| Out | ai-orchestrator | `POST /internal/classify-purpose` (internal token, `PURPOSE_CLASSIFY_TIMEOUT_SECONDS`) | purpose suggestion | Never raises; outcome classes in RES-PURPOSE-6 and RES-PURPOSE-7. A 200 whose body does not parse (not JSON, not UTF-8, or nested deeper than the decoder's recursion limit) or is not a usable suggestion is `failed`: one attempt, nothing stored, the tick continues (RES-PURPOSE-7); a 403 whose body does not parse is `forbidden` (RES-PURPOSE-6) |
| Out | NATS | `HERD_RESERVATIONS` via the outbox relay | lifecycle events (section 6) | Events wait in the outbox until a NATS connection exists (at-least-once, RES-EVENT-4) |
| In | NATS | `HERD_EXECUTION` (`herd.execution.*`), durable `reservations-execution-activity`, on its own connection | execution's `device.activity` events into the activity ledger (RES-ACTIVITY-6), and its `provision.progress` events onto the reservations that wait for instances (RES-PROGRESS-1) | A connect or setup that fails is retried in the background (OPS-NATS-16); events wait on the stream up to its max age. A payload the contract refuses is dead-lettered to `herd.execution.dlq.reservations` on its first delivery; a database error is retried with the `NATS_NAK_BACKOFF_SECONDS` delay and dead-lettered at the fifth delivery |
| In | NATS | `HERD_INVENTORY` (`herd.inventory.*`), durable `reservations-inventory-activity`, on the same connection as the durable above | inventory's `device.activity` events, one per committed config version, into the activity ledger, attributed by device and time (RES-ACTIVITY-3, RES-ACTIVITY-6) | As the row above; the dead-letter subject is `herd.inventory.dlq.reservations`. While inventory has not declared the stream, the runtime's stream check creates it with no max age (OPS-NATS-5) |

Utilization reporting additionally calls inventory, auth, execution, and cabling; it
belongs to `operations-and-observability.md`.

## 11. Configuration

All are reservations-service environment variables; [ENV_VARS.md](../ENV_VARS.md) has
the full list.

| Setting | Default | Effect |
|---|---|---|
| `EXPIRATION_INTERVAL_SECONDS` | `60` | Expiration loop period (the dev and test override pins `5`); at least `1` |
| `RESERVATION_START_GRACE_SECONDS` | `300` | Past-start tolerance, and the scheduled versus immediate boundary; `0` allows no grace; a negative value stops startup |
| `RESERVATION_MAX_DURATION_SECONDS` | `2592000` | Longest window at create and at a PATCH of `end_time`; `0` disables; a negative value stops startup |
| `RESERVATION_MAX_START_AHEAD_SECONDS` | `31536000` | Latest start at create, as seconds after now (365 days); `0` disables; a negative or non-integer value stops startup |
| `PROVISION_TIMEOUT_SECONDS` | `900` | The longest silence about a reservation's instances (RES-SWEEP-6), and the longest a physical-only row stays stranded (RES-SWEEP-7); `0` disables both; a negative value stops startup |
| `PROVISION_QUEUE_LIMIT_SECONDS` | `86400` | The longest execution's work on other events keeps a reservation waiting for its instances (RES-PROGRESS-2); below `1` stops startup |
| `EXPIRY_REMINDER_LEAD_SECONDS` | `3600` | Reminder lead window; `0` disables; a negative value stops startup |
| `CALENDAR_MAX_SPAN_DAYS` | `366` | Widest calendar window; `0` disables; a negative value stops startup |
| `PURPOSE_CATEGORIES` | `qa_regression,support_case_replication,feature_development,customer_demo_poc,training,performance_benchmark,other` | Category list, comma-separated |
| `PURPOSE_CLASSIFY_INTERVAL_SECONDS` | `60` | Purpose loop period (the dev and test override pins `5`; the AI mock stacks of the gates, CI, and the nightly pin `86400`, issue #1408; the stack a successful `make everything` leaves up runs the override's `5`, after `_gate-purpose-drain` has classified on the mock, and dismissed, every ended reservation it found with no suggestion; a reservation that had not ended when `_gate-purpose-check` read is classified by `.env`'s provider when it ends, issue #2076); at least `1` |
| `PURPOSE_CLASSIFY_BATCH_SIZE` | `20` | Rows classified per tick; at least `1` |
| `PURPOSE_CLASSIFY_MAX_ATTEMPTS` | `3` | Per-row attempt cap for the sweep; at least `1` |
| `PURPOSE_CLASSIFY_TIMEOUT_SECONDS` | `30.0` | Per-call classifier timeout; finite and above `0` |
| `NATS_STREAM_MAX_AGE_SECONDS` | `604800` | `HERD_RESERVATIONS` retention; `0` means no cap; a whole number from `0` to `9223372036` |
| `NATS_ACK_WAIT_SECONDS` | `30` | The activity consumer's `ack_wait`; its in-progress heartbeat runs at half of it; at least `2` (RES-CONFIG-1) |
| `NATS_NAK_BACKOFF_SECONDS` | `1,5,15,60,120` | The activity consumer's NAK delays, delivery *n* failing waits entry *n* (the last past the end); a value that is not a comma-separated list of whole numbers of `0` or more stops startup (OPS-NATS-17) |
| `INTERNAL_API_TOKEN` | empty | Service-to-service token; empty disables every inventory status write, fork call, and archive |

- **RES-CONFIG-1.** Each numeric setting the reservations service declares has a lower
  bound, and a value below it, a value above the upper bound of one of the two settings
  named below that have one, or one that is not a number of the setting's type, stops
  the service at startup: loading `Settings` raises, and the error names every refused
  setting and never the refused value or any other variable of the environment (issue
  #1736). At least `1`:
  `EXPIRATION_INTERVAL_SECONDS`, `PURPOSE_CLASSIFY_INTERVAL_SECONDS`,
  `PURPOSE_CLASSIFY_BATCH_SIZE`, `PURPOSE_CLASSIFY_MAX_ATTEMPTS`. At least `0`, where
  `0` keeps the meaning the table above gives it: `EXPIRY_REMINDER_LEAD_SECONDS`,
  `PROVISION_TIMEOUT_SECONDS`, `RESERVATION_START_GRACE_SECONDS`,
  `RESERVATION_MAX_DURATION_SECONDS`, `RESERVATION_MAX_START_AHEAD_SECONDS`,
  `CALENDAR_MAX_SPAN_DAYS`, and `UTILIZATION_MAX_SPAN_DAYS`
  (`operations-and-observability.md`). At least `2`: `NATS_ACK_WAIT_SECONDS` (the shared
  `validate_ack_wait_seconds`, OPS-NATS-10). Finite and above `0`:
  `PURPOSE_CLASSIFY_TIMEOUT_SECONDS`. `NATS_STREAM_MAX_AGE_SECONDS`,
  `OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_BATCH_SIZE`, and `OUTBOX_RETENTION_SECONDS`,
  which execution reads from the same variables, are bounded in `herd_common` by types
  both services declare, so a value either refuses stops both (issue #1762;
  `operations-and-observability.md`, OPS-NATS-3 and OPS-OUTBOX-15): a whole number from
  `0` to `9223372036` for the stream max age, at least `1` for the batch size, finite and
  at least `0.01` for the tick, and finite from `0` to `62135596800` for the retention.
  Those two upper bounds are representation limits: the stream max age's nanoseconds fit
  the broker's 64-bit duration, and the retention keeps the prune cutoff a valid date at
  any current time from 1970 on. No other setting has an upper bound, so a value written
  in the wrong unit (milliseconds for seconds, say) is taken as written (issue #1763). \
  Enforced in: `services/reservations/app/config.py` (`Settings`); `services/common/herd_common/jetstream.py` (`validate_ack_wait_seconds`); `services/common/herd_common/internal_client.py` (`UpstreamTimeoutSeconds`); `services/common/herd_common/outbox.py` (`OutboxBatchSize`, `OutboxRelayTickSeconds`, `OutboxRetentionSeconds`); `services/common/herd_common/jetstream.py` (`StreamMaxAgeSeconds`); `services/common/herd_common/base_settings.py` (`HerdBaseSettings`) \
  Pinned by: `services/reservations/tests/test_settings_bounds.py` (`test_every_numeric_setting_is_classified`, `test_the_guard_counts_a_numeric_setting_of_every_shape`, `test_the_guard_does_not_count_a_setting_that_is_not_a_number`, `test_a_value_outside_the_bound_stops_settings_from_loading`, `test_a_value_inside_the_bound_is_taken_as_written`, `test_the_default_is_inside_the_bound`, `test_the_service_does_not_start_and_names_every_refused_setting`, `test_the_service_starts_with_every_setting_at_its_lower_bound`, `test_the_service_starts_with_every_setting_at_its_last_accepted_value`, `test_the_service_starts_with_the_defaults`); `services/reservations/tests/test_activity_consumer.py` (`test_an_ack_wait_below_two_refuses_without_the_value`); `tests/unit/test_outbox_settings_wiring.py` (`test_every_reader_declares_each_variable_with_the_shared_type`)

Fixed in code, not configurable: three attempts with 0.5 s initial delay doubling to a
5 s cap for inventory flips, fork create, prune, and archive; 20 s timeout for topology
validation and fork save; 10 s for other inventory and cabling calls; 5 failed ticks
before the missing-fork backstop gives up; 20 pending prunes per tick; a release tried once by
the path that ends a hold, then by the sweep, for 30 seconds or 20 refused tries a tick and
1,440 refused tries in all (RES-HOLD-13).

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/reservations/tests/` (in-memory SQLite; `test_availability_runs.py` compares the shared window-conflict helper with a brute-force reading of random ledgers); `frontend/src/test/components/LongRunningSection.test.tsx`, `frontend/src/test/lib/windowConflict.test.ts`, `frontend/src/test/api/reservations.test.tsx`, `frontend/src/test/components/EditDevicesModal.test.tsx`, `frontend/src/test/components/CreateReservationModal.test.tsx`, `frontend/src/test/components/ReservationStatusTab.test.tsx`, `frontend/src/test/components/AICommitDialog.test.tsx` (the availability check and the window-conflict 409 in the dialogs, RES-AVAIL-8 and RES-CONFLICT-8: the request builders, the answer checks of shape, window, and one entry per device asked, a read that fails whole when one of its requests fails, the status region the answer is announced in, the busy row's accessible name, no holder in the markup, no answer from a previous window, and no request from a closed AI commit dialog), `frontend/src/test/lib/reservationStatus.test.ts`, `frontend/src/test/lib/reservationBulk.test.ts`, `frontend/src/test/lib/reservationFilters.test.ts`, `frontend/src/test/lib/activity.test.ts`, `frontend/src/test/pages/ReservationsPageActivity.test.tsx`, `frontend/src/test/components/ActivitySection.test.tsx` (the activity figure's wording, the list column, and the Details tab, RES-ACTIVITY-12) | Advisory locks and `SKIP LOCKED` are no-ops on SQLite, so concurrency below the status CAS is not exercised here |
| Functional (through the service API) | `services/reservations/tests/test_reservations.py`, `test_fork_endpoints.py`, `test_dynamic_requests.py`, `test_reservation_list_filters.py`, `test_start_ahead_bound.py`, `test_availability_routes.py`, `test_activity_route.py`, `test_instance_device_holds.py` (the instance hold and the provision result's gate), `test_exclusive_flip_report.py`, `test_one_connection_at_a_time.py`, `test_device_set_change_sight.py` (an edit of a reservation that holds a device hidden from the caller: its device set, and a later end by caller, sight, kind of device, and what each read of inventory answers), `test_activity_surfaces.py` (httpx against the app; the list's figures and the report's activity section, with a brute-force check of each against the definition), `test_activity_consumer.py` (the activity consumer's settlement through the shared runtime's settling), `test_device_status_batch_client.py` (the routes and the status writes against a stateful all-or-nothing inventory fake under respx), `test_owed_release.py` (every way a hold ends with inventory away, the sweep, and a booking after it, on the same fake); the `*_live_pg.py` suites against a real Postgres: `test_reservation_status_cas_live_pg.py` (the long-running declaration against a release and a PATCH among its races), `test_reservation_sort_live_pg.py`, `test_reservation_list_filters_live_pg.py`, `test_sweep_claim_cancel_race_live_pg.py`, `test_reservation_patch_race_live_pg.py`, `test_reservation_patch_end_time_live_pg.py`, `test_pending_fork_prune_live_pg.py`, `test_purpose_suggestion_reset_live_pg.py`, `test_availability_live_pg.py`, `test_reservation_booking_race_live_pg.py`, `test_activity_ledger_live_pg.py`, `test_owed_release_live_pg.py` | The live suites run in the `make master` and `make everything` gates |
| Integration (running stack) | `tests/integration/test_reservation_lifecycle.py`, `test_reservation_patch.py`, `test_reservation_start_ahead.py`, `test_reservation_list_filters.py`, `test_provisioning_failed.py`, `test_device_status_batch.py`, `test_owed_release_live.py`, `test_dynamic_resources.py`, `test_reservation_fork_flow.py`, `test_device_set_patch_wiring.py`, `test_device_set_change_sight.py`, `test_extension_by_own_record.py`, `test_purpose_category_flow.py`, `test_purpose_review_flow.py`, `test_reservation_long_running.py`, `test_reservation_availability.py`, `test_reservation_activity.py` | `test_overlapping_reservation_is_rejected` accepts 409 or 422; the purpose review flow needs an AI provider and never runs in CI |
| Stress and load | `tests/load/locustfile.py` (`ReservationUser`: list, calendar, availability of every listed device over a week, create, release, a three-device create and release, `create_and_release_several`, the activity read, `read_activity`, a 500-row admin list with its activity figures, `list_a_page_of_500_with_activity`, and a year-long utilization report, `read_a_year_of_utilization`; `ReservationEditor`: device-set changes and later end times on a booking of three devices, `book_edit_and_release`); `services/reservations/tests/test_activity_ledger_live_pg.py` (the activity consumer's per-event write, CPU time of the test process at 1,000 and 10,000 events, the write's plans on a dense ledger, and the plans of the list's and the report's ledger reads on it) | Create contention on one device is intended; no load test covers the sweep, the purpose category, the long-running routes, the wiring retry, or the fork routes; the edits of `ReservationEditor` are of devices few others book, so the cost of the device locks a PATCH extension takes (RES-CONFLICT-4) under contention is not measured, and their rows have no p95 budget until five stored nightlies recorded them; the activity read's row, the 500-row list's, and the year-long report's run too rarely in one minute for a p95 budget, and no stack carries a year of ledger rows for 500 devices, so that volume is measured only by plan shape on the live suite's dense ledger |
| Browser end-to-end | `tests/e2e/test_reservations.py`, `test_reservation_cancel_ui.py`, `test_reservation_detail.py`, `test_reservations_bulk_playwright.py`, `test_reservations_filters_playwright.py`, `test_reservations_sort_playwright.py`, `test_reservation_long_running_playwright.py`, `test_reservation_device_pages_playwright.py` (the holder opens their instance's page from the dialog), `test_live_edit_reservation_topology.py`, `test_live_edit_hidden_kept_device_playwright.py`, `test_extend_hidden_kept_device_playwright.py`, `test_reservation_availability_playwright.py` (a device booked later in the window, busy in Edit devices and the create dialog), `test_reservation_activity_playwright.py` (an execute shown in the list, the Details tab, and the Reporting page) | E2E runs nightly and in the `make master` and `make everything` gates, not per pull request |

Not run for this document: nothing here was checked against a running stack. The
live-Postgres suites, the integration suite, and the browser suite were read, not run.
The purpose classification integration test needs an AI provider and never runs in CI,
so RES-PURPOSE-5 to RES-PURPOSE-8 are proven by unit tests only. That a health poll
stages no activity event (`device-configuration.md`, CFG-RUN-11) is pinned at unit
level only, by `services/execution/tests/test_health_poll_audit.py`
(`test_poll_runs_are_audited_as_the_nil_user`, which counts every outbox row a poll
stages) and `services/execution/tests/test_run_activity_events.py`
(`test_a_run_stages_one_event_exactly_when_its_initiator_is_counted` for `health_poll`),
and not at integration level: a new device that is not booked can wait about
`HEALTH_POLL_REGISTRY_REFRESH_SECONDS` (300 s by default) for its first poll, longer
than an integration test's bound.

## 13. Known limits and gaps

### Open defects

- Issue #1965, found in the review of #1952 (RES-CONFLICT-4): every booking writer
  reads which of its devices are exclusive from inventory before it takes their locks,
  so a device that becomes exclusive between one writer's read and its lock can be
  judged shared by that writer and end up held by two reservations over overlapping
  windows. By the issue's option 2 this is detected, not prevented: the writer reads
  the flags again as its last step, after its commit, and logs the pair
  (RES-CONFLICT-10). A template set
  exclusive while its devices already hold overlapping bookings from when they were
  shared gives the same state with no writer involved, and nothing refuses or reports
  that change.
- Issue #2635: a fork refusal that is stored after another step of the same reservation has
  made the fork is kept all the same, and the owner is told that the wiring is not set up.
  For a reservation with a topology the sweep clears it once it finds the fork in cabling's
  list (RES-FORK-21).

### Limits by decision

- An admin or superadmin may edit, release, and cancel any user's reservation (RES-PATCH-2,
  RES-RELEASE-2, RES-CANCEL-6, issue #2164) but may not read one they do not own by id
  (RES-VIEW-2), and adds to another user's reservation, or to its fork's draft, only
  devices that user can see; an owner who is an active admin or superadmin sees every
  device (RES-PATCH-7, RES-FORK-4). Recorded in [ROLES.md](../ROLES.md) (the reservations
  rows of the endpoint matrix and the notes under it).
- The same refusal answers 422 on create and 400 on PATCH (missing device, mixed types,
  unavailable device, unreachable edges, canvas device not booked). ROLES.md records the
  split for the canvas membership refusal (section "Reservation Topology Fork"); the
  router maps every other PATCH refusal of that kind the same way.
- A cabling 404 during topology validation is treated as nothing to validate when the
  booking names no revision (RES-TOPO-5), recorded at the 404 branch of `_validate_topology_connectivity`. The
  topology delete guard of issue #977 bounds it: a topology a `PENDING`,
  `PENDING_PROVISION`, or `ACTIVE` reservation references cannot be deleted, so the 404
  arises only for a topology deleted before the booking is submitted, and that booking's
  fork is an empty canvas.
- A bulk action counts a row the backend answers 200 or 204 for without acting as a
  success (RES-BULK-2). Issue #843 chose per-row calls that the backend's status
  compare-and-swap decides; the page skips finished rows before sending, so this only
  happens to a row that changed after the list loaded.
- The final fork refusal set and the missing-fork give-up counters live in process
  memory and reset on restart (RES-FORK-2, RES-FORK-14), so a final refusal is asked
  once more after a restart; the stored refusal (RES-FORK-21) is what the user sees and
  survives the restart. A port claim is asked at its turn in the backstop's rotation
  instead and is never in the set. The rotation's record of when each reservation was
  last asked also lives in process memory, so after a restart every waiting reservation
  counts as never asked. Recorded in issue #448 (item 1) and the comments on
  `_fork_membership_refused` and `_FORK_BACKSTOP_MAX_ATTEMPTS`.
- A reservation whose stored refusal is a port claim is never given up on by the
  missing-fork backstop: a create that fails (not a refusal) is asked again at each of
  its turns and logged at ERROR each time, for as long as the reservation is `ACTIVE`
  (RES-FORK-2), because its owner is told HERD keeps trying. Its cost is bounded by the
  backstop's batch and deadline (RES-FORK-14), not by a count. Recorded in the docstring
  of `_backstop_missing_forks`.
- A cabling refusal of a lazy fork create (409) reaches the user as 503 (RES-FORK-5);
  the refusal is stored on the reservation and answered as `wiring_refusal`
  (RES-FORK-21). Recorded in the docstring of `_lazy_create_reservation_fork`, which
  keeps the generic error mapping on purpose.
- The answer to a create that activates a reservation at once carries the row as it was
  committed before the fork create, so a refusal recorded by that create shows as
  `wiring_refusal` on the next read of the reservation, not in the create's answer
  (RES-FORK-21).
- A device's status is written after the change it follows, so it is behind for a moment, and
  after an outage of inventory until the next tick (RES-HOLD-13, RES-HOLD-15). The row conflict
  check prevents a double booking meanwhile. What nothing puts right:
  - a device an admin sets `RESERVED` by hand that no reservation has stays so, by decision
    (below); one set so while its release is owed is released;
  - a device whose template is made shared while a reservation has it is not written any more
    (RES-HOLD-2), so it stays `RESERVED` after that reservation;
  - a write that an earlier release of reservations sent has no number (INV-STATUS-15), so
    one that inventory applies late lands. An `AVAILABLE` is found by the next tick; a
    `RESERVED` with no holder is not. That takes a write under way at the moment the old
    process is replaced. The query of `docs/OPERATIONS.md`, "Devices left RESERVED with no
    reservation", finds the device;
  - a write under way when this database is restored from a backup, or the table of the
    numbers dropped, can have a higher number than the writes after it, so it can land late
    in the same way, and the same query finds the device;
  - a device that one of the two schemas, restored from an older backup than the other,
    shows `RESERVED` for a reservation the other does not have, or has ended. The same query
    finds it.
- Beside an inventory of an earlier release, which does not judge the number, a late write can
  still land. Reservations sees that in the answer (`device_status_write_unconfirmed`), keeps
  every release owed, and writes it again, and the statuses are right for good once inventory
  is upgraded. Those tries count as refused ones, 20 a tick, so with N releases owed each has
  its turn every ceil(N / 20) ticks: every tick for up to 20, every 25th for 500. A device a
  late write left wrong, or whose release inventory did not take, is put right at its turn.
  1,440 tries end a debt, a day at the default interval with 20 or fewer owed.
- A scheduled reservation starts on a device that an admin has `MAINTENANCE` or `OFFLINE`, as
  it always has, and is `ACTIVE` with a device out of use; the status now stays the admin's
  (RES-HOLD-14), while a booking that starts now is refused for such a device (RES-CREATE-11).
  Whether it should start at all is open.
- A device that an outage before migration 0028 left `RESERVED` is not found by itself; the
  same query lists it. Comparing inventory's `RESERVED` devices with the live holders on
  every tick would find it, and was not chosen (issue #2384): it cannot tell such a device
  from one an admin set by hand, or from one a create has not committed yet.

- The AI commit's window refusal reaches its dialog as the relayed sentence alone, with
  no `conflicts`: issue #1939 left the AI commit path unchanged, so that dialog names no
  free time on a refusal and relies on its availability check before the commit
  (RES-CONFLICT-8, RES-AVAIL-8).
- `POST /availability` names the holding reservations to admins only, although the
  calendar shows a non-admin the whole reservation, owner name included, when every
  device of it is visible to them (RES-AVAIL-5, RES-CAL-3). The narrower default is issue
  #1939's (open question 1); aligning the two is the owner's decision.
- A row that ended from `PENDING` (cancelled before activation, or failed because its
  window elapsed before activation) held nothing in inventory (RES-HOLD-1), but the
  utilization report still counts it from `start_time` to the earlier of `end_time` and
  `ended_at` when the report's `status` list includes `CANCELLED` or `FAILED`: zero for a
  cancel before the window opened, the hours up to the cancel for one after, and up to
  `end_time` for an elapsed-window failure. The default report counts only `COMPLETED`
  rows (OPS-REPORT-3). Telling these rows apart needs the status the row left, which is
  not recorded. Recorded with issue #1938 (its open question 2, the default taken).
- `ended_at` on a row that ended before migration 0023 is its `purpose_classify_requested_at`,
  written in the same transaction as the transition that ended the row, if that
  transition stamped when it ran, and otherwise later, by the admin backfill. It is the
  real end for a release, a cancel, a failed provision result, a sweep auto-complete, or
  a sweep dynamic timeout failure from 2026-09-04 (commit 8461ddf3) on, a sweep
  elapsed-window failure from 2026-09-30 (#898, when that transition was added) on, and
  a create-path inventory-flip failure only from 2026-10-07 (#996) on; on any other
  ended row a stamp came from the backfill and is later than the real end. An ended row
  with no stamp is null and the report counts it to `end_time`. The report's minimum
  with `end_time` keeps a late stamp from adding hours. A reservation released or
  cancelled early before 2026-09-04 therefore has no recorded real end and counts its
  whole booked window, or up to the backfill's stamp where the backfill ran before that
  window ended. Recorded in the docstring of migration 0023.
- The activity ledger has no backfill: the outboxes prune published rows after seven
  days and the streams keep seven days, and no `device.activity` event was staged before
  the release that added it, so the figures start at the ledger start, which every
  answer gives as `since` (RES-ACTIVITY-7). A reservation that ended before it is not
  measured. Recorded with issue #1944.
- The v1 facade (`integration.md`) does not carry `ended_at`; its reservation view is
  frozen and adding the field is a decision of its own (issue #1938, open question 3).
- The v1 facade does not carry `wiring_refusal` (RES-FORK-21) either, for the same
  reason: its reservation view is frozen.

### Rules with no test

None: every rule names a test.
