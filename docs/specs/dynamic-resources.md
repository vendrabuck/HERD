# Dynamic resources specification

| | |
|---|---|
| Area prefix | `DYN` (used in rule identifiers, for example `DYN-CREATE-1`) |
| Last full review | 2026-10-06 |
| Owning services | execution (`services/execution/`: the `provision_requested` handler, the `dynamic_instances` ledger, teardown, the recipe result rules); the booking surfaces in `frontend/` |
| Other services involved | reservations (the `reservation_dynamic_requests` rows, the `provision_requested` event, the provision-result callback, the timeout backstop), inventory (dynamic templates, the hypervisor registry, the internal device create and delete routes, recipe packages), secrets (the hypervisor credential), the Hypervisor recipe driver run in execution's sandbox |
| Design records | [ADR 0004](../design/0004-dynamic-resources.md) |
| Related guides | [USER_GUIDE.md](../USER_GUIDE.md) (Dynamic resources), [TOPOLOGY_EDITOR.md](../TOPOLOGY_EDITOR.md), [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md), [DRIVERS.md](../DRIVERS.md) (Hypervisor driver contract), [TROUBLESHOOTING.md](../TROUBLESHOOTING.md) (`dynamic_instance_keyed_destroy_failed`), [ROLES.md](../ROLES.md), [ENV_VARS.md](../ENV_VARS.md) |

This document depends on four others. The reservation status machine, the dynamic
request validation at booking, the provision-result callback, and the timeout backstop
are specified in `reservations.md` (rules RES-DYN-1 to RES-DYN-9, RES-SWEEP-6,
RES-SWEEP-8, RES-STATUS-1). The shared event consumer (corroboration gate, heartbeat,
NAK schedule, dead-letter queue) is specified in `provisioning-and-wiring.md` (rules
WIRE-GATE-1 to WIRE-GATE-5, WIRE-CONSUME-6, WIRE-CONSUME-9 to WIRE-CONSUME-13,
WIRE-DISPATCH-2, WIRE-DISPATCH-3). Dynamic templates and the hypervisor registry are in
`inventory.md`, and so are the two inventory routes that materialize and delete an
instance device, `POST /devices/internal` and `DELETE /devices/{device_id}/internal`
(rules INV-DYN-1 to INV-DYN-9, INV-DEL-9, INV-INT-1, INV-STATUS-3); this document
specifies only what execution sends them and how it treats each answer. The driver
sandbox, driver loading, and the package validator's dry run are in
`device-configuration.md`. This document specifies only what is particular to dynamic
instances.

## 1. Purpose

Some lab resources do not exist until someone books them: a virtual machine or a
container that a hypervisor creates for one reservation and destroys when it ends. A
user books such an instance from a dynamic template; HERD runs the template's recipe
against the registered hypervisor, records the instance in a ledger, adds it to
inventory as a device the reservation holds, and destroys it when the reservation
ends. This area does not place instances across hypervisors, enforce capacity or
quotas, network instances to each other, or let a live reservation gain new instances.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). Rules beyond role are numbered in
section 8.

| Actor | May | May not |
|---|---|---|
| User | Book a dynamic template visible to them (DYN-REQ-9) on a new reservation, alone or with devices (DYN-REQ-6); see the booked requests on their reservation; see and keep the instance device their own live reservation holds (DYN-DEVICE-10); plan instances as canvas placeholders | Change a reservation's dynamic requests after booking (DYN-REQ-3); see or book a dynamic template whose hypervisor names no device group they hold a permission on; book a template whose hypervisor is disabled (DYN-REQ-10); create a template or register a hypervisor |
| Admin | Everything a user may; author dynamic templates and register hypervisors (`inventory.md`) | Create a dynamic instance device through the admin device routes (`inventory.md`, INV-DYN-8) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Execution: create and delete instance devices in inventory (section 7), read templates, hypervisors, and secret values, post the provision result | Delete a non-dynamic device through the internal delete route (`inventory.md`, INV-DYN-7) |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Dynamic template | A template with `template_type` `dynamic`, naming a recipe driver (`driver_id`) and a hypervisor (`hypervisor_id`); its fields are instance parameters | inventory | `device_templates` (`inventory.md`) |
| Hypervisor | A registered endpoint with a type string and a bare `secret_id` into the secrets service | inventory | `hypervisors` (`inventory.md`) |
| Recipe | A driver package whose connection type is `Hypervisor` | inventory (stored), execution (run) | driver package storage |
| Dynamic request | One requested instance on a booking. Its `id` is the request id; `template_id` is a bare inventory id | reservations | `reservation_dynamic_requests` (`ReservationDynamicRequest` in `services/reservations/app/models/reservation.py`) |
| Request id | The dynamic request's `id`, minted once at booking. Execution keys ledger idempotency and inventory keys device-create idempotency on it; the recipe names the instance from it | reservations | as above |
| Ledger row | Execution's record of one instance: `request_id` (unique), `reservation_id`, `template_id`, `hypervisor_id`, `device_id` (null until materialized), `instance_ref` (null until the recipe returns one), `status`, `error`. All ids are bare, no foreign key. No code path at this commit writes a non-null `error` | execution | `dynamic_instances` (`DynamicInstance` in `services/execution/app/models/dynamic_instance.py`) |
| Instance ref | The hypervisor-side identity `create_instance` returned (for example a VM id) | the hypervisor, recorded by execution | `dynamic_instances.instance_ref` |
| Instance device | The inventory device an instance is materialized as: `CLOUD`, created `RESERVED`, carrying `request_id` | inventory | `devices` |
| Keyed destroy | `destroy_instance` called with `instance_ref=None` and `HERD_request_id` in the context; the recipe finds the instance by the name it derives from the request id | execution (caller), recipe (implementer) | none |
| Placeholder | A canvas node standing for N instances of one dynamic template; never persisted | frontend | the editor's in-memory store |

## 4. State model

This section covers the ledger row's status in execution. The reservation's own
statuses, including how dynamic requests hold a reservation in `PENDING_PROVISION`, are
in `reservations.md` (RES-DYN-4 to RES-DYN-9, RES-SWEEP-6).

**Statuses.**

- `CREATING`: a create was started; an instance may or may not exist. `instance_ref` is
  set once the recipe returned one, and `device_id` once inventory answered with the
  instance's device. A `CREATING` row that names no device says nothing about whether
  inventory has one (DYN-DESTROY-18).
- `ACTIVE`: the instance exists and is materialized as the row's device.
- `DESTROYED`: the recipe destroyed the instance, or confirmed none exists, and any
  device was deleted. Terminal.

`CREATING` and `ACTIVE` are the live statuses (`LIVE_STATUSES`).

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `CREATING` | `provision_requested` handler (`insert_or_get_creating`) | no row with this request id | nothing | DYN-LEDGER-1, DYN-LEDGER-2 |
| `CREATING`, `ACTIVE` | same status, `instance_ref` recorded | `provision_requested` handler (`set_instance_ref`) | row live | nothing | DYN-LEDGER-3 |
| `CREATING`, `ACTIVE` | same status, `device_id` recorded | `provision_requested` handler, and a teardown that found a device the row does not name (`record_device`) | row live | nothing | DYN-LEDGER-10 |
| `CREATING`, `ACTIVE` | `ACTIVE` | `provision_requested` handler (`mark_active`) | row live | nothing | DYN-LEDGER-4 |
| `CREATING`, `ACTIVE` | `DESTROYED` | teardown on a terminal or `updated` event (`mark_destroyed`) | row live, and `instance_ref` and `device_id` equal what teardown read | nothing | DYN-LEDGER-5, DYN-LEDGER-8 |
| `CREATING` | `DESTROYED` | `provision_requested` handler, its hold read (`retire_unstarted`) | row `CREATING` with no `instance_ref` and no `device_id`, and the hold read found the template or the row's hypervisor gone | nothing | DYN-HOLD-4 |
| `DESTROYED` | anything | nothing | none | nothing | DYN-LEDGER-6 |

Execution publishes no event for any ledger transition.

**Concurrency.** The database is the arbiter. A duplicate insert loses on the unique
`request_id` (DYN-LEDGER-2). Every later write is a compare-and-swap `UPDATE` that
reports whether it matched one row, and a writer that loses acts on that result: a
create that loses undoes what it made (DYN-COMP-1, DYN-COMP-2), and a teardown that loses
re-reads the row and tears down what it now holds (DYN-DESTROY-14). No row lock is
taken in execution's schema, and none of these writes is retried blindly. The create's
hold read (DYN-HOLD-3) takes shared row locks in inventory's schema, on the template and
the hypervisor a row names, through an inventory route.

**Rules.**

- **DYN-LEDGER-1.** A create inserts a `CREATING` row for its request id; when a row
  already exists, in any status, that row is returned unchanged and nothing is inserted. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`insert_or_get_creating`, `get_by_request_id`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_ledger_insert_is_idempotent_on_request_id`)
- **DYN-LEDGER-2.** A concurrent insert of the same request id that fails the unique
  constraint rolls back and returns the winner's row; if that re-read finds no row, the
  integrity error is raised. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`insert_or_get_creating`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_insert_or_get_creating_concurrent_race_returns_winner_row`, `test_insert_or_get_creating_reraises_when_no_row_found_after_integrity_error`)
- **DYN-LEDGER-3.** Recording an `instance_ref` is a compare-and-swap that matches only
  a live row; it returns true when it wrote, and false, writing nothing, for a
  `DESTROYED` or absent row. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`set_instance_ref`, `LIVE_STATUSES`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_ledger_cas_refuses_destroyed_row`, `test_ledger_cas_wins_on_creating_row`, `test_set_instance_ref_is_noop_for_unknown_request_id`)
- **DYN-LEDGER-4.** Marking a row `ACTIVE` writes `device_id`, `instance_ref`, and the
  status, and is a compare-and-swap with the same live-row guard and return value as
  DYN-LEDGER-3. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`mark_active`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_ledger_cas_wins_on_creating_row`, `test_ledger_cas_refuses_destroyed_row`, `test_ledger_active_then_destroyed_transition`)
- **DYN-LEDGER-5.** Marking a row `DESTROYED` matches only a live row whose
  `instance_ref` and `device_id` both equal the values the caller passes (a null matches
  only a null); both are required keyword arguments, and the call returns whether it
  wrote. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`mark_destroyed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_mark_destroyed_cas_matches_status_ref_and_device`, `test_mark_destroyed_is_noop_for_unknown_request_id`)
- **DYN-LEDGER-6.** A `DESTROYED` row is never written again: every ledger update
  matches live statuses only. By decision (issue #896; the ledger section of ADR 0004). \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`LIVE_STATUSES`, `set_instance_ref`, `record_device`, `mark_active`, `mark_destroyed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_ledger_cas_refuses_destroyed_row`, `test_mark_destroyed_cas_matches_status_ref_and_device`); `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_naming_a_device_is_a_compare_and_swap_on_a_live_row`)
- **DYN-LEDGER-7.** A reservation's teardown candidates are its `CREATING` and `ACTIVE`
  rows; `DESTROYED` rows are never returned. \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`list_teardown_candidates`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_list_teardown_candidates_excludes_destroyed`)
- **DYN-LEDGER-8.** Teardown marks a row `DESTROYED` only after the recipe's
  `destroy_instance` reported success for it (DYN-RESULT-1) and, when the row has a
  device, the device delete succeeded; a row whose create outcome is unknown is never
  retired without a destroy call. By decision (issue #937; the ledger section of ADR
  0004). The one other writer of `DESTROYED` is the create's retire of a row no recipe
  step can have run for (DYN-HOLD-4). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_retire_destroyed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_happy_path_destroys_and_marks_destroyed`, `test_teardown_driver_failure_leaves_active_and_acks`, `test_teardown_creating_without_instance_ref_runs_keyed_destroy`, `test_keyed_destroy_driver_failure_leaves_row_creating_and_logs`)
- **DYN-LEDGER-9.** A row names the hypervisor its instance was, or may have been,
  created on: the insert writes `hypervisor_id` (the template's hypervisor as read
  before the insert) and no ledger write changes it, and every recipe call made for the row,
  in create (DYN-CREATE-32), compensation, and teardown (DYN-CTX-5), acts on that
  hypervisor and records its run under that id. A template since pointed at another
  hypervisor moves nothing that already has a row (issue #1976). The row keeps no
  driver: teardown loads the template's current one (DYN-DESTROY-4). Inventory refuses
  a change of a dynamic template's driver or hypervisor while an instance device of it
  exists or execution counts a live row of it, and refuses to delete the template, or a
  hypervisor a live row names, while such a row exists (`inventory.md`, INV-TPL-33,
  INV-TPL-19, INV-HYP-7; DYN-HOLD-2); a change that commits between a create's first
  read of the template and its row insert meets no row, and the create's hold read
  (DYN-HOLD-3) sees it before any recipe step. So every recipe step made for a live row
  runs with the template's one driver and on the row's one hypervisor, and neither
  changes or is deleted while the row is live (issues #2004, #2005). A hypervisor move
  in that gap is accepted and still does not apply to that request: the delivery that
  meets it nacks, and the next one keeps the row's hypervisor and runs every recipe
  step, teardown included, with the template's current driver on the row's original
  hypervisor, which stays undeletable until the instance is torn down (DYN-HOLD-3). \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`insert_or_get_creating`, `set_instance_ref`, `record_device`, `mark_active`, `mark_destroyed`); `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_teardown_attempt`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_redelivered_create_acts_on_the_rows_hypervisor_at_every_ledger_state`, `test_template_moved_between_deliveries_creates_and_destroys_on_one_hypervisor`, `test_compensation_acts_on_and_records_under_the_rows_hypervisor`); `services/execution/tests/test_dynamic_instance_hypervisor_live_pg.py` (`test_redelivered_create_and_teardown_act_on_the_rows_hypervisor`)
- **DYN-LEDGER-10.** Naming a row's device writes `device_id` alone and is a
  compare-and-swap with the same live-row guard and return value as DYN-LEDGER-3; the
  status stays as it is. Two writers use it: the create, as soon as inventory has answered
  (DYN-CREATE-33), and a teardown that found a device its row does not name
  (DYN-DESTROY-18, DYN-DESTROY-19). \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`record_device`) \
  Pinned by: `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_naming_a_device_is_a_compare_and_swap_on_a_live_row`)

## 5. API surface

None of its own. Dynamic requests ride the reservations routes: `POST /` accepts
`dynamic_requests` and `GET /`, `GET /{id}` return them (`reservations.md`, section 5);
this document adds the request-level rules DYN-REQ-1 to DYN-REQ-10. Hypervisor and
template administration is in `inventory.md`.

## 6. Events

This area publishes no event of its own. Dead-letter copies of a failed
`provision_requested` go to `herd.reservations.dlq.execution`, which
`provisioning-and-wiring.md` owns (WIRE-CONSUME-9, WIRE-CONSUME-11).

### Events consumed

| Subject | Published by | Consumer | What this area does | Rules |
|---|---|---|---|---|
| `herd.reservations.provision_requested` | reservations | execution | creates every requested instance, materializes each as a device, then posts the provision result | DYN-CREATE-1 to DYN-CREATE-32, DYN-HOLD-3, DYN-HOLD-4, DYN-DLQ-1 to DYN-DLQ-4 |
| `herd.reservations.cancelled`, `completed`, `failed` | reservations | execution | tears down every live ledger row of the reservation | DYN-DESTROY-1, DYN-DESTROY-3 to DYN-DESTROY-17 |
| `herd.reservations.updated` | reservations | execution | tears down the live rows whose device is in `removed_device_ids` | DYN-DESTROY-2 |

The `provision_requested` payload keys are in `reservations.md` (section 6); this area
reads `reservation_id`, `user_id`, and `dynamic_requests[].id` and `.template_id`.

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/internal/dynamic-instances/live-count?template_id=` or `?hypervisor_id=` (execution) | `X-Internal-Token` | inventory (a dynamic template's driver or hypervisor change, a dynamic template delete, a hypervisor delete) | `{live_rows}` | DYN-HOLD-1 |
| GET | `/templates/{template_id}/recipe-hold/{hypervisor_id}/internal` (inventory) | `X-Internal-Token` | execution (the create's hold read) | `{template_found, driver_id, hypervisor_id, hypervisor_found}`; a gone template is `template_found` false, never a 404 | DYN-HOLD-3 |

Execution also calls three inventory routes that exist only for this area,
`POST /devices/internal`, `POST /devices/internal/requests/{request_id}/close`, and
`DELETE /devices/{device_id}/internal`; their behavior, answers, and errors are specified
in `inventory.md` (section 7, rules INV-DYN-1 to INV-DYN-9 and INV-DYN-16). What execution sends them and how it treats each answer are DYN-CREATE-21
to DYN-CREATE-23, DYN-DEVICE-9, DYN-DESTROY-6, DYN-DESTROY-11, DYN-DESTROY-12,
DYN-DESTROY-18, DYN-DESTROY-19, DYN-COMP-3, and DYN-COMP-8. The reservations callback `POST /internal/{reservation_id}/provision-result`
is specified in `reservations.md` (section 7).

## 8. Features

### 8.1 Booking dynamic instances

**What it does.** When creating a reservation, a user can ask for instances of one or
more dynamic templates, with or without ordinary devices. The reservation then waits
until the instances exist before it goes live.

**Surfaces.** User interface
`frontend/src/components/reservations/CreateReservationModal.tsx` (section 8.9); route
`POST /` with `dynamic_requests` (`reservations.md`, RES-DYN-1 to RES-DYN-4).

**Rules.**

- **DYN-REQ-1.** Each requested instance gets its own request row whose `id` is minted
  at booking; the same `id` appears in the response's `dynamic_requests` and in the
  `provision_requested` payload. \
  Enforced in: `services/reservations/app/models/reservation.py` (`ReservationDynamicRequest`); `services/reservations/app/services/reservation_service.py` (`create_reservation`, `_provision_requested_event`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_stages_provision_requested_payload_exactly`, `test_dynamic_booking_creates_one_row_per_instance`)
- **DYN-REQ-2.** The request rows are written with the booking in every starting status,
  a scheduled `PENDING` booking included. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_scheduled_future_stays_pending`)
- **DYN-REQ-3.** A reservation's dynamic requests never change after booking: the edit
  body has no `dynamic_requests` field and no other path adds or removes a request row. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationUpdate`) \
  Pinned by: none
- **DYN-REQ-4.** The reservation response carries `dynamic_requests` as a list of
  `{id, template_id}`, empty when the booking has none. \
  Enforced in: `services/reservations/app/schemas/reservation.py` (`ReservationResponse`, `DynamicRequestResponse`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_lands_pending_provision`, `test_zero_dynamic_regression_activates_immediately`)
- **DYN-REQ-5.** Dynamic requests take no part in conflict detection: two dynamic-only
  bookings over the same window are both accepted. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_only_conflict_detection_unaffected`)
- **DYN-REQ-6.** A booking with devices and dynamic requests takes its topology type from
  the devices, and the instances attached on success are `CLOUD` devices (`inventory.md`,
  INV-STATUS-3), so a booking of physical devices plus instances holds devices of both
  types; that mix is intended, and the device-set edit judges type uniformity over the
  booked devices only, leaving out the instances the reservation holds
  (`reservations.md`, RES-PATCH-6; issue #1030). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `apply_provision_result`); `services/inventory/app/services/inventory_service.py` (`_insert_dynamic_device`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_booking_stages_provision_requested_payload_exactly`); `services/inventory/tests/test_devices_internal.py` (`test_internal_create_generates_name`); `services/reservations/tests/test_dynamic_gating.py` (`test_mixed_reservation_adds_a_device_and_keeps_its_instance`)
- **DYN-REQ-7.** The template check at booking (RES-DYN-1) reads each distinct template
  with the caller's JWT, so inventory applies the visibility rule of DYN-REQ-9: a
  template hidden from a non-admin answers 404 and the booking is refused with the same
  `Template <id> not found in inventory`, and the same `missing_template_ids` beside it
  (RES-CREATE-23), as an unknown id (issue #1053). No ACL check
  applies beyond that visibility. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_dynamic_requests`, `_fetch_dynamic_templates`); `services/inventory/app/routers/templates.py` (`get_template_by_id`) \
  Pinned by: `services/reservations/tests/test_dynamic_gating.py` (`test_hidden_dynamic_template_refused_exactly_like_an_unknown_id`); `tests/integration/test_dynamic_resources.py` (`test_dynamic_template_is_bookable_only_through_its_hypervisors_device_group`)
- **DYN-REQ-8.** A booking with dynamic requests and no exclusive device writes no
  inventory status at booking or when it fails. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`create_reservation`, `apply_provision_result`) \
  Pinned by: `services/reservations/tests/test_dynamic_requests.py` (`test_dynamic_only_booking_flips_no_devices`, `test_dynamic_only_callback_failure_no_device_release`, `test_dynamic_only_timeout_backstop_no_device_release`)

- **DYN-REQ-9.** A dynamic template is visible to a non-admin through its hypervisor:
  the hypervisor names one device group (`device_group_id`), and every user group with a
  permission on that device group may see and book the templates that point at the
  hypervisor, the same permission rows that grant physical devices. A hypervisor with no
  device group makes its templates admin-only, which is the state of every hypervisor
  registered before the column existed. Admins see every template. Chosen over group
  membership on each template (decision of issue #1053, 2026-10-07): one setting per
  hypervisor covers all its templates, and template authoring stays unchanged. \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`resolve_visible_dynamic_hypervisor_ids`, `dynamic_template_visible`); `services/inventory/app/models/hypervisor.py` (`Hypervisor`) \
  Pinned by: `services/inventory/tests/test_dynamic_visibility.py` (`test_dynamic_template_visible_through_its_hypervisors_device_group`, `test_hidden_dynamic_template_answers_like_an_unknown_id`, `test_template_list_hides_invisible_dynamic_templates_and_counts_what_it_shows`)
- **DYN-REQ-10.** A booking naming a dynamic template whose hypervisor is disabled is
  refused with 422 naming the hypervisor and its templates; the hypervisor is read once
  per distinct hypervisor through inventory's internal route, after the template checks,
  and a check that cannot be answered fails closed with 503 (`reservations.md`,
  RES-DYN-10; issue #1033). \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_validate_dynamic_requests`, `_fetch_hypervisor_internal`) \
  Pinned by: `services/reservations/tests/test_dynamic_gating.py` (`test_disabled_hypervisor_refused_with_422_naming_it`, `test_unanswerable_hypervisor_check_fails_closed_with_503`); `tests/integration/test_dynamic_resources.py` (`test_disabled_hypervisor_refuses_the_booking`)

**Out of scope.** The template check's error responses, the 50-request cap, the
`PENDING_PROVISION` gate, and the callback are reservations' (`reservations.md`).
Template and hypervisor authoring is `inventory.md`.

### 8.2 Creating instances

**What it does.** When a reservation with dynamic requests is ready, execution runs the
recipe once per requested instance against the hypervisor its ledger row names (the
template's, when the row is first written), materializes each
new instance as an inventory device, and reports the device ids back so the reservation
goes live.

**Surfaces.** `_handle_provision_requested` and `_provision_one_instance` in
`services/execution/app/services/nats_consumer.py`, reached through the shared consumer
(`provisioning-and-wiring.md`, section 8.1); event
`herd.reservations.provision_requested`.

**Rules.**

- **DYN-CREATE-1.** A `provision_requested` event runs only while reservations reports
  the reservation `PENDING_PROVISION` (WIRE-GATE-1); for any other status it is acked
  with no recipe call and no ledger change, logged `nats_event_unverified`. The check
  is `GET /internal/{id}` with the internal token and a 10 second timeout. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_requested_event_corroborated`, `_EVENT_CORROBORATION_RULES`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_redelivery_after_reservation_left_pending_provision_creates_nothing`, `test_provision_requested_under_pending_provision_still_runs`); `services/execution/tests/test_nats_consumer_event_verification.py` (`test_event_status_table`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_the_corroboration_read_carries_the_token_and_ten_seconds`)
- **DYN-CREATE-2.** When reservations answers that check with anything but a 200 or a
  404 (a 5xx, and since #1215 a 401, 403, 409, or 422) or not at all, the event is nacked with no create attempted (WIRE-GATE-3); once that lasts through the
  fifth delivery the event is dead-lettered and the failure callback (DYN-DLQ-1) is
  attempted, which is lost while reservations is down, so the reservation fails by the
  timeout backstop (RES-SWEEP-6). By decision (CHANGELOG, issue #937; the
  provision_requested gate outage entry in `docs/TROUBLESHOOTING.md`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_verify_reservation_event`, `process_reservation_message`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_reservations_5xx_on_the_provision_gate_naks`, `test_reservations_outage_through_max_deliver_dead_letters_without_a_create`)
- **DYN-CREATE-3.** Requests are processed one at a time in payload order. After a
  request's `CREATING` row is committed and before any recipe call, the reservation's
  status is read again through the same check as DYN-CREATE-1; when it is no longer
  `PENDING_PROVISION` the request creates nothing, its row stays `CREATING` with no ref,
  `dynamic_instance_create_skipped_reservation_ended` is logged with the request id,
  reservation id, and `reported_status`, and the event is abandoned (DYN-CREATE-26). A
  transport error or any answer other than a 200 or a 404 on that read (a 5xx, and since
  #1215 a 401 or 403) raises `TransientUpstreamError`. Because teardown
  runs only after the terminal status is committed, a teardown that listed the rows
  before this row existed is always seen by the re-read, so a request with no row when
  teardown ran can no longer create an instance after the reservation ended (issue
  #1028). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_verify_reservation_event`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_for_a_request_teardown_never_listed_creates_nothing`, `test_create_recheck_5xx_naks_before_any_recipe_call`, `test_create_recheck_token_refusal_naks_then_redelivery_creates`)
- **DYN-CREATE-4.** An event with no `reservation_id` is logged and acked with no work. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_handle_provision_requested`) \
  Pinned by: none
- **DYN-CREATE-5.** A request whose row is `ACTIVE` with a device is skipped with no
  recipe call, and its existing device id is reported. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_redelivery_skips_active_row_and_still_reports_success`, `test_provision_over_every_ledger_state`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_an_active_request_answers_its_device_even_after_its_template_is_gone`, `test_a_row_that_turns_active_while_the_deps_are_read_answers_its_device`)
- **DYN-CREATE-6.** A request whose row is `DESTROYED` is refused with no recipe call,
  logged `dynamic_instance_resurrection_refused`, and the whole event is abandoned
  (DYN-CREATE-26). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_refuse_resurrection`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_over_every_ledger_state`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_row_destroyed_while_the_deps_are_read_is_refused_and_logged`)
- **DYN-CREATE-7.** A request with no row, a `CREATING` row (with or without an
  `instance_ref`), or an `ACTIVE` row without a device runs the full create again; the
  recipe is required to return the same instance for the same request id (DYN-CONTRACT-3). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_over_every_ledger_state`)
- **DYN-CREATE-8.** The template is read from inventory with the internal token; a
  missing template (inventory answers 404, the only answer that means missing since
  #1203) raises `PermanentEventError`, so the event is dead-lettered on its first
  delivery (WIRE-CONSUME-9). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_fetch_recipe_deps`, `_provision_one_instance`); `services/execution/app/services/wiring/upstream.py` (`_fetch_template`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_missing_template_is_permanent_dlq_with_failure_callback`, `test_missing_template_raises_permanent_directly`, `test_create_template_read_auth_error_naks_and_never_dead_letters`, `test_teardown_template_read_auth_error_raises_and_leaves_row_unchanged`); `services/execution/tests/test_nats_consumer.py` (`test_inventory_read_returns_none_only_on_404`)
- **DYN-CREATE-9.** The hypervisor (the ledger row's when the request has a row,
  DYN-CREATE-32, otherwise the template's current `hypervisor_id`) and that hypervisor's
  `secret_id` are then read from inventory and the secrets service; a missing hypervisor
  or secret (any non-200 below 500 other than a 401 or 403, which DYN-CREATE-10 covers)
  raises `PermanentEventError` the same way: `hypervisor for template <template id> not
  found for request <request id>` for the template's,
  `hypervisor <hypervisor id> of the ledger row not found for request <request id>` for
  the row's, which never falls back to the template's. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_fetch_recipe_deps`, `_require_recipe_deps`, `_provision_one_instance`); `services/execution/app/services/wiring/upstream.py` (`_fetch_hypervisor`, `_fetch_secret_value`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_redelivered_create_whose_row_hypervisor_is_gone_is_permanent`, `test_new_request_whose_template_hypervisor_is_gone_keeps_its_message`, `test_a_missing_hypervisor_secret_on_create_is_permanent`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_missing_recipe_resource_is_refused_naming_it`)
- **DYN-CREATE-10.** A 5xx or transport error on any of those reads raises
  `TransientUpstreamError`, so the event is nacked and retried; so does a 401 or 403 on
  any of them (an `INTERNAL_API_TOKEN` rotation; the template read since #1203, the
  hypervisor and secret reads since #1216), on create and on teardown alike: a create
  is not dead-lettered as a missing config and a teardown does not leave the row live
  with `recipe_config_missing` for a token refusal. On the template read every other
  non-404 non-200 (a 409, a 422) and a 200 whose body is not a JSON object raise it too
  (#1203), and so does a 200 to the hypervisor read whose body is not one (#2032), while the hypervisor and secret reads still treat any other non-200 below
  500 as missing (DYN-CREATE-9). A 200 to the secret read raises it as well unless its
  body is a JSON object whose `data` is an object of strings (#2032): a body that is not
  JSON, is nested past the decoder's recursion limit, or is not an object, a `data` that
  is missing or not an object, and a value that is not a string are one outcome, no recipe
  call and the event nacked. An empty `data` object is the only answer that means no keys.
  The error text names the read and `read_json_body`'s fixed reason (`fetch secret <id>:
  upstream answered with a malformed body (<reason>)`), never the body. \
  Enforced in: `services/execution/app/services/wiring/upstream.py` (`_fetch_template`, `_inventory_record_or_none`, `_fetch_hypervisor`, `_fetch_secret_value`, `_raise_if_token_refused`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_transient_5xx_naks`, `test_fetch_hypervisor_5xx_raises_transient`, `test_fetch_secret_value_5xx_raises_transient`, `test_create_template_read_auth_error_naks_and_never_dead_letters`, `test_teardown_template_read_auth_error_raises_and_leaves_row_unchanged`, `test_create_config_read_auth_error_naks_then_redelivery_creates`, `test_teardown_config_read_auth_error_raises_and_leaves_row_unchanged`, `test_create_with_an_unusable_secret_body_naks_then_redelivery_creates`, `test_an_empty_secret_is_an_answer_with_no_keys`); `services/execution/tests/test_nats_consumer.py` (`test_inventory_read_raises_transient_on_every_other_status`, `test_sibling_read_raises_transient_on_a_token_refusal`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)
- **DYN-CREATE-11.** The `CREATING` row is written before the recipe package is loaded
  and before any recipe call, so every later failure leaves a row for teardown. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_broken_package_leaves_row_creating_for_teardown`)
- **DYN-CREATE-12.** A recipe package that cannot load (`DriverPackageError`) raises
  `PermanentEventError`, dead-lettering the whole event on its first delivery with no
  recipe call. Only what the load checks counts (CFG-LOAD-4 in
  [device-configuration.md](device-configuration.md)): `driver.py` is parsed and never
  run there, so a recipe whose top-level code raises (an import of a missing module)
  loads, fails its first sandboxed `login` (DYN-CREATE-17), and is nacked like a failed
  create, dead-lettered only at the fifth delivery. The package is unpacked by the
  template's `driver_filename` (a `.zip` name as a zip, a `.tar.gz` or `.tgz` name as a
  tar; a template with none as `driver.zip`) and validated as its `connection_type` (a
  template with none as `Hypervisor`), in create and teardown alike. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`); `services/execution/app/services/driver_loader.py` (`load_driver`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_broken_package_raises_permanent_with_diagnosable_message`, `test_broken_package_dlqs_on_first_delivery_with_failure_callback`, `test_create_login_payload_failure_is_a_failed_create`); `services/execution/tests/test_driver_loader_load.py` (`test_load_driver_never_runs_driver_code_in_process`); `tests/integration/test_dynamic_resources.py` (`test_broken_recipe_package_dead_letters_on_first_delivery`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_create_loads_the_recipe_package_as_the_template_names_it`)
- **DYN-CREATE-13.** A recipe package download failure is transient: the event is
  nacked and retried. So is a download that does not hash to the template's SHA256
  (`DriverDigestMismatchError`, CFG-LOAD-7 in
  [device-configuration.md](device-configuration.md)): no recipe call, the row left
  `CREATING`, and, when it persists, the event dead-lettered at the last delivery with
  `provisioning failed: DriverDigestMismatchError` in the failure callback (DYN-DLQ-1). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`); `services/execution/app/services/driver_loader.py` (`load_driver`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_recipe_download_failure_still_naks`, `test_create_recipe_digest_mismatch_naks_and_dead_letters_only_at_the_last_delivery`)
- **DYN-CREATE-14.** The recipe runs `login`, `create_instance`, and `logout`, in that
  order, each as its own sandbox call, each recorded as an execution run whose device id
  is the hypervisor id, with the reservation id and the event's `user_id`. A recipe
  call whose sandbox call raises ends its run `FAILED` with `driver raised <ClassName>`,
  no output, and its start and end times, its message going to the log only; the
  exception then still goes to the step's caller, also when that write fails. Each of a
  create's three runs carries the event's dedupe key. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_run_recipe_step`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_happy_path_records_runs_ledger_device_and_callback`); `services/execution/tests/test_recipe_step_audit.py` (`test_recipe_step_writes_one_run_matching_its_sandbox_call`, `test_a_recipe_step_whose_sandbox_call_raises_is_recorded_by_class_name`, `test_a_recipe_step_raise_reaches_the_caller_when_its_failed_write_fails`); `tests/integration/test_dynamic_resources.py` (`test_dynamic_reservation_materializes_device_and_activates`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_every_recipe_run_of_a_create_carries_the_event_dedupe_key`)
- **DYN-CREATE-15.** Every recipe call, in create, teardown, and compensation, runs
  under `RECIPE_TIMEOUT_SECONDS` (default 300) instead of the driver default. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_recipe_step`); `services/execution/app/config.py` (`recipe_timeout_seconds`) \
  Pinned by: `services/execution/tests/test_recipe_step_audit.py` (`test_recipe_step_writes_one_run_matching_its_sandbox_call`)
- **DYN-CREATE-16.** `logout` runs after `create_instance` whatever create returned;
  when `login` fails (DYN-CREATE-17), neither `create_instance` nor `logout` runs, the
  row stays `CREATING`, and the event is nacked like a failed create. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_login_payload_failure_is_a_failed_create`, `test_create_login_transport_failure_runs_nothing_else`, `test_recipe_run_status_follows_the_recipe_verdict`)
- **DYN-CREATE-17.** A `login` succeeds by the physical drivers' rule: the sandbox call
  completed and a `success` key, when present in the returned object, is truthy; a
  missing key counts as success. A `login` that returns `{"success": false}` without
  raising is therefore a failed login in create, teardown, and the compensating destroy
  (issue #1027). `logout`'s result is recorded and never acted on. \
  Enforced in: `services/execution/app/services/recipe_result.py` (`recipe_session_succeeded`); `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_teardown_attempt`, `_destroy_orphaned_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_recipe_session_succeeded_is_the_physical_rule`, `test_create_login_payload_failure_is_a_failed_create`, `test_teardown_login_payload_failure_leaves_row_live`, `test_compensation_login_failure_runs_no_destroy`)
- **DYN-CREATE-18.** A `create_instance` that fails (DYN-RESULT-1) leaves the row
  `CREATING` with no `instance_ref` and raises, so the event is nacked and the create is
  retried on each delivery up to the fifth (WIRE-CONSUME-10, WIRE-CONSUME-11). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_instance_driver_failure_naks_row_stays_creating`, `test_create_side_effect_then_failure_is_destroyed_by_teardown`); `tests/integration/test_dynamic_resources.py` (`test_create_failure_lands_failed_with_no_orphans`)
- **DYN-CREATE-19.** A `create_instance` that reports success without a usable
  `instance_ref` (DYN-RESULT-2) is a failed create: logged
  `dynamic_instance_create_missing_ref` with the request and reservation ids, the row
  stays `CREATING` with no ref, no device is created, and `RecipeResultRefused` (a
  `PermanentEventError`) dead-letters the event on its first delivery, so the failure
  reason reads `provisioning failed: RecipeResultRefused` (before the review of issue
  #1835 it read `provisioning failed: PermanentEventError`). This rule is judged before
  the `field_data` rule (DYN-CREATE-31): a create that breaks both is refused here. By
  decision (issue #937 review; CHANGELOG). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`); `services/execution/app/services/recipe_result.py` (`RecipeResultRefused`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_success_without_instance_ref_is_a_failed_create`, `test_create_success_without_instance_ref_dead_letters_on_first_delivery`, `test_a_create_that_breaks_both_rules_is_refused_for_its_missing_ref`)
- **DYN-CREATE-20.** A successful create records its `instance_ref` on the row
  (DYN-LEDGER-3) before the inventory device is created, so a later failure leaves an
  addressable instance for teardown. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_between_instance_ref_and_active_flip_leaves_no_orphan`)
- **DYN-CREATE-21.** The instance is materialized through inventory
  `POST /devices/internal` with the body `template_id`, `reservation_id`, `field_data`
  (the create result's `field_data`, or an empty object when it is missing or falsy;
  one that cannot be sent never gets here, DYN-CREATE-31), and `request_id`, and no
  `name`, so inventory generates the name (`inventory.md`, INV-DYN-2). The returned
  `field_data` is stored as given, keys the template does not declare included
  (INV-DYN-3), and a non-admin read masks only the template's `password` keys and a key
  equal to one of them in another case (INV-RED-4 in `inventory.md`), so a recipe must
  return a credential only under a declared password key or keep it in the secrets
  service ([DRIVERS.md](../DRIVERS.md), Credentials in returned field_data; issue #1056).
  A template update that does not keep one of the template's password fields is refused
  while an instance device of it exists, and that update and the instance create are
  serialized on the template row (INV-TPL-31 in `inventory.md`), so a value an instance
  stores under one of its template's password keys stays under a key the template types
  as `password`.
  A returned key named like a reserved driver-context name (INV-TPL-5) is stored too: it
  is driver-produced, not a template author's field, and in the instance's later driver
  calls `build_context` writes its metadata over it (issue #1785). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_create_dynamic_device`, `_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_dynamic_device_maps_status_codes`, `test_provision_happy_path_records_runs_ledger_device_and_callback`); `services/inventory/tests/test_devices_internal.py` (`test_internal_create_keeps_recipe_keys_named_like_driver_context_names`)
- **DYN-CREATE-22.** A 5xx or transport error from that call raises
  `TransientUpstreamError`; a 201 returns the device, whether inventory created it or
  returned the one the request id already has (`inventory.md`, INV-DYN-4). A 201 whose body
  is not a JSON object with a UUID `id` raises `TransientUpstreamError` too (issue #2032):
  the device exists, and the redelivery's same request id is answered with it. A 410 says
  that the request's teardown has begun (DYN-COMP-8). Any other
  status, a 200 or a 409 included, returns nothing. Any exception from building the
  request, a body that cannot be encoded, raises `PermanentEventError`
  `create dynamic device: the request body cannot be encoded (<ClassName>)` and sends
  nothing, a backstop behind DYN-CREATE-31 (issue #1835). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_create_dynamic_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_dynamic_device_maps_status_codes`, `test_create_dynamic_device_raises_on_transport_error`, `test_create_dynamic_device_body_that_cannot_be_encoded_is_permanent`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_an_answer_below_500_is_not_transient`, `test_an_answer_of_500_is_transient_for_both_writes`); `services/execution/tests/test_peer_body_reads.py` (`test_an_unusable_body_is_transient_and_named_by_its_reason`)
- **DYN-CREATE-23.** When inventory refuses the device create, the handler raises
  `PermanentEventError`; the row keeps its `instance_ref` in `CREATING`, so teardown
  destroys the instance by ref once the reservation fails. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_materialize_device`) \
  Pinned by: `services/execution/tests/test_dynamic_instance_edges.py` (`test_an_inventory_refusal_of_the_device_create_is_permanent_and_named`)
- **DYN-CREATE-24.** Once the row names the device (DYN-CREATE-33) it is marked `ACTIVE` with the device
  id (DYN-LEDGER-4) and the device id is the request's result. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_materialize_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_happy_path_records_runs_ledger_device_and_callback`)
- **DYN-CREATE-25.** Only when every request returned a device id does execution post
  the success callback `{succeeded: true, device_ids, error: null}`, with up to three
  attempts and then a logged error; a callback that never lands is covered by the
  timeout backstop (RES-SWEEP-6). Every provision-result callback is posted with the
  internal token and a 10 second timeout. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_handle_provision_requested`, `_post_provision_result_best_effort`, `_post_provision_result`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_happy_path_records_runs_ledger_device_and_callback`, `test_callback_retries_then_succeeds`, `test_callback_persistent_failure_is_swallowed`, `test_post_provision_result_posts_body_and_raises_for_status`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_success_callback_that_keeps_failing_is_tried_three_times_then_logged`, `test_the_provision_result_callback_carries_the_token_and_ten_seconds`)
- **DYN-CREATE-26.** A request that is refused (DYN-CREATE-6), skipped (DYN-CREATE-3),
  or undone (DYN-COMP-1, DYN-COMP-2, DYN-COMP-4, DYN-COMP-8) abandons the event: no callback is posted,
  `dynamic_provision_abandoned` is logged, and the event is acked. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_handle_provision_requested`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_provision_over_every_ledger_state`, `test_teardown_between_create_and_instance_ref_destroys_created_instance`)
- **DYN-CREATE-27.** Instances created earlier in an event are not undone when a later
  request fails; their rows stay `ACTIVE` for a redelivery to reuse (DYN-CREATE-5) or for
  teardown. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_handle_provision_requested`) \
  Pinned by: none
- **DYN-CREATE-28.** An abandoned event processes none of its remaining requests. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_handle_provision_requested`) \
  Pinned by: none
- **DYN-CREATE-29.** The create refuses a hypervisor whose `enabled` flag is false (the
  hypervisor it would act on, the row's, DYN-CREATE-32; the template's current one is
  not consulted for a request with a row), the second line behind the booking's check (DYN-REQ-10) for a booking taken before an admin
  disabled it: after the `CREATING` row is committed (and after the `ACTIVE` and
  `DESTROYED` short-circuits, so a finished instance is still reported), nothing is
  created, the row stays `CREATING`, the event is acknowledged and abandoned with the
  fixed log action `dynamic_instance_hypervisor_disabled` (then
  `dynamic_provision_abandoned`), and the reservation fails by the provision timeout.
  Only an explicit `false` refuses (issue #1033). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_refuse_disabled_hypervisor`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_disabled_hypervisor_is_refused_and_the_row_stays_creating`, `test_disabled_hypervisor_does_not_undo_an_instance_already_active`, `test_the_disabled_check_reads_the_rows_hypervisor`, `test_a_row_another_delivery_inserts_meanwhile_on_a_disabled_hypervisor_is_refused`)
- **DYN-CREATE-30.** The create path reads and inserts ledger rows scoped to the event's
  reservation: a row another reservation holds under the same request id is never
  returned, so the insert trips the unique request id and the error is raised (issue
  #1028). \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`get_by_request_id`, `insert_or_get_creating`); `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_get_by_request_id_scoped_to_reservation`, `test_insert_or_get_creating_refuses_a_foreign_reservations_row`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_another_reservations_row_under_the_same_request_id_is_never_answered`)
- **DYN-CREATE-31.** A create whose `field_data` cannot be sent to inventory
  (DYN-RESULT-5) is a failed create on its first delivery: after its `instance_ref` is
  recorded (DYN-CREATE-20) it is logged `dynamic_instance_create_field_data_refused`
  with the request and reservation ids, the problem (a key path or a JSON type, never
  the value) in the message only; no device create is sent, and `RecipeResultRefused`
  (a `PermanentEventError`, DYN-CREATE-19's class too) dead-letters the event, so the
  failure reason reads `provisioning failed: RecipeResultRefused`, the class name only
  as every reason is, the row stays `CREATING` with its ref, and teardown destroys the
  instance by ref once the reservation fails. Before issue #1835 the device create
  raised a bare `ValueError` or `UnicodeEncodeError`, the event was retried with every
  recipe step up to the fifth delivery, and the reservation failed as
  `provisioning failed: ValueError`; a `field_data` nested past the depth inventory can
  answer for was sent, inventory stored the device and answered 500, and the event was
  retried the same way. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`); `services/execution/app/services/recipe_result.py` (`field_data_problem`, `RecipeResultRefused`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_field_data_that_cannot_be_sent_dead_letters_on_first_delivery`, `test_create_field_data_the_device_create_can_carry_is_sent`, `test_a_create_that_breaks_both_rules_is_refused_for_its_missing_ref`); `tests/integration/test_dynamic_resources.py` (`test_field_data_that_cannot_be_sent_fails_on_first_delivery_and_is_torn_down`)
- **DYN-CREATE-32.** A request whose ledger row exists when the create reads it (a
  `CREATING` row with or without an `instance_ref`, or an `ACTIVE` row without a
  device) reads its hypervisor by the row's `hypervisor_id`, whatever the template
  names now, and runs every recipe step on it with its runs keyed on it; only a request
  with no row reads the template's current hypervisor and writes it on the row it
  inserts. When the insert finds a row another delivery wrote after that read, naming
  another hypervisor, the hypervisor and its secret are read again by the row's id
  before any recipe call, and the recipe gets that hypervisor's credentials and its
  `enabled` flag is the one judged. A row's hypervisor that is missing or disabled takes
  DYN-CREATE-9 or DYN-CREATE-29; neither falls back to the template's (issue #1976). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_require_recipe_deps`, `_fetch_recipe_deps`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_redelivered_create_acts_on_the_rows_hypervisor_at_every_ledger_state`, `test_a_row_another_delivery_inserts_meanwhile_keeps_its_hypervisor`, `test_a_row_another_delivery_inserts_meanwhile_on_a_disabled_hypervisor_is_refused`, `test_template_moved_between_deliveries_creates_and_destroys_on_one_hypervisor`); `services/execution/tests/test_dynamic_instance_hypervisor_live_pg.py` (`test_redelivered_create_and_teardown_act_on_the_rows_hypervisor`, `test_a_row_another_delivery_commits_after_our_reads_keeps_its_hypervisor`)
- **DYN-CREATE-33.** As soon as inventory has answered the device create, the device's id is
  written on the row (DYN-LEDGER-10), in a write of its own before the row is made `ACTIVE`.
  Nothing else is made for the device before that write, and nothing at all when the write
  loses (DYN-COMP-2), so a row that names no device has at most the device itself to be found
  (DYN-DESTROY-18; issue #2674). A create in which nothing goes wrong makes the same calls as
  without this write. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_materialize_device`) \
  Pinned by: `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_a_create_that_stopped_is_undone_by_the_end_of_its_reservation`, `test_a_device_stored_after_the_named_one_was_deleted_is_found`, `test_a_create_and_a_teardown_in_which_nothing_went_wrong`)

**Out of scope.** The consumer's ack, nak, and dead-letter mechanics
(`provisioning-and-wiring.md`); what reservations does with the callback (RES-DYN-6 to
RES-DYN-9); driver loading and the sandbox (`device-configuration.md`).

### 8.3 The recipe context

**What it does.** Every recipe call receives the instance's parameters, the
hypervisor's address and credentials, and the ids that identify the request, without
the credentials leaking into the process environment or the run records.

**Surfaces.** `_build_recipe_context` in
`services/execution/app/services/nats_consumer.py`.

**Rules.**

- **DYN-CTX-1.** Each field of the dynamic template's sections becomes
  `HERD_<key>` valued from the field's `default`; a section that is no object or whose
  `fields` is no list, a field that is no object, and a field without a `key` are
  skipped, and the others are kept. `sections` that are no list give no field. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_build_recipe_context`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_build_recipe_context_carries_hypervisor_and_ids`, `test_build_recipe_context_skips_field_with_no_key`); `services/execution/tests/test_untyped_field_entries.py` (`test_a_recipes_context_skips_a_malformed_section_or_field_and_keeps_the_good_ones`, `test_a_recipes_context_is_built_from_a_template_that_does_not_name_its_fields`, `test_a_recipes_context_reads_no_field_from_sections_that_are_no_list`)
- **DYN-CTX-2.** The context carries `HERD_hypervisor_endpoint`,
  `HERD_hypervisor_type`, `HERD_request_id`, `HERD_reservation_id`, and `HERD_user_id`
  (the event's `user_id`, the reservation owner). These and the `HERD_secret_<key>`
  entries of DYN-CTX-3 are written after the fields, so a field stored spelled exactly
  like one of those keys (INV-TPL-5 refuses adding one) reaches the recipe as the
  metadata or secret value; `docs/DRIVERS.md`, Execution metadata, states every other
  case (issue #1785). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_build_recipe_context`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_build_recipe_context_carries_hypervisor_and_ids`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_a_field_keyed_like_recipe_metadata_reaches_the_recipe_as_the_metadata`, `test_the_recipe_context_writes_a_secret_entry_per_secret_key`, `test_a_secret_named_field_reaches_the_recipe_with_its_own_value_without_that_secret_key`)
- **DYN-CTX-3.** Every key of the hypervisor's secret value becomes
  `HERD_secret_<key>` and is passed as a password key, so it reaches the recipe through
  the context file and never through the child process environment. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_build_recipe_context`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_recipe_context_secret_keys_excluded_from_child_env`)
- **DYN-CTX-4.** Run records store the context with every entry the password exclusion
  withholds replaced by `***REDACTED***` (CFG-SBX-3): an entry whose key matches a secret
  key or the key of a template field of type `password` in any case, except an entry the
  recipe context's builder wrote (the password exclusion matches a field's entry in any
  case and never removes a value the context builder wrote, issue #1785). A secret entry
  is never among the keys the builder reports as written. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_teardown_attempt`, `_build_recipe_context`); `services/execution/app/services/execution_service.py` (`redact_context_for_logging`, `extract_password_keys`); `services/execution/app/services/driver_sandbox.py` (`withheld_context_keys`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_full_recipe_cycle_never_stores_secret_plaintext`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_a_password_field_named_like_recipe_metadata_keeps_the_metadata_in_the_child`, `test_another_spelling_of_a_secret_entry_is_kept_out_of_the_environment`, `test_a_recipe_never_reports_a_secret_entry_as_written`, `test_the_recipe_builders_exclusion_only_adds_protection_to_main`, `test_the_recipe_builders_exclusion_only_adds_protection_to_main_for_odd_inputs`); `services/execution/tests/test_password_exclusion_call_sites.py` (`test_a_recipe_provision_keeps_password_fields_named_like_device_keys_out`, `test_a_recipe_teardown_keeps_password_fields_named_like_device_keys_out`)
- **DYN-CTX-5.** Teardown and the compensating destroy build the same context, so the
  keyed destroy receives `HERD_request_id`; teardown reads the template by the row's
  `template_id` and the hypervisor by the row's `hypervisor_id`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_fetch_recipe_deps`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_creating_without_instance_ref_runs_keyed_destroy`, `test_compensation_without_instance_ref_runs_keyed_destroy`)
- **DYN-CTX-6.** The run of a recipe step stores what the step returned with each
  `field_data` value treated by the template's field types, as inventory treats that key
  on a read by an account that may not see passwords:
  `herd_common.field_masking.keys_treated_as_password` names the keys (INV-RED-4 in
  `inventory.md`), and the value of each is `***REDACTED***` in the run, whatever it is, an
  empty one included. When the template does not name its fields (`FIELDS_UNKNOWN`) every
  value is `***REDACTED***`; so is a `field_data` that is not an object, whole, and so is
  an answer that is not an object, which has no keys to judge. Every other key of the
  answer is stored as returned. The rule holds for every step (`login`,
  `create_instance`, `logout`, `destroy_instance`), whether or not it succeeded, and for
  every run of a driver of connection type `Hypervisor` on an instance device
  (`POST /execute`, a retry, the health poll, the device check). The types are those of
  the template as the step's flow read it. Only the run follows the rule: the flow goes on
  with the recipe's own answer, so inventory is sent every value as the recipe returned
  it. The runs API and the assistant's run tool answer what the run stores. \
  Enforced in: `services/execution/app/services/execution_service.py` (`stored_run_output`, `_recipe_output_in_run`, `REDACTED_IN_RUN`, `run_driver_action`, `_drive_run`); `services/execution/app/services/nats_consumer.py` (`_run_recipe_step`); `services/common/herd_common/field_masking.py` (`keys_treated_as_password`) \
  Pinned by: `services/execution/tests/test_recipe_run_output.py` (`test_each_returned_key_follows_its_field_type`, `test_the_values_replaced_are_the_ones_the_shared_rule_names`, `test_every_value_is_replaced_when_the_template_does_not_name_its_fields`, `test_every_value_is_replaced_when_the_template_is_an_empty_object`, `test_a_field_that_differs_from_a_password_field_only_in_case_keeps_its_value`, `test_a_field_data_that_is_not_an_object_is_withheld_whole`, `test_an_answer_that_is_not_an_object_is_withheld_whole`, `test_a_falsy_answer_stores_no_output`, `test_an_answer_with_no_field_data_and_an_empty_one_are_stored_as_they_are`, `test_the_answer_of_a_driver_that_is_no_recipe_is_stored_as_it_is`, `test_the_runs_answer_follows_the_types_and_inventory_gets_the_recipes_values`, `test_a_create_that_counts_as_failed_follows_the_types_too`, `test_a_run_on_an_instance_device_follows_the_types`); `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_run_list_passes_on_a_recipe_runs_output_as_the_run_stores_it`); `tests/integration/test_dynamic_resources.py` (`test_a_create_run_follows_the_template_field_types`)
- **DYN-CTX-7.** Execution migration 0037 writes the form DYN-CTX-6 has for a template that
  does not name its fields on every stored recipe run, since a migration reads no template
  of inventory: each `field_data` value is `***REDACTED***`, its keys kept. A recipe run is
  one of action `create_instance` or `destroy_instance`, or one of a driver that has a run
  of initiator `dynamic_instance` or a run on a hypervisor or an instance device of
  `dynamic_instances`. Every other run and every other column is left as it is, and an
  instance device keeps its `field_data`. The pass is one transaction. The downgrade
  changes nothing. \
  Enforced in: `services/execution/migrations/versions/0037_recipe_runs_follow_the_field_types.py` (`upgrade`, `rewrite_outputs`, `_recipe_drivers`, `output_by_the_rule`) \
  Pinned by: `services/execution/tests/test_recipe_runs_follow_the_field_types.py` (`test_every_shape_of_run`, `test_more_rows_than_one_batch`, `test_the_count_is_logged`, `test_the_form_is_the_one_a_run_gets_when_the_template_names_no_fields`); `services/execution/tests/test_recipe_runs_follow_the_field_types_live_pg.py` (`test_every_shape_of_run`, `test_more_rows_than_one_batch`, `test_runs_are_written_while_the_migration_runs`)

**Out of scope.** How the sandbox writes the context file and applies resource limits
(`device-configuration.md`).

### 8.4 Judging a recipe's result

**What it does.** HERD decides whether a hypervisor instance was really created or
destroyed by the recipe's own answer, and by a stricter rule than for physical drivers,
because an instance that cannot be proven created must not be recorded as if it were.

**Surfaces.** `services/execution/app/services/recipe_result.py`, shared by the
consumer and the package validator.

**Rules.**

- **DYN-RESULT-1.** A `create_instance` or `destroy_instance` result succeeds only when
  the sandbox call completed and the recipe returned an object whose `success` is true;
  a missing `success` key, or no object at all, is a failure. \
  Enforced in: `services/execution/app/services/recipe_result.py` (`recipe_reported_success`); `services/execution/app/services/execution_service.py` (`driver_result_failed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_bare_data_output_diverges_on_missing_success_key`, `test_output_none_diverges_on_missing_success_key`, `test_explicit_output_failure_agrees_on_both_helpers`, `test_explicit_output_success_agrees_on_both_helpers`, `test_transport_failure_agrees_on_both_helpers`)
- **DYN-RESULT-2.** A successful create's `instance_ref` must be a string with at least
  one non-space character that `dynamic_instances.instance_ref` (a `String(255)`) stores
  unchanged: no NUL character (issue #1764), no surrogate code point, and at most 255
  characters (issue #1804; before it a longer ref failed the ledger write on every
  redelivery until the retries ran out). A ref is an identity, so it is never escaped or
  cut the way a transcript value is (CFG-EXEC-15): it is accepted only when
  `driver_sandbox.storable_driver_value` returns it unchanged. Anything else counts as
  no ref. \
  Enforced in: `services/execution/app/services/recipe_result.py` (`created_instance_ref`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_success_without_instance_ref_is_a_failed_create`); `services/execution/tests/test_driver_values_storable.py` (`test_an_instance_ref_is_accepted_only_as_its_column_stores_it`); `services/execution/tests/test_driver_text_nul_live_pg.py` (`test_a_256_character_instance_ref_is_refused_by_its_column_and_is_no_ref`)
- **DYN-RESULT-3.** The package validator judges `create_instance` and both
  `destroy_instance` steps with the same two functions, a create's `field_data` with
  the same rule (DYN-RESULT-5), and `login` and `logout` with the consumer's session
  rule (DYN-CREATE-17). As in the consumer, a create's success and ref are judged
  before its `field_data`: a create that breaks both reports the success and ref rule
  alone. \
  Enforced in: `services/execution/app/services/package_validator.py` (`_step_verdict`, `recipe_reported_success`, `created_instance_ref`, `field_data_problem`, `recipe_session_succeeded`) \
  Pinned by: `services/execution/tests/test_package_validator.py` (`test_validator_shares_the_consumer_predicates`, `test_create_that_the_consumer_would_reject_fails_validation`, `test_destroy_without_a_success_key_fails_validation`, `test_login_is_judged_by_the_consumer_session_rule`, `test_create_whose_field_data_cannot_be_sent_fails_validation`, `test_create_whose_field_data_can_be_sent_passes_validation`, `test_a_create_that_breaks_both_rules_reports_the_success_and_ref_rule`, `test_a_create_whose_field_data_is_accepted_always_fits_the_report`)
- **DYN-RESULT-4.** A run record's status follows the physical runs' rule: `FAILED`
  when the sandbox call failed or the returned object carries a present, falsy
  `success` (with the recipe's own `error`, or `driver reported failure`), else
  `SUCCESS`; the output is stored either way, as DYN-CTX-6 says (issue #1027). A create or destroy with no
  `success` key is a `SUCCESS` row that the flows still treat as failed (DYN-RESULT-1). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_run_recipe_step`); `services/execution/app/services/execution_service.py` (`driver_result_failed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_recipe_run_status_follows_the_recipe_verdict`, `test_create_login_payload_failure_is_a_failed_create`)

- **DYN-RESULT-5.** A successful create's `field_data` must be one the device create
  can send as UTF-8 JSON and inventory can answer for (issue #1835): a missing key, null,
  false, 0, an empty string, an empty array, and an empty object are each sent as an
  empty object, as before; any other value that is not an object is refused, and so, at
  any depth, is a key or a string holding a surrogate code point (high or low, U+D800 to
  U+DFFF) and a number that is not finite (NaN, Infinity, -Infinity), and so is an
  object or array nested deeper than `FIELD_DATA_MAX_DEPTH` (63) levels, the
  `field_data` object itself being level 1. The bound is inventory's own request bound
  (`herd_common.json_depth.JSON_OBJECT_MAX_DEPTH`, INV-COL-7, issue #1842), so the
  consumer refuses exactly the depths inventory would answer 422 for, before anything
  is sent; it is one under the validation report's (CFG-VAL-9), so a create output
  holding an accepted `field_data` always fits the report. Nothing else is refused: a
  NUL and any integer pass, and inventory judges them (INV-DYN-3). The answer is fixed text naming
  the first problem in document order by its key path (`field_data["vm"]["disks"][0]`)
  or the JSON type, never the value: a too-deep value as `<path> is nested deeper than
  63 levels`, naming the first container past the bound. Each key in a path is the JSON
  text of its first 64 characters, followed by `...` when it is longer, and a path of
  more than 16 segments keeps the first 8 and the last 8 with `...` between, so the
  text stays under 6,500 characters whatever the value holds (before the review
  of issue #1835 a 1 MB key made a 1 MB text, logged twice). The validator reports it
  followed by `FIELD_DATA_RULE`. \
  Enforced in: `services/execution/app/services/recipe_result.py` (`field_data_problem`, `_field_data_path`, `json_type_name`, `FIELD_DATA_RULE`, `FIELD_DATA_MAX_DEPTH`); `services/common/herd_common/json_depth.py` (`JSON_OBJECT_MAX_DEPTH`) \
  Pinned by: `services/execution/tests/test_recipe_field_data.py` (`test_a_field_data_the_device_create_cannot_carry_is_named_by_path_or_type`, `test_a_field_data_the_device_create_can_carry_is_accepted`, `test_a_falsy_field_data_is_accepted_as_an_empty_object`, `test_every_refused_value_is_one_the_request_cannot_encode`, `test_every_accepted_value_encodes_and_reads_back_unchanged`, `test_the_first_problem_in_document_order_is_named`, `test_the_problem_never_quotes_a_value`, `test_the_depth_bound_is_measured_from_the_field_data_object`, `test_the_depth_bound_is_the_one_inventory_refuses_past`, `test_a_depth_problem_is_named_in_document_order`, `test_the_depth_bound_is_under_what_a_dict_field_can_serialize`, `test_a_value_as_deep_as_the_decoder_allows_is_judged_without_recursion`, `test_the_problem_text_is_bounded_whatever_the_keys_hold`); `services/execution/tests/test_package_validator.py` (`test_a_create_whose_field_data_is_accepted_always_fits_the_report`)

**Out of scope.** The validator's dry-run lifecycle (`device-configuration.md`); the
physical drivers' looser rule (`provisioning-and-wiring.md`).

### 8.5 The instance as an inventory device

**What it does.** A created instance becomes an ordinary inventory device so the
reservation can hold it and the rest of HERD can address it; the device is deleted when
the instance is destroyed.

**Surfaces.** `_create_dynamic_device` and `_delete_dynamic_device` in
`services/execution/app/services/nats_consumer.py`, calling inventory's
`POST /devices/internal` and `DELETE /devices/{device_id}/internal` (section 7). What
those routes do (the generated name, the `No Pool` group, `field_data` validation, the
`RESERVED` status, their 422 and 409 answers, and the delete's refusal of a
non-dynamic device) is specified in `inventory.md` (INV-DYN-1 to INV-DYN-9, INV-DEL-9,
INV-STATUS-3); this section keeps execution's side and the consequences for the
reservation, which is why its numbering starts at DYN-DEVICE-9.

**Rules.**

- **DYN-DEVICE-9.** Execution treats a delete answer of 204 or 404 as done (404 meaning
  already gone, after which a teardown asks whether the request has another device,
  DYN-DESTROY-19), raises `TransientUpstreamError` on a 5xx or transport error, and treats
  any other answer, a 409 included, as not deleted; a 499 is not a 5xx. The delete
  carries the internal token and a 10 second timeout. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_delete_dynamic_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_delete_dynamic_device_maps_status_codes`, `test_delete_dynamic_device_raises_on_transport_error`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_the_device_delete_carries_the_token_and_ten_seconds`)
- **DYN-DEVICE-10.** The instance device joins the "No Pool" device group like every
  new device (`inventory.md`, INV-DYN-6), and its visibility is also granted through the
  reservation that holds it: a non-admin sees it, and may name it in a reservation edit
  (RES-PATCH-7), while one of their own `PENDING_PROVISION` or `ACTIVE` reservations holds
  it, whatever their permission on "No Pool" (`inventory.md`, INV-VIS-9; issue #1030).
  Their device list still leaves it out (INV-VIS-4); they open its page from the
  reservation's dialog (`reservations.md`, RES-VIEW-12; issue #2582). \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`_resolve_visible_device_ids`, `_instance_devices_held_by`); `services/reservations/app/routers/reservations.py` (`list_devices_held_by_user`, `update_reservation_by_id`) \
  Pinned by: `services/inventory/tests/test_dynamic_visibility.py` (`test_owner_sees_the_instance_device_their_live_reservation_holds`, `test_instance_device_not_held_by_the_caller_stays_hidden`, `test_who_may_read_the_page_of_each_device_of_a_reservation`); `tests/integration/test_dynamic_resources.py` (`test_non_admin_owner_sees_and_keeps_their_instance_in_a_mixed_edit`); `tests/e2e/test_reservation_device_pages_playwright.py` (`test_the_holder_opens_their_instances_page_and_an_ended_reservation_offers_none`)
- **DYN-DEVICE-11.** Reservations treats an instance device like any exclusive device
  when the reservation ends or the device is removed: it is set `AVAILABLE`
  (RES-HOLD-5, RES-PATCH-10) independently of execution's delete, so it is `AVAILABLE`
  in inventory from that release until the delete, and stays so when teardown leaves its
  row live. \
  Enforced in: `services/reservations/app/services/reservation_service.py` (`_release_exclusive_devices_best_effort`); `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`) \
  Pinned by: none
**Out of scope.** The admin device routes, device groups, and visibility
(`inventory.md`, `identity-and-access.md`).

### 8.6 Undoing a create that lost to teardown

**What it does.** If a reservation ends while one of its instances is still being
created, the create notices it lost the race and destroys what it just made, so no
instance or device is left behind without a ledger row.

**Surfaces.** `_destroy_orphaned_instance` and the compare-and-swap branches of
`_provision_one_instance` in `services/execution/app/services/nats_consumer.py`.

**Rules.**

- **DYN-COMP-1.** When recording the `instance_ref` loses because teardown retired the
  row, the create destroys the instance by that ref, creates no device, logs
  `dynamic_instance_create_lost_to_teardown`, and abandons the event (DYN-CREATE-26). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_destroy_orphaned_instance`, `_log_lost_to_teardown`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_between_create_and_instance_ref_destroys_created_instance`)
- **DYN-COMP-2.** When the write that names the device, or the `ACTIVE` flip after it, loses, the create destroys the instance by ref,
  then deletes the device it just created, logs
  `dynamic_instance_create_lost_to_teardown`, and abandons the event. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_materialize_device`, `_provision_one_instance`, `_delete_dynamic_device`, `_destroy_orphaned_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_between_instance_ref_and_active_flip_leaves_no_orphan`); `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_a_teardown_beside_a_create_leaves_nothing`); `services/execution/tests/test_an_instances_device_goes_with_its_teardown_live_pg.py` (`test_a_row_retired_before_its_device_is_named_undoes_the_create`)
- **DYN-COMP-3.** In that branch the destroy runs before the device delete and never
  raises, so a failing delete cannot skip it. A delete that answers neither 204 nor 404,
  or fails with a 5xx or transport error, is not raised (a redelivery would be refused by
  the corroboration gate): `dynamic_instance_compensation_device_left` is logged with the
  request id, reservation id, and device id (issue #1028). The teardown that retired the
  row has dealt with the device by then (DYN-DESTROY-18), so the delete answers 404; the log
  line remains for a row an execution from before issue #2674 retired. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_delete_compensated_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_lost_active_flip_destroys_even_when_the_device_delete_fails`)
- **DYN-COMP-4.** A create that failed or returned no ref re-reads its row; when
  teardown retired it meanwhile, the create runs a keyed compensating destroy, logs
  `dynamic_instance_create_lost_to_teardown`, and abandons the event instead of raising. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_failed_create_after_teardown_retired_the_row_is_compensated`)
- **DYN-COMP-5.** The compensating destroy runs `login`, then `destroy_instance` with
  the ref or, with none, `instance_ref=None`, then `logout`; it logs
  `dynamic_instance_compensated` on success and `dynamic_instance_compensation_failed`
  otherwise, and never raises. That line carries the request id and names the
  instance by its ref, or `(keyed by request id)` when it has none. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_destroy_orphaned_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_compensation_without_instance_ref_runs_keyed_destroy`, `test_compensation_keyed_destroy_failure_is_logged_not_raised`, `test_failed_compensating_destroy_is_logged_not_raised`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_compensating_destroy_line_names_the_instance_it_destroyed`)
- **DYN-COMP-6.** The compensating destroy often repeats a destroy teardown already
  made; that is safe only because `destroy_instance` must be idempotent. By decision
  (Determinism contract in [DRIVERS.md](../DRIVERS.md); the comment at the `ACTIVE`-flip
  branch of `_materialize_device`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_materialize_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_between_instance_ref_and_active_flip_leaves_no_orphan`)
- **DYN-COMP-7.** When the compensation's `login` fails (DYN-CREATE-17), neither
  `destroy_instance` nor `logout` runs, and `dynamic_instance_compensation_failed` is
  logged. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_destroy_orphaned_instance`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_compensation_login_failure_runs_no_destroy`)
- **DYN-COMP-8.** When inventory answers the device create with 410, the request is closed
  (`inventory.md`, INV-DYN-16): its teardown has begun, whether or not it has retired the row
  yet. The create destroys the instance by its ref, gets no device, logs
  `dynamic_instance_create_lost_to_teardown`, and abandons the event; no failure is reported
  and the event is not dead-lettered. The row is left to the teardown. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_create_dynamic_device`, `_materialize_device`); `services/execution/app/services/instance_device.py` (`InstanceRequestClosed`) \
  Pinned by: `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_a_create_refused_by_a_closed_request_undoes_its_machine`, `test_a_teardown_beside_a_create_leaves_nothing`)

**Out of scope.** Instances the recipe created under a name not derived from the request
id: HERD cannot find them (DYN-CONTRACT-3).

### 8.7 Tearing instances down

**What it does.** When a reservation ends, or a user removes an instance's device from
a live reservation, execution destroys the instance on the hypervisor and deletes its
device. When it cannot prove the instance is gone, it keeps the ledger row as a record
that the instance may still exist and tells the operator.

**Surfaces.** `_execute_dynamic_teardown`, `_teardown_one_instance`, and
`_teardown_attempt` in `services/execution/app/services/nats_consumer.py`, called from
`handle_reservation_event` after the wiring teardown (WIRE-DISPATCH-3). Operator
guidance: [TROUBLESHOOTING.md](../TROUBLESHOOTING.md).

**Rules.**

- **DYN-DESTROY-1.** `reservation.cancelled`, `completed`, and `failed` tear down every
  live row of the reservation (DYN-LEDGER-7). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`, `DYNAMIC_TEARDOWN_EVENTS`, `_execute_dynamic_teardown`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_handle_cancelled_event_dispatches_ledger_teardown`); `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_happy_path_destroys_and_marks_destroyed`); `tests/integration/test_dynamic_resources.py` (`test_cancel_tears_down_the_dynamic_instance`)
- **DYN-DESTROY-2.** `reservation.updated` tears down only the `ACTIVE` rows whose device
  id is in `removed_device_ids`. A `CREATING` row is never selected this way, also when it
  names its device: its create is still to succeed or to fail, and a reservation holds no
  instance before its row is `ACTIVE`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`handle_reservation_event`, `_execute_dynamic_teardown`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_updated_only_removed_devices`); `services/execution/tests/test_nats_consumer.py` (`test_updated_removed_devices_drive_dynamic_teardown_only`); `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_an_edit_that_names_the_device_waits_until_the_instance_is_active`)
- **DYN-DESTROY-3.** With no candidate row, teardown makes no call. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_execute_dynamic_teardown`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_destroyed_row_is_noop`)
- **DYN-DESTROY-4.** For each row, teardown reads the row's template, hypervisor, and
  secret, loads the recipe, and runs `login`, `destroy_instance`, and `logout`; `logout`
  runs whatever `destroy_instance` returned. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_happy_path_destroys_and_marks_destroyed`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_teardown_loads_the_recipe_package_as_the_template_names_it`)
- **DYN-DESTROY-5.** `destroy_instance` always receives the `instance_ref` keyword: the
  row's ref, or `None` for a row without one in any status (the keyed destroy, with
  `HERD_request_id` in the context). There is no capability flag, by decision
  ([DRIVERS.md](../DRIVERS.md), Determinism contract; CHANGELOG, issue #937). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_happy_path_destroys_and_marks_destroyed`, `test_teardown_creating_without_instance_ref_runs_keyed_destroy`, `test_keyed_destroy_on_active_row_without_ref_destroys_and_deletes_device`); `tests/integration/test_dynamic_resources.py` (`test_failed_create_is_destroyed_by_keyed_teardown`)
- **DYN-DESTROY-6.** After a successful destroy, the device the row names is
  deleted through the internal route (DYN-DEVICE-9); then the row is marked `DESTROYED`
  against the snapshot teardown read (DYN-LEDGER-5). A row that names no device by then has
  none: inventory was asked before the destroy (DYN-DESTROY-18). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_retire_destroyed`, `_delete_device_of_row`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_happy_path_destroys_and_marks_destroyed`, `test_keyed_destroy_on_active_row_without_ref_destroys_and_deletes_device`); `tests/integration/test_dynamic_resources.py` (`test_cancel_tears_down_the_dynamic_instance`)
- **DYN-DESTROY-7.** A missing template, hypervisor, or secret (DYN-CREATE-9; a token
  refusal is DYN-DESTROY-17's), a broken recipe package
  (`DriverPackageError`), a failed `login` (DYN-CREATE-17), a failed or raising
  `destroy_instance`, or a device delete that answers neither 204 nor 404 leaves the row
  in its status and the event is acked; nothing is raised. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_retire_destroyed`, `_delete_device_of_row`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_driver_failure_leaves_active_and_acks`, `test_keyed_destroy_that_cannot_run_leaves_row_creating`, `test_keyed_destroy_login_failure_leaves_row_creating`, `test_legacy_recipe_keyed_destroy_raises_row_stays_creating`, `test_teardown_broken_package_still_acks_with_row_live`, `test_teardown_login_payload_failure_leaves_row_live`); `tests/integration/test_dynamic_resources.py` (`test_failed_keyed_destroy_leaves_ledger_row_creating`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_teardown_that_cannot_read_a_recipe_resource_leaves_the_row_live`)
- **DYN-DESTROY-8.** Any other recipe load failure during teardown, a package download
  failure (`RuntimeError` from `load_driver`) first of all, a download that does not
  hash to the template's SHA256 included, raises
  `TransientUpstreamError` with the exception's class name only, before any recipe call
  and with the row unchanged, so the terminal event is nacked and the redelivery
  destroys the instance, as the create path retries it (DYN-CREATE-13; issue #1029). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`); `services/execution/app/services/driver_loader.py` (`load_driver`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_recipe_download_failure_naks_then_redelivery_destroys`, `test_teardown_recipe_digest_mismatch_is_transient_and_leaves_the_row`)
- **DYN-DESTROY-9.** A row without a ref left live logs
  `dynamic_instance_keyed_destroy_failed` with `request_id`, `reservation_id`,
  `ledger_status`, and a `reason` of `recipe_config_missing`, `recipe_load_failed`,
  `login_failed`, or `destroy_failed`, and never the driver's text. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_log_keyed_destroy_failed`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_keyed_destroy_driver_failure_leaves_row_creating_and_logs`, `test_keyed_destroy_that_cannot_run_leaves_row_creating`, `test_keyed_destroy_login_failure_leaves_row_creating`, `test_legacy_recipe_keyed_destroy_raises_row_stays_creating`)
- **DYN-DESTROY-10.** A row with a ref left live logs a plain error with no fixed log
  action. By decision (docstring of
  `test_by_ref_destroy_failure_does_not_emit_the_keyed_action`). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_by_ref_destroy_failure_does_not_emit_the_keyed_action`)
- **DYN-DESTROY-11.** A device delete that answers neither 204 nor 404 after a
  successful destroy leaves the row live and logs `dynamic_instance_device_delete_failed`
  with `request_id`, `reservation_id`, `device_id`, and the row's real `ledger_status`,
  for a row with or without a ref; the keyed action is not logged, since the destroy
  succeeded (issue #1027). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_delete_device_of_row`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_device_delete_failure_after_destroy_logs_fixed_action`)
- **DYN-DESTROY-12.** A 5xx or transport error deleting the device after a successful
  destroy raises `TransientUpstreamError`, so the event is nacked and the row is left as
  it was. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_delete_device_of_row`, `_delete_dynamic_device`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_transient_delete_raises`)
- **DYN-DESTROY-13.** When the `DESTROYED` compare-and-swap loses, teardown re-reads the
  row: a row that is gone or no longer live ends the loop, otherwise it tears down what
  the row now holds. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_one_instance`); `services/execution/app/services/instance_device.py` (`live_row`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_loses_cas_to_a_landing_create_then_destroys_what_it_holds`); `services/execution/tests/test_dynamic_instance_edges.py` (`test_a_row_removed_while_its_destroy_ran_ends_the_teardown_after_one_destroy`)
- **DYN-DESTROY-14.** After three passes that each lose the compare-and-swap, the row is
  left live and `dynamic_instance_teardown_contended` is logged with the request id,
  reservation id, ledger status, and attempt count. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_one_instance`, `DYNAMIC_TEARDOWN_MAX_ATTEMPTS`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_that_keeps_losing_the_cas_leaves_the_row_live`)
- **DYN-DESTROY-15.** Nothing retries a row teardown left live on a timer; only a
  redelivered or re-published terminal event runs teardown again, and it does run again,
  since recipe steps are not deduplicated. By decision (`docs/TROUBLESHOOTING.md`,
  `dynamic_instance_keyed_destroy_failed`; issue #937, option B not taken). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_execute_dynamic_teardown`, `_run_recipe_step`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_rerun_retries_a_failed_keyed_destroy`)
- **DYN-DESTROY-16.** Teardown runs as the event's `user_id`, and its run records carry
  the row's `hypervisor_id` as device id and the initiator `dynamic_instance`, as every
  recipe step's run does (CFG-RUN-10), so they do not read as runs that user started. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_teardown_attempt`, `_run_recipe_step`) \
  Pinned by: none
- **DYN-DESTROY-17.** A 5xx or transport error, or a 401 or 403 (an
  `INTERNAL_API_TOKEN` rotation), or a 200 whose body DYN-CREATE-10 does not take,
  reading the row's template, hypervisor, or secret
  during teardown raises `TransientUpstreamError` the same way, before any recipe call
  and with the row unchanged, so the terminal event is nacked and the redelivery
  destroys the instance (#1203 for the template, #1216 and #2032 for the hypervisor and secret). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_fetch_recipe_deps`, `_teardown_attempt`); `services/execution/app/services/wiring/upstream.py` (`_raise_if_token_refused`, `_object_body`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_teardown_template_read_auth_error_raises_and_leaves_row_unchanged`, `test_teardown_config_read_auth_error_raises_and_leaves_row_unchanged`, `test_teardown_config_read_5xx_or_transport_error_raises_and_leaves_row_unchanged`, `test_teardown_with_an_unusable_secret_body_leaves_the_row_then_redelivery_destroys`, `test_a_terminal_message_with_an_unusable_secret_body_is_naked`)
- **DYN-DESTROY-18.** Before each teardown pass, a row that names no device has its request
  closed in inventory (`POST /devices/internal/requests/{request_id}/close`, internal token,
  10 seconds a phase and 20 in all), which answers the device the request has and stores none
  for it from then on (`inventory.md`, INV-DYN-16). A device answered is written on the row
  (DYN-LEDGER-10) before any recipe call and logged as `dynamic_instance_unrecorded_device`.
  So whatever step a create stopped at, its teardown deletes the device it made, and a
  teardown that stops, or cannot destroy the instance, leaves a row that names the device.
  The device is found by the request id alone, never by its name. The answer "no device" is
  read only from a 200 whose object holds the `request_id` that was asked about and a null
  `device_id`; any other answer, a 404 included (an inventory without the route), and no
  answer raise `TransientUpstreamError`: nothing is destroyed or deleted, the row stays as it
  is, and the event is nacked. A row that names a device is not asked about. Issue #2674. \
  Enforced in: `services/execution/app/services/instance_device.py` (`row_naming_its_device`, `name_unrecorded_device`, `close_instance_request`, `_device_answered`); `services/execution/app/services/nats_consumer.py` (`_teardown_one_instance`) \
  Pinned by: `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_a_create_that_stopped_is_undone_by_the_end_of_its_reservation`, `test_a_teardown_beside_a_create_leaves_nothing`, `test_no_answer_about_the_device_is_never_read_as_no_device`, `test_no_answer_about_the_device_is_a_transient_error`, `test_an_ask_that_never_ends_is_given_up`, `test_the_ask_carries_the_token_and_ten_seconds`, `test_only_this_requests_device_is_deleted`, `test_a_teardown_that_cannot_destroy_leaves_a_row_that_names_the_device`, `test_the_found_device_is_logged_by_id`, `test_a_row_retired_while_its_device_was_asked_for_ends_the_teardown`, `test_a_create_and_a_teardown_in_which_nothing_went_wrong`); `services/execution/tests/test_an_instances_device_goes_with_its_teardown_live_pg.py` (`test_a_create_that_finishes_while_its_device_is_asked_for_is_torn_down`, `test_creates_and_teardowns_that_meet_at_random_leave_nothing`); `tests/integration/test_dynamic_resources.py` (`test_a_device_its_create_never_recorded_goes_with_the_cancelled_booking`)
- **DYN-DESTROY-19.** When the delete of the device a row names answers 404, the request is
  closed and asked about in the same way: a create sent again after someone else deleted that
  device may have stored another. One that is found is written on the row, and the teardown
  goes again from there (DYN-DESTROY-13). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_delete_device_of_row`) \
  Pinned by: `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (`test_a_device_stored_after_the_named_one_was_deleted_is_found`)

**Out of scope.** The wiring freeze and wiring teardown that run first
(`provisioning-and-wiring.md`); the device release reservations makes
(`reservations.md`).

### 8.8 A provisioning event that cannot be processed

**What it does.** When execution gives up on a `provision_requested` event, it tells
reservations that provisioning failed so the reservation fails at once instead of
waiting for the timeout, and leaves the cleanup to the normal teardown.

**Surfaces.** `_maybe_post_provision_failure` in
`services/execution/app/services/nats_consumer.py`, called from
`process_reservation_message` on both dead-letter paths.

**Rules.**

- **DYN-DLQ-1.** A dead-lettered `provision_requested` (first-delivery permanent error,
  or the fifth delivery) posts one failure callback
  `{succeeded: false, device_ids: [], error: "provisioning failed: <ClassName>"}`; it is
  attempted once and any error is logged and swallowed. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`, `_maybe_post_provision_failure`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_missing_template_is_permanent_dlq_with_failure_callback`, `test_maybe_post_provision_failure_posts_failed_callback`, `test_maybe_post_provision_failure_swallows_callback_error`, `test_reservations_outage_through_max_deliver_dead_letters_without_a_create`); `services/execution/tests/test_nats_consumer.py` (`test_process_message_permanent_error_sanitizes_provision_failure_reason`, `test_process_message_max_deliver_sanitizes_provision_failure_reason`)
- **DYN-DLQ-2.** The reason names only the exception class; the exception's text stays
  in this service's log record. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`process_reservation_message`) \
  Pinned by: `services/execution/tests/test_nats_consumer.py` (`test_process_message_permanent_error_sanitizes_provision_failure_reason`); `services/execution/tests/test_nats_consumer_dynamic.py` (`test_broken_package_dlqs_on_first_delivery_with_failure_callback`)
- **DYN-DLQ-3.** No callback is posted for any other dead-lettered event, or for a
  `provision_requested` without `reservation_id`. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_maybe_post_provision_failure`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_maybe_post_provision_failure_ignores_other_events`, `test_maybe_post_provision_failure_ignores_missing_reservation_id`)
- **DYN-DLQ-4.** Dead-lettering destroys nothing: rows stay as they are until the
  `reservation.failed` that the callback causes tears them down. By decision (docstring
  of `_maybe_post_provision_failure`: tearing down here would race the teardown
  handler). \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_maybe_post_provision_failure`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_broken_package_leaves_row_creating_for_teardown`); `tests/integration/test_dynamic_resources.py` (`test_failed_create_is_destroyed_by_keyed_teardown`)

**Out of scope.** The dead-letter publish itself (`provisioning-and-wiring.md`,
WIRE-CONSUME-9, WIRE-CONSUME-11).

### 8.9 The Hypervisor recipe contract

**What it does.** A recipe is an ordinary driver package of connection type
`Hypervisor`. HERD checks only that it has the right methods; the rest of the contract
is a set of obligations on the recipe author that make redelivery and teardown safe.

**Surfaces.** `REQUIRED_METHODS` in `services/execution/app/services/driver_loader.py`;
the contract text in [DRIVERS.md](../DRIVERS.md) (Hypervisor driver contract); the
reference recipe `drivers/mock_hypervisor/`.

**Rules.**

- **DYN-CONTRACT-1.** A `Hypervisor` package must define `login`, `logout`,
  `create_instance`, `destroy_instance`, and `status`; a package missing one fails
  validation. \
  Enforced in: `services/execution/app/services/driver_loader.py` (`REQUIRED_METHODS`, `validate_driver`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_required_methods_registers_hypervisor`, `test_valid_hypervisor_recipe_passes_validation`, `test_recipe_missing_destroy_instance_fails_validation`)
- **DYN-CONTRACT-2.** The dynamic flows never call `status`, and call `create_instance`
  with no keyword arguments. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`) \
  Pinned by: none
- **DYN-CONTRACT-3.** A recipe must name its instance from `HERD_request_id`, reuse an
  instance that already carries that name, resolve a keyed destroy by the same name, and
  report success for an instance that does not exist; HERD cannot check this and relies
  on it (DYN-CREATE-7, DYN-COMP-6, DYN-DESTROY-5). By decision
  ([DRIVERS.md](../DRIVERS.md), Determinism contract). \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`_instance_name`, `create_instance`, `destroy_instance`) \
  Pinned by: `tests/unit/test_mock_hypervisor_driver.py` (`test_create_instance_is_deterministic_per_request_id`, `test_keyed_destroy_derives_the_create_name_from_request_id`, `test_destroy_instance_succeeds_and_is_idempotent`)
- **DYN-CONTRACT-4.** The reference recipe names its instance `mock-vm-<request id>`
  and returns `{success, instance_ref, field_data}`, where `field_data` holds a
  management address derived from the request id and the `HERD_image` default when one
  is set; without `HERD_request_id` it reports failure. \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`create_instance`, `_derive_mgmt_address`) \
  Pinned by: `tests/unit/test_mock_hypervisor_driver.py` (`test_create_instance_success_shape`, `test_create_instance_echoes_template_image_field`, `test_create_instance_without_request_id_reports_failure`)
- **DYN-CONTRACT-5.** The reference recipe's keyed destroy reports
  `{success: true, instance_ref: <derived name>, keyed: true}`, a destroy by ref carries
  no `keyed` flag, and a keyed destroy without `HERD_request_id` reports failure. \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`destroy_instance`) \
  Pinned by: `tests/unit/test_mock_hypervisor_driver.py` (`test_keyed_destroy_derives_the_create_name_from_request_id`, `test_destroy_by_ref_is_not_flagged_keyed`, `test_keyed_destroy_without_request_id_reports_failure`)
- **DYN-CONTRACT-6.** The reference recipe reads the test seams `HERD_mock_fail_actions`
  (named actions return `{success: false}`), `HERD_mock_raise_actions` (named actions
  raise), and `HERD_mock_sleep_ms` (every call sleeps), from template field defaults. \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`_maybe_inject`) \
  Pinned by: `tests/unit/test_mock_hypervisor_driver.py` (`test_fail_injection_returns_unsuccessful_result`, `test_raise_injection_raises`, `test_sleep_injection_delays_each_call`, `test_keyed_destroy_honors_dry_run_and_fail_injection`)
- **DYN-CONTRACT-7.** Naming `login` in `HERD_mock_fail_actions` fails a create and a
  teardown (DYN-CREATE-17): no `create_instance` or `destroy_instance` runs, and the
  login run rows are `FAILED`. \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`_maybe_inject`); `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_teardown_attempt`) \
  Pinned by: `tests/integration/test_dynamic_resources.py` (`test_failed_recipe_login_never_creates_and_lands_failed`); `services/execution/tests/test_nats_consumer_dynamic.py` (`test_create_login_payload_failure_is_a_failed_create`)
- **DYN-CONTRACT-8.** The reference recipe declares `supports_dry_run`, flags every
  result `simulated` under dry run, and its `status` never raises. \
  Enforced in: `drivers/mock_hypervisor/driver.py` (`_flag_simulated`, `status`); `drivers/mock_hypervisor/driver_metadata.json` (`supports_dry_run`) \
  Pinned by: `tests/unit/test_mock_hypervisor_driver.py` (`test_metadata_declares_hypervisor_and_dry_run`, `test_dry_run_flags_simulated`, `test_status_reports_reachable_and_never_raises`)

**Out of scope.** The stricter rules for AI-drafted recipes and the validator's dry run
(`ai-features.md`, `device-configuration.md`).

### 8.10 Booking instances in the browser

**What it does.** In the Create Reservation dialog a user adds rows of "template and
count"; in the topology editor a user can drag a dynamic template onto the canvas as a
placeholder, set its count, and reserve the topology with those instances included.
Admins author dynamic templates in the template editor.

**Surfaces.** `frontend/src/components/reservations/CreateReservationModal.tsx`,
`frontend/src/components/reservations/ReservationDetailModal.tsx`,
`frontend/src/components/equipment-browser/EquipmentBrowser.tsx`,
`frontend/src/components/topology-editor/nodes/DynamicPlaceholderNode.tsx`,
`frontend/src/pages/TopologyEditorPage.tsx`, `frontend/src/lib/canvasNodes.ts`,
`frontend/src/stores/topologyStore.ts`, `frontend/src/pages/TemplateEditorPage.tsx`,
`frontend/src/pages/TemplatesPage.tsx`.

**Rules.**

- **DYN-UI-1.** The dialog's Dynamic instances block adds rows of template and count;
  with no dynamic template the add button is disabled and "No dynamic templates
  available" is shown. While the list is out the block says `Loading dynamic templates...`,
  and a list that could not be read shows `Could not load dynamic templates.` with the
  reason and Retry (issue #2399). \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`); `frontend/src/components/ui/ReadFailure.tsx` (`ReadFailure`); `frontend/src/components/reservations/DynamicInstancesField.tsx` (`DynamicInstancesField`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`disables the add button and shows a hint when no dynamic templates exist`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`)
- **DYN-UI-2.** A row's count is clamped to whole numbers from 1 to 50, prefilled counts
  included. \
  Enforced in: `frontend/src/lib/dynamicEntries.ts` (`clampCount`, `MAX_DYNAMIC_REQUESTS`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`clamps the instance count to the 1..50 backend bounds`, `clamps an out-of-bounds prefilled count`)
- **DYN-UI-3.** When the rows total more than 50 instances, an alert reads "A
  reservation can include at most 50 dynamic instances" and Create is disabled. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`, `handleSubmit`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`disables Create and warns when the total dynamic requests exceed 50`)
- **DYN-UI-4.** Create is disabled while the dialog has no device and no dynamic row. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`disables Create when there are no devices and no dynamic requests`)
- **DYN-UI-5.** On submit each row becomes `count` repeated `{template_id}` items, and
  `dynamic_requests` is left out of the body when there are none. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`handleSubmit`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`submits a dynamic-only booking with empty device_ids and expanded dynamic_requests`, `submits a mixed booking with both device_ids and dynamic_requests`); `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`omits dynamic_requests entirely when the canvas has no placeholders`)
- **DYN-UI-6.** `initialDynamicEntries` prefills the rows when the dialog mounts. A row whose
  template the list does not hold, or whose list is out or failed, shows the words of
  DYN-UI-7 in place of the name, never another template. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`CreateReservationModal`); `frontend/src/components/reservations/DynamicInstancesField.tsx` (`DynamicInstancesField`) \
  Pinned by: `frontend/src/test/components/CreateReservationModal.test.tsx` (`prefills dynamic entries from initialDynamicEntries and expands them on submit`); `frontend/src/test/components/failedReadTable.test.tsx` (`is never shown as another one when %s`)
- **DYN-UI-7.** The reservation detail shows "Dynamic instances (N)" with one line per
  template and its count: the template's name, `Loading name` while the template list is
  out, `Unknown template` when it failed, and, when the list does not hold the template,
  `Unknown template` for an admin (whose list holds every one) and `Hidden template` for
  anyone else, who cannot tell a deleted template from a hidden one; never any part of
  the id, which is the words' tooltip (issue #2152). With no request the section is
  absent. \
  Enforced in: `frontend/src/components/reservations/ReservationDetailModal.tsx` (`groupDynamicRequests`, `ReservationDetailModal`); `frontend/src/lib/nameLabels.ts` (`templateLabel`) \
  Pinned by: `frontend/src/test/components/ReservationDetailModal.test.tsx` (`renders dynamic requests grouped by template with resolved names (issue #473), role %s`, `says Loading name for a dynamic template while the list is out, and Unknown template when it fails (issue #2152)`, `renders no dynamic instances section when the field is absent`, `renders no dynamic instances section when the array is empty`)
- **DYN-UI-8.** The equipment browser lists dynamic templates in their own collapsible
  section, absent when there are none (a list that could not be read says so, TOPO-UI-21);
  dragging one sets the
  `application/herd-dynamic-template` payload `{id, name, icon}`. \
  Enforced in: `frontend/src/components/equipment-browser/EquipmentBrowser.tsx` (`DynamicTemplateCard`, `DynamicTemplatesSection`) \
  Pinned by: `frontend/src/test/components/EquipmentBrowser.test.tsx` (`renders dynamic templates in their own section as drag sources`, `collapses and re-expands the dynamic templates section`, `omits the dynamic templates section when no dynamic templates exist`)
- **DYN-UI-9.** Dropping a dynamic template on the canvas adds one placeholder with
  count 1; dropping a template that already has a placeholder does nothing. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`onDrop`, `dynamicPrefill`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`dropping a dynamic template creates one placeholder with count 1; re-dropping the same template is a no-op`)
- **DYN-UI-10.** Dropping a dynamic template on a live reservation's canvas is refused
  with the toast "Dynamic instances are set when the reservation is created". \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`onDrop`) \
  Pinned by: none
- **DYN-UI-11.** A placeholder shows the template, a DYNAMIC tag, and a count field
  clamped to 1 to 50 that writes the count back to the canvas store. \
  Enforced in: `frontend/src/components/topology-editor/nodes/DynamicPlaceholderNode.tsx` (`DynamicPlaceholderNode`, `clampCount`); `frontend/src/stores/topologyStore.ts` (`setDynamicPlaceholderCount`) \
  Pinned by: `frontend/src/test/components/DynamicPlaceholderNode.test.tsx` (`renders the template name, DYNAMIC tag, and dashed purple ghost styling`, `writes an edited count back to the store node`, `clamps the count to the 1..50 backend bounds`)
- **DYN-UI-12.** A connection to or from a placeholder is refused with the toast
  "Dynamic placeholders have no ports, so no line can be drawn to one", and no edge is
  added. \
  Enforced in: `frontend/src/hooks/useLineRefusals.ts` (`useLineRefusals`); `frontend/src/lib/canvasConnect.ts` (`connectionRefusal`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`refuses a connection to a placeholder with a toast and creates no edge`)
- **DYN-UI-22.** Once the reservation is `ACTIVE` its instances are in its topology, each a
  node with its name, also when it was booked with no topology. What draws and keeps them is
  `topology.md` (TOPO-INST-1 to TOPO-INST-7), and how the dialog opens it is `reservations.md`
  (RES-FORK-19). A Commit there never destroys one (TOPO-INST-4). \
  Enforced in: `services/cabling/app/services/fork_instances.py` (`canvas_with_instances`); `frontend/src/lib/reservationStatus.ts` (`canEditForkAs`) \
  Pinned by: `tests/e2e/test_reservation_instances_playwright.py` (`test_two_booked_instances_are_in_the_running_topology_and_stay_booked`); `tests/integration/test_reservation_instances_in_the_fork.py` (`test_each_instance_is_drawn_once_and_no_save_loses_one`)
- **DYN-UI-13.** Saving the parent topology leaves placeholder nodes out of
  `canvas_data` and keeps them on the open canvas; the success toast then reads
  "Topology saved. Dynamic placeholders are not saved; reserve to keep them". By
  decision (issue #472, the comment in `handleSave`). \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`, `handleSave`); `frontend/src/lib/canvasNodes.ts` (`isDynamicPlaceholder`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`saving the parent topology excludes placeholder nodes from canvas_data`, `saving without placeholders keeps the plain success toast`)
- **DYN-UI-14.** Every persisted canvas also drops edges that touch a placeholder, and
  the fork save and fork autosave send the same placeholder-free canvas. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`persistableCanvas`) \
  Pinned by: none
- **DYN-UI-15.** Reserve Topology is enabled for a canvas holding only placeholders,
  and opens the dialog with one row per placeholder carrying its count. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`dynamicPrefill`, `TopologyEditorPage`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorDynamicPlaceholders.test.tsx` (`enables Reserve for a placeholder-only canvas (dynamic-only booking)`, `reserving sends device_ids plus dynamic_requests expanded count-per-template`)
- **DYN-UI-16.** The template editor offers the type "Dynamic (Hypervisor)"; for it the
  driver list, labelled Recipe Driver, shows only `Hypervisor` drivers, a Hypervisor
  selector appears, and the Hardware Identity block is hidden. \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`TemplateEditorPage`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.test.tsx` (`offers a Dynamic (Hypervisor) type option`, `dynamic type: shows a Recipe Driver selector filtered to Hypervisor-type drivers`, `dynamic type: shows a Hypervisor selector`, `dynamic type: does not require vendor/model (identity)`)
- **DYN-UI-17.** Saving a dynamic template without a recipe driver, or without a
  hypervisor, is refused in the browser with "Dynamic templates must have a recipe
  driver" or "Dynamic templates must have a hypervisor"; inventory enforces both again
  (`inventory.md`). \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`handleSave`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.test.tsx` (`dynamic type: Save requires a recipe driver`, `dynamic type: Save requires a hypervisor once a driver is chosen`, `dynamic type: a fully filled form saves with driver_id and hypervisor_id`)
- **DYN-UI-18.** Changing the type clears the chosen driver, and leaving `dynamic`
  clears the chosen hypervisor. \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`TemplateEditorPage`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.test.tsx` (`switching from dynamic back to device clears the driver and hypervisor selection`)
- **DYN-UI-19.** The templates list filters by type Dynamic, and Copy carries
  `template_type`, `driver_id`, and `hypervisor_id` to the new template. \
  Enforced in: `frontend/src/pages/TemplatesPage.tsx` (`TYPE_FILTER_OPTIONS`, `handleTypeFilterChange`, `handleCopy`) \
  Pinned by: `frontend/src/test/pages/TemplatesPage.test.tsx` (`offers a Dynamic option and filters by it (issue #473)`, `copies a dynamic template with template_type, driver_id, and hypervisor_id (issue #473)`)
- **DYN-UI-20.** Against a running stack, a dynamic-only booking made in the dialog
  reaches `ACTIVE` and can be cancelled from the detail dialog. \
  Enforced in: `frontend/src/components/reservations/CreateReservationModal.tsx` (`handleSubmit`) \
  Pinned by: `tests/e2e/test_flows_effects_playwright.py` (`test_reservation_create_dynamic_via_modal`)
- **DYN-UI-21.** Against a running stack, an admin registers a hypervisor and creates a
  dynamic template in the browser. \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`handleSave`) \
  Pinned by: `tests/e2e/test_dynamic_template_authoring_playwright.py` (`test_hypervisor_registration_and_dynamic_template_authoring`)

**Out of scope.** The rest of the topology editor and the reservation dialog
(`topology.md`, `reservations.md`); the hypervisor admin page (`inventory.md`).

### 8.11 Holding a live row's template and hypervisor

**What it does.** While a ledger row is live, every recipe step for it must run with
one driver and on one hypervisor, and teardown must be able to read both. Execution
answers inventory how many live rows name a template or a hypervisor; inventory asks
before it changes a dynamic template's driver or hypervisor, deletes a dynamic
template, or deletes a hypervisor, holding that row locked until it commits; and the
create reads the template and its row's hypervisor again under shared locks after its
row is committed. Issues #2004 and #2005 (option 1, the owner's decision of
2026-12-11).

**Surfaces.** Route `GET /internal/dynamic-instances/live-count` in
`services/execution/app/routers/executions.py`; `_hold_recipe` in
`services/execution/app/services/nats_consumer.py`; inventory's
`services/inventory/app/services/live_ledger.py` and the internal route
`GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal`.

**Rules.**

- **DYN-HOLD-1.** `GET /internal/dynamic-instances/live-count` answers `{live_rows}`, the
  number of `CREATING` and `ACTIVE` rows whose `template_id` is the `template_id`
  named, or whose `hypervisor_id` is the `hypervisor_id` named; a `DESTROYED` row never
  counts, and a row counts for its own template and its own hypervisor, whatever the
  template names now. Exactly one of the two is named; neither or both is 422 `Name
  exactly one of template_id or hypervisor_id`, and a value that is not a UUID is
  FastAPI's 422. Only the internal token admits a caller (403 `Invalid internal token`
  otherwise, a user's bearer token included). The count reads the partial indexes
  `ix_dynamic_instances_live_template` and `ix_dynamic_instances_live_hypervisor`
  (migration 0028), whose predicate `status IN ('CREATING', 'ACTIVE')` the query states
  with literal statuses, so a generic plan of the prepared statement can use them. \
  Enforced in: `services/execution/app/routers/executions.py` (`internal_dynamic_instance_live_count`, `LIVE_COUNT_KEY_DETAIL`, `_require_internal_token`); `services/execution/app/services/dynamic_instance_service.py` (`count_live_rows`); `services/execution/app/models/dynamic_instance.py` (`LIVE_PREDICATE`, `DynamicInstance`); `services/execution/migrations/versions/0028_dynamic_instances_live_indexes.py` (`upgrade`) \
  Pinned by: `services/execution/tests/test_dynamic_instance_live_rows.py` (`test_the_index_predicate_is_the_ledgers_live_statuses`, `test_the_route_counts_live_rows_naming_the_key`, `test_each_live_status_counts_and_destroyed_never_does`, `test_the_route_names_exactly_one_key`, `test_a_key_that_is_not_a_uuid_is_refused`, `test_the_route_refuses_without_the_internal_token`, `test_count_live_rows_takes_exactly_one_key`); `services/execution/tests/test_dynamic_instance_live_rows_live_pg.py` (`test_the_count_is_exactly_the_live_rows_of_the_key`, `test_the_partial_indexes_hold_the_live_predicate`, `test_the_count_statement_is_planned_on_the_partial_index`)
- **DYN-HOLD-2.** Inventory asks that route before four writes commit, and fails closed
  (`inventory.md`, INV-TPL-33, INV-TPL-19, INV-HYP-7): a dynamic template update that
  changes `driver_id`, or one that changes `hypervisor_id`, once INV-TPL-33's
  instance-device count is 0; a dynamic template delete once INV-TPL-19's device and
  port counts are 0; and a hypervisor delete once INV-HYP-7's template count is 0. A
  count above 0 is that write's 409; any answer that is not a 200 whose JSON object
  holds `live_rows` as a non-negative integer (`read_json_body`, `is_page_total`), a
  transport error, or no answer within `LIVE_ROWS_ASK_TIMEOUT_SECONDS` (3 s, the whole
  request) is 503 `The execution service could not say whether a dynamic instance still
  depends on this; nothing was changed. Try again once the execution service answers`;
  either way nothing changes, and the log line (`live_ledger_rows_unknown`) names the
  status, the reason code, or the exception class only. Each write holds its row from
  before its counts until it commits: the template row `FOR UPDATE`, the hypervisor row
  `FOR NO KEY UPDATE` (so a template insert or update naming the hypervisor, whose
  foreign key check takes only a key share, is not blocked, and the delete's foreign
  key then refuses the DELETE, INV-HYP-7). Every lock wait of the write's transaction
  is bounded by a `lock_timeout` of `ADMIN_LOCK_TIMEOUT_MS` (1 s); a wait past it answers
  409 `Another change to this template or hypervisor is in progress; nothing was
  changed. Try again`, so a second admin write never queues behind one that is asking.
  The arithmetic: a write holds its row at most the ask's 3 s plus two lock waits of
  1 s (its UPDATE's foreign key checks of a driver and a hypervisor; a DELETE's check
  can wait only on rows the counts would already have refused) plus its own statements,
  about 5 s. While it holds the row, a create's hold read (DYN-HOLD-3) and an instance
  device create (`inventory.md`, INV-DYN-1) of that template wait for it, at most those
  5 s; a plain read of the template or the hypervisor (a booking's template check, a
  create's or a teardown's first read, the editor) does not wait. By decision: these
  writes answer 503 while execution is down (`docs/TROUBLESHOOTING.md`). \
  Enforced in: `services/inventory/app/services/live_ledger.py` (`live_rows`, `refuse_while_live_rows`, `set_lock_timeout`, `refuse_lock_timeout`, `LIVE_ROWS_ASK_TIMEOUT_SECONDS`, `ADMIN_LOCK_TIMEOUT_MS`, `LIVE_ROWS_UNKNOWN_DETAIL`, `ROW_BUSY_DETAIL`); `services/inventory/app/services/template_service.py` (`_refuse_recipe_change_with_instances`, `_lock_template_row`, `delete_template`); `services/inventory/app/services/hypervisor_service.py` (`_lock_hypervisor_row`, `delete_hypervisor`) \
  Pinned by: `services/inventory/tests/test_live_ledger_rows.py` (`test_a_recipe_change_fails_closed_when_execution_cannot_answer`, `test_an_ask_past_its_timeout_fails_closed`, `test_a_dynamic_template_delete_asks_execution`, `test_a_hypervisor_delete_asks_execution`, `test_a_write_holds_its_row_for_less_than_a_hold_read_waits`, `test_a_lock_wait_past_the_timeout_answers_409_busy_after_a_rollback`, `test_another_database_error_is_left_to_the_caller`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_an_open_hold_read_makes_the_write_wait_then_count_the_row`, `test_a_second_write_on_a_held_row_answers_busy_while_the_first_asks`); `tests/unit/test_recipe_hold_timeouts.py` (`test_a_write_holds_its_row_for_less_than_the_hold_read_waits_for_one_lock`)
- **DYN-HOLD-3.** Every create delivery that reaches its recipe steps, a new row or an
  existing one, makes the hold read after its row is committed and before the recipe
  package is loaded or any recipe step runs: `GET
  /templates/{template_id}/recipe-hold/{hypervisor_id}/internal` with the row's
  hypervisor, which takes the template row and then that hypervisor row `FOR SHARE`
  and answers 200 `{template_found, driver_id, hypervisor_id, hypervisor_found}`; a
  template that is gone is `template_found` false, never a 404 (`inventory.md`,
  INV-DYN-12). Inventory waits for each of the two locks at most
  `RECIPE_HOLD_LOCK_TIMEOUT_MS` (8 s), so at most 16 s for both, then answers 503 `The
  template or the hypervisor is held by a change in progress; try again`. Execution's
  client waits `RECIPE_HOLD_READ_TIMEOUT_SECONDS` (18 s) per phase, above those 16 s, so
  a route that waits out both locks is heard, and below the read's 20 s deadline
  (`INTERNAL_READ_DEADLINE_SECONDS`), which bounds the whole read. Either the hold read
  takes the locks first, and a write that follows counts the committed row and is
  refused (DYN-HOLD-2), or it waits for a write that holds a lock and reads what that
  write committed. The create then: on `template_found` false, raises DYN-CREATE-8's
  `PermanentEventError`, and on `hypervisor_found` false DYN-CREATE-9's for the row's
  hypervisor, each after DYN-HOLD-4; on a `driver_id` or `hypervisor_id` that differs
  from the template this delivery read first, logs
  `dynamic_instance_template_changed_before_create` (request id, template id) and
  raises `TransientUpstreamError` `template <id> changed after request <id> read it`,
  so the event is nacked with nothing run and the next delivery reads the template
  again with its row in place; with the same values, goes on.
  Only that 200 says "gone". Every other answer raises `TransientUpstreamError`, so the
  event is nacked with nothing run and no row retired: a transport error, a 5xx, a 401
  or 403, any other status but 200 (`hold template <id>: upstream <status>`), and a 200
  without the four fields, `template_found` and `hypervisor_found` booleans and each id
  a string or null (`hold template <id>: upstream answered with a malformed body
  (<reason>)`). A
  404 is one of them, whatever its body: the route never answers 404, so a 404 is a
  server without the route (an inventory older than the hold route answers FastAPI's
  `{"detail": "Not Found"}`) and says nothing about the template. So while execution
  runs this rule beside an inventory without the route (a split upgrade, execution
  first), every dynamic create is nacked at its hold read and redelivered on the NAK
  schedule; at the default `NATS_NAK_BACKOFF_SECONDS` (`1,5,15,60,120`) and five
  deliveries (`NATS_MAX_DELIVER`), the fifth delivery comes about 81 s (1 + 5 + 15 +
  60) after the first, plus the time each delivery takes, and a create whose fifth
  delivery still meets that inventory is dead-lettered (`nats_dlq_exhausted`, failure
  callback) with its row `CREATING` and no recipe step run, and its reservation fails.
  An inventory with the route beside an older execution is not this rule's case: that
  execution makes no hold read.
  The comparison is with the delivery's own first read, not with the row's hypervisor.
  So a create whose template was moved to another hypervisor after its first read and
  before its row insert, the gap no ask can count (the ask counts 0 and the move
  commits; the row is then inserted naming the first hypervisor), keeps that first
  hypervisor: the delivery's hold read sees the move and nacks, and the next delivery
  reads the template on its new hypervisor, keeps the row's (DYN-CREATE-32), and its
  hold read agrees with that read, so every recipe step of the row, its teardown
  included, runs with the template's current driver on the row's original hypervisor.
  The invariant holds (one driver and one hypervisor for the row, and that hypervisor
  cannot be deleted while the row is live), but the admin's accepted move does not
  apply to that request, and the original hypervisor's delete answers INV-HYP-7's 409
  `Cannot delete hypervisor: execution still tracks an instance on it (one being
  created, or one whose teardown has not finished)` until the instance is torn down.
  A row whose template moved before this rule existed goes on the same way. \
  Enforced in: `services/execution/app/services/nats_consumer.py` (`_provision_one_instance`, `_hold_recipe`, `_same_id`); `services/execution/app/services/wiring/upstream.py` (`_fetch_recipe_hold`, `_recipe_hold_or_none`, `RECIPE_HOLD_READ_TIMEOUT_SECONDS`, `UpstreamReader`); `services/inventory/app/services/live_ledger.py` (`hold_recipe`, `RECIPE_HOLD_LOCK_TIMEOUT_MS`, `RECIPE_HOLD_BUSY_DETAIL`); `services/inventory/app/routers/templates.py` (`get_template_recipe_hold_internal`) \
  Pinned by: `services/execution/tests/test_nats_consumer_dynamic.py` (`test_the_hold_read_follows_the_row_commit_and_precedes_every_recipe_step`, `test_a_redelivery_on_an_existing_row_makes_the_hold_read_on_the_rows_hypervisor`, `test_a_template_changed_before_the_hold_read_naks_before_any_recipe_step`, `test_the_redelivery_after_a_change_runs_every_step_with_one_driver_and_hypervisor`, `test_a_template_or_hypervisor_deleted_before_the_hold_read_stops_the_create`, `test_a_hold_read_that_fails_naks_before_any_recipe_step`, `test_a_hold_read_404_naks_with_nothing_run_then_the_next_delivery_creates`, `test_the_hold_routes_own_gone_answer_retires_the_row_and_dead_letters`); `services/execution/tests/test_dynamic_instance_live_rows.py` (`test_the_hold_read_returns_a_200_body_holding_the_four_fields`, `test_the_hold_routes_own_template_gone_answer_is_none`, `test_a_404_is_transient_whatever_its_body`, `test_every_other_status_of_the_hold_read_is_transient`, `test_a_malformed_hold_body_is_transient`); `services/inventory/tests/test_live_ledger_rows.py` (`test_the_hold_read_answers_the_recipe_and_whether_the_hypervisor_exists`, `test_the_hold_read_of_a_gone_template_says_so_in_a_200`, `test_a_hold_read_past_its_lock_wait_is_503`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it`, `test_an_open_hold_read_makes_the_write_wait_then_count_the_row`, `test_a_hold_read_past_its_lock_wait_raises_the_lock_timeout`); `tests/unit/test_recipe_hold_timeouts.py` (`test_the_hold_routes_worst_case_is_below_the_clients_timeout`, `test_the_clients_timeout_is_below_its_read_deadline`); `tests/integration/test_dynamic_resources.py` (`test_a_live_row_with_no_device_holds_its_templates_recipe`)
- **DYN-HOLD-4.** When the hold read finds the template or the row's hypervisor gone,
  the row is retired to `DESTROYED` by a compare-and-swap that matches only a
  `CREATING` row with no `instance_ref` and no `device_id` (`retire_unstarted`), and
  `dynamic_instance_recipe_gone_before_create` is logged with the request, template,
  and hypervisor ids and whether it retired the row. No recipe step can have run for
  such a row: the delete's ask did not count it, so it was committed after the ask,
  and every delivery of it that ran a step passed a hold read after that commit, which
  either came before the delete's lock (and the ask would have counted the row) or
  waited for the delete (and found it gone). A row that holds a ref or a device, from a
  delivery before this rule, is left as it was. A redelivery then finds the row
  `DESTROYED` and is refused (DYN-CREATE-6). \
  Enforced in: `services/execution/app/services/dynamic_instance_service.py` (`retire_unstarted`); `services/execution/app/services/nats_consumer.py` (`_hold_recipe`) \
  Pinned by: `services/execution/tests/test_dynamic_instance_live_rows.py` (`test_retire_unstarted_retires_only_a_creating_row_with_no_ref_and_no_device`, `test_retire_unstarted_of_an_unknown_request_writes_nothing`); `services/execution/tests/test_dynamic_instance_live_rows_live_pg.py` (`test_retire_unstarted_retires_only_an_unstarted_creating_row`); `services/execution/tests/test_nats_consumer_dynamic.py` (`test_a_template_or_hypervisor_deleted_before_the_hold_read_stops_the_create`, `test_a_retired_row_refuses_the_redelivery_with_no_recipe_call`, `test_the_hold_routes_own_gone_answer_retires_the_row_and_dead_letters`)

**Out of scope.** Inventory's refusal texts and the order of its own counts
(`inventory.md`, INV-TPL-33, INV-TPL-19, INV-HYP-7); a driver package's file replaced
in place, and a template's sections changed while a row is live, neither of which this
holds (section 13, Limits by decision).

## 9. Errors

None of its own over HTTP. The internal device routes' errors are in `inventory.md`
(section 9), and how execution treats each answer is DYN-CREATE-22, DYN-CREATE-23, and
DYN-DEVICE-9. The booking errors for dynamic requests (an unknown or non-dynamic
template, inventory unreachable, more than 50 requests) are in `reservations.md`,
section 9.

Event outcomes. Execution answers no caller for an event; the outcome is the
acknowledgement and the log action.

| Outcome | Log action | When | Rule |
|---|---|---|---|
| acked, nothing run | `nats_event_unverified` | `provision_requested` for a reservation not `PENDING_PROVISION` | DYN-CREATE-1 |
| dead-lettered on first delivery, failure callback | `nats_dlq_permanent` | template, hypervisor, or secret missing; recipe package fails the load's checks (archive, `driver.py` parse, `Driver` class, required methods); inventory refused the device; create succeeded without a ref; create returned a `field_data` that cannot be sent (`dynamic_instance_create_field_data_refused` first) | DYN-CREATE-8, DYN-CREATE-9, DYN-CREATE-12, DYN-CREATE-19, DYN-CREATE-22, DYN-CREATE-23, DYN-CREATE-31, DYN-DLQ-1 |
| nacked with delay | `nats_message_nak` | 5xx or transport error, a 401 or 403 to the hypervisor or secret read, any other non-404 answer to the template read, or a 200 to one of the three whose body cannot be used; package download failure; failed login or create, including a recipe whose top-level code raises (the load parses `driver.py` and never runs it, so the first sandboxed `login` fails); reservations unreachable | DYN-CREATE-2, DYN-CREATE-10, DYN-CREATE-13, DYN-CREATE-16, DYN-CREATE-18 |
| nacked with delay, nothing run | `dynamic_instance_template_changed_before_create`, then `nats_message_nak` | the hold read found the template's driver or hypervisor changed since the delivery read it | DYN-HOLD-3 |
| nacked with delay, nothing run, row left as it is | `nats_message_nak` | the hold read failed: any answer but the hold route's 200, a 404 included (an inventory without the route, during a split upgrade), or a 200 without its four fields; at the fifth delivery, dead-lettered as below | DYN-HOLD-3 |
| dead-lettered on first delivery, row retired | `dynamic_instance_recipe_gone_before_create`, then `nats_dlq_permanent` | the hold route's 200 said the template (`template_found` false) or the row's hypervisor (`hypervisor_found` false) is gone | DYN-HOLD-3, DYN-HOLD-4 |
| dead-lettered at the fifth delivery, failure callback | `nats_dlq_exhausted` | any nacked failure that persists | DYN-CREATE-2, DYN-CREATE-18, DYN-DLQ-1 |
| acked, event abandoned, no callback | `dynamic_provision_abandoned` | a request refused or undone | DYN-CREATE-6, DYN-CREATE-26 |
| acked, ledger row left live | `dynamic_instance_keyed_destroy_failed`, `dynamic_instance_teardown_contended`, or a plain error | teardown could not prove the instance gone | DYN-DESTROY-7, DYN-DESTROY-9, DYN-DESTROY-10, DYN-DESTROY-14 |
| nacked with delay | `nats_message_nak` | teardown hit a 5xx or transport error, a 401 or 403 to a recipe config read, any other non-404 answer to the template read, or a 200 to a recipe config read whose body cannot be used | DYN-DESTROY-12, DYN-DESTROY-17 |

Browser refusals (toasts and inline alerts, no request sent):

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| client | `A reservation can include at most 50 dynamic instances` | rows total more than 50 | DYN-UI-3 |
| client | `Dynamic placeholders have no ports, so no line can be drawn to one` | a connection to a placeholder | DYN-UI-12 |
| client | `Dynamic instances are set when the reservation is created` | a drop on a live reservation's canvas | DYN-UI-10 |
| client | `Dynamic templates must have a recipe driver`, `Dynamic templates must have a hypervisor` | template save without either | DYN-UI-17 |

## 10. Interactions with other services

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| In (from reservations, at booking) | inventory | `GET /templates/{id}` (caller's JWT) | template check (RES-DYN-1) | Fail closed: 503 to the user (`reservations.md`) |
| Out | reservations | `GET /internal/{id}` (internal token, 10 s) | corroborate `provision_requested` | Fail closed: nack, then dead-letter at the fifth delivery with no create (DYN-CREATE-2) |
| In (from inventory) | inventory | `GET /internal/dynamic-instances/live-count` (internal token; inventory's whole-request timeout 3 s) | the live rows naming a template or a hypervisor, before four admin writes | Inventory fails closed: 503, nothing changed (DYN-HOLD-2) |
| Out | inventory | `GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal` (internal token, 18 s) | the create's hold read | A 200 with `template_found` or `hypervisor_found` false retires an unstarted row and dead-letters; every other answer, a 404 included, and transport nack (DYN-HOLD-3, DYN-HOLD-4) |
| Out | inventory | `GET /templates/{id}/internal` (internal token, 10 s) | template, recipe driver and checksum, hypervisor id, fields | Create: 404 dead-letters; any other non-200 (401, 403, 409, 422, 5xx) and transport nack. Teardown: 404 leaves the row live; any other non-200 and transport nack (DYN-CREATE-10, DYN-DESTROY-17) |
| Out | inventory | `GET /hypervisors/{id}/internal` (internal token, 10 s) | endpoint, type, `secret_id` | Create: 401 or 403 nacks (#1216), any other non-200 below 500 dead-letters, 5xx, transport, and a 200 whose body is not an object nack (#2032). Teardown: 401 or 403 nacks, any other non-200 below 500 leaves the row live, 5xx, transport, and a 200 whose body is not an object nack (#2032) |
| Out | secrets | `GET /internal/secrets/{id}/value` (internal token, 10 s) | the credential for the recipe | As the hypervisor read, on create and on teardown; a 200 whose body is not an object holding an object `data` of strings nacks, and an empty `data` is the only "no keys" (DYN-CREATE-10) |
| Out | inventory | recipe package download (`load_driver`) | the recipe | Create: a broken package dead-letters, a download failure nacks. Teardown: any failure leaves the row live and acks (DYN-DESTROY-8) |
| Out | recipe driver | `login`, `create_instance`, `destroy_instance`, `logout` in the sandbox (`RECIPE_TIMEOUT_SECONDS`) | create and destroy the instance | Create: a failure nacks. Teardown: a failure leaves the row live and acks. Compensation: logged |
| Out | inventory | `POST /devices/internal` (internal token, 30 s) | materialize the instance | 5xx and transport nack; a 410 undoes the create (DYN-COMP-8); any other refusal dead-letters, and so does a `field_data` or body that cannot be sent, before any request (DYN-CREATE-22, DYN-CREATE-23, DYN-CREATE-31) |
| Out | inventory | `POST /devices/internal/requests/{request_id}/close` (internal token, 10 s) | the teardown of a row that names no device, or whose device is gone: which device the request has | A 200 about the request is the answer; every other answer, a 404 included, and transport nack (DYN-DESTROY-18) |
| Out | inventory | `DELETE /devices/{id}/internal` (internal token, 10 s) | delete the instance device | 204 done; 404 done once the close says there is no other (DYN-DESTROY-19); 5xx and transport nack; any other answer leaves the row live in teardown and is ignored in compensation (DYN-COMP-3) |
| Out | reservations | `POST /internal/{id}/provision-result` (internal token, 10 s) | report success or failure | Success: three attempts, then logged. Failure: one attempt, then logged. A lost callback is covered by the timeout backstop (RES-SWEEP-6) |

## 11. Configuration

[ENV_VARS.md](../ENV_VARS.md) has the full list.

| Setting | Default | Effect |
|---|---|---|
| `RECIPE_TIMEOUT_SECONDS` (execution) | `300` | Wall-clock limit for each recipe call |
| `DRIVER_RLIMIT_CPU_SECONDS` (execution) | `60` | CPU limit for the recipe process; waiting on the hypervisor does not count |
| `PROVISION_TIMEOUT_SECONDS` (reservations) | `900` | Deadline after which a dynamic reservation stuck in `PENDING_PROVISION` fails (RES-SWEEP-6) |
| `NATS_NAK_BACKOFF_SECONDS` (execution) | `1,5,15,60,120` | Delay before each redelivery of a nacked event; the dev and test override pins `0,1,1,1,1` |
| `NATS_ACK_WAIT_SECONDS` (execution) | `30` | In-flight window; the heartbeat keeps a long recipe call from being redelivered (WIRE-CONSUME-6) |
| `SECRETS_SERVICE_URL` (execution) | `http://secrets:8000` | Where the hypervisor credential is read |
| `INTERNAL_API_TOKEN` | empty | Service-to-service token for every internal call above |

Fixed in code, not configurable: five deliveries before a dead letter; three teardown
passes per row (`DYNAMIC_TEARDOWN_MAX_ATTEMPTS`); three success-callback attempts with a
0.5 s first delay doubling to a 10 s cap, and one failure-callback attempt; 10 s
timeouts for reads, deletes, and callbacks, 18 s for the hold read (DYN-HOLD-3), and
30 s for the device create; at most 50 requests per booking (RES-DYN-2) and per browser
row.

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/execution/tests/test_nats_consumer_dynamic.py` (in-memory SQLite, sandbox stubbed, plus a stateful recipe double run through the real sandbox); `services/execution/tests/test_recipe_run_output.py` (the rule of a run's output, DYN-CTX-6) and `services/execution/tests/test_recipe_runs_follow_the_field_types.py` (migration 0037); `services/execution/tests/test_nats_consumer.py`; `services/execution/tests/test_nats_consumer_event_verification.py`; `tests/unit/test_mock_hypervisor_driver.py`; the frontend tests named in section 8.10; `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py` (each step a create can stop at, against each time its reservation can end, through the real message handler with an inventory and a hypervisor that remember what exists) | Compare-and-swap races are driven by interleaving inside one process, not by concurrent replicas |
| Functional (through the service API) | `services/reservations/tests/test_dynamic_requests.py`, `services/inventory/tests/test_devices_internal.py`, and `services/inventory/tests/test_live_ledger_rows.py` (httpx against the app, execution's count stubbed at the HTTP layer); `services/execution/tests/test_dynamic_instance_live_rows.py` (the live-count route through the app); `services/execution/tests/test_recipe_run_output.py` (recipe runs of a real driver child read through `GET /runs`, `GET /runs/{id}`, and `POST /execute`); live Postgres: `services/execution/tests/test_recipe_runs_follow_the_field_types_live_pg.py` (migration 0037 on every shape of run), `services/execution/tests/test_dynamic_instance_hypervisor_live_pg.py` (the consumer's create and teardown handlers called directly, against the real `execution.dynamic_instances` table), `services/execution/tests/test_dynamic_instance_live_rows_live_pg.py` (the count, its partial indexes and plan, the retire), `services/execution/tests/test_an_instances_device_goes_with_its_teardown_live_pg.py` (a create and a teardown that meet on the real ledger), and `services/inventory/tests/test_live_ledger_hold_live_pg.py` (each admin write and the hold read in both orders on one cluster) | The live suites run in the `make master` and `make everything` gates (`_gate-pg-live-tests`); `services/inventory/tests/test_instance_requests_live_pg.py` runs inventory's half of the last one |
| Integration (running stack) | `tests/integration/test_dynamic_resources.py` | Uses `drivers/mock_hypervisor/`; three tests upload a recipe of their own (a broken one, and two that change what the mock's create returns). `test_provision_requested_redelivery_is_idempotent` replays the event while the reservation is `ACTIVE`, so the corroboration gate refuses it before the ledger is consulted; its docstring says so and points at the unit pin for the ledger guard (issue #1032) |
| Stress and load | None | `tests/load/locustfile.py` books no dynamic request; ADR 0004 skipped load testing because creation is bound by the hypervisor. The live-count query is checked instead to plan on a partial live-row index (`test_the_count_statement_is_planned_on_the_partial_index`); the four admin writes that ask it are driven by no load profile |
| Browser end-to-end | `tests/e2e/test_flows_effects_playwright.py` (`test_reservation_create_dynamic_via_modal`), `tests/e2e/test_dynamic_template_authoring_playwright.py` | The placeholder flow on the canvas has no browser test; nothing checks in a browser that the instance device is deleted after cancel |

Not run for this document: nothing here was checked against a running stack. The unit
and functional suites, the integration suite, and the browser suite were read, not run;
only `tests/unit/` was run.

## 13. Known limits and gaps

Three documents disagree with the code this specification describes, tracked as
documentation in #1031: `docs/ARCHITECTURE.md` (Topology separation) says physical and
cloud devices are never mixed in one reservation (DYN-REQ-6); ADR 0004 describes port
sub-templates, request parameters in `field_data`, and a redelivery guard keyed on
execution runs, none of which exists (its redaction test now exists,
DYN-CTX-4); and the replay remedy in
[TROUBLESHOOTING.md](../TROUBLESHOOTING.md) has no caveat that the instance device is
`AVAILABLE` after release (DYN-DEVICE-11) and may have been booked again, while the
internal delete checks no reservation by decision (`inventory.md`, INV-DEL-9).

### Open defects

None at present. (#2004 and #2005 are resolved by DYN-HOLD-1 to DYN-HOLD-4.)

### Limits by decision

- A dynamic template's driver or hypervisor change, a dynamic template delete, and a
  hypervisor delete answer 503 while execution cannot count its live ledger rows
  (DYN-HOLD-2). Recorded in issues #2004 and #2005 (option 1, the owner's decision of
  2026-12-11) and `docs/TROUBLESHOOTING.md`.
- A create whose template is moved to another hypervisor between its first read and its
  row insert keeps the hypervisor of its first read: the move is accepted, and every
  recipe step of that row runs with the template's current driver on the row's
  original hypervisor, which stays undeletable until the instance is torn down
  (DYN-HOLD-3, DYN-LEDGER-9). Whether such a row, with no recipe step run yet, should
  instead take the template's new hypervisor is open for the owner; nothing does so
  today.
- A run's output holds the field types its template had when the step's flow read it: a
  later change of the template rewrites no run (DYN-CTX-6).
- A template's sections, and a driver package's file replaced in place, are not held
  while a live row needs them: teardown builds its context from the template's sections
  as they are then (DYN-CTX-5), and loads the package the template's driver holds then.
  Recorded in issues #2004 (out of scope) and #1988.

- A hypervisor names at most one device group (DYN-REQ-9); several audiences share one
  device group by granting several user groups on it. Recorded in issue #1053 and
  migration `0022_hypervisor_device_group.py`.
- A create refused for a disabled hypervisor reports no failure: the reservation waits
  in `PENDING_PROVISION` until the provision timeout fails it (DYN-CREATE-29). Recorded
  in issue #1033 and the comment above the refusal in `_provision_one_instance`.
- The instance-device grant fails to plain group visibility when reservations cannot
  answer, so during such an outage a non-admin owner cannot open or keep their instance
  device (DYN-DEVICE-10). Recorded in the docstring of `_fetch_held_device_ids`.

- A row teardown left live is retried only by a redelivered or re-published terminal
  event; there is no sweep (DYN-DESTROY-15). Recorded in `docs/TROUBLESHOOTING.md`
  (`dynamic_instance_keyed_destroy_failed`) and issue #937 (option B, a sweep, not
  taken).
- A keyed destroy can come before the machine it is to destroy. With more than one
  execution replica, a teardown can run whole on one while `create_instance` is under way on
  another: it finds no machine and retires the row. The create then undoes its machine
  (DYN-COMP-1, DYN-COMP-4). When that replica stops before it does, the machine stays on the
  hypervisor and no live row names it. One replica handles one event at a time and cannot
  get there. Nothing holds the two apart (`_MACHINE_OVERTAKEN` in
  `services/execution/tests/test_an_instances_device_goes_with_its_teardown.py`).
- The keyed destroy is required of every recipe; there is no capability flag, so a
  recipe written before it leaves rows without a ref live on every teardown
  (DYN-DESTROY-5). Recorded in [DRIVERS.md](../DRIVERS.md) (Determinism contract) and
  the CHANGELOG entry for issue #937.
- `destroy_instance` must be idempotent, and the compensating destroy relies on it
  (DYN-COMP-6). Recorded in [DRIVERS.md](../DRIVERS.md) (Determinism contract).
- A create that succeeds without a ref dead-letters on its first delivery
  (DYN-CREATE-19). Recorded in the CHANGELOG entry for issue #937 and the docstring of
  `test_create_success_without_instance_ref_dead_letters_on_first_delivery`.
- Provisioning needs reservations to answer the corroboration check; an outage that
  outlasts the NAK schedule fails the reservation by timeout with no create attempted
  (DYN-CREATE-2). Recorded in the CHANGELOG entry for issue #937 and
  `docs/TROUBLESHOOTING.md`.
- A dead-lettered `provision_requested` destroys nothing itself (DYN-DLQ-4). Recorded in
  the docstring of `_maybe_post_provision_failure`.
- Placeholders are never saved with a topology (DYN-UI-13). Recorded in issue #472 and
  the comment in `handleSave` of `frontend/src/pages/TopologyEditorPage.tsx`.
- A teardown failure on a row with a ref has no fixed log action (DYN-DESTROY-10).
  Recorded in the docstring of
  `test_by_ref_destroy_failure_does_not_emit_the_keyed_action`.
- A `provision_requested` event for a reservation that is `PENDING_PROVISION` passes
  the corroboration check on its status alone, and the `dynamic_requests` it carries
  are not compared with reservations' rows (DYN-CREATE-1). Recorded in
  `provisioning-and-wiring.md` (WIRE-GATE-5), the comment above
  `_EVENT_CORROBORATION_RULES`, and [SECURITY.md](../../SECURITY.md).
- Hypervisor capacity, quotas, and scheduling across hypervisors are not handled.
  Recorded in ADR 0004 (Out of scope).

### Rules with no test

- DYN-REQ-3: dynamic requests cannot change after booking.
- DYN-CREATE-4: a `provision_requested` without `reservation_id`.
- DYN-CREATE-27: earlier instances of an event kept when a later one fails.
- DYN-CREATE-28: an abandoned event skips its remaining requests.
- DYN-DEVICE-11: the instance device `AVAILABLE` between release and delete.
- DYN-DESTROY-16: teardown's run user and run device id.
- DYN-CONTRACT-2: `status` never called, `create_instance` called without arguments.
- DYN-UI-10: a drop on a live reservation's canvas.
- DYN-UI-14: placeholders left out of the fork save and autosave.
