# Inventory specification

| | |
|---|---|
| Area prefix | `INV` (used in rule identifiers, for example `INV-DEV-1`) |
| Last full review | 2026-10-06 |
| Owning services | inventory (`services/inventory/`) |
| Other services involved | auth (user group membership and names), reservations (device delete guard, device holds), cabling (device delete guard, device-group boundary and visibility lookups), secrets (hypervisor secret reference), execution (reads devices, templates, drivers, and hypervisors; creates and deletes dynamic-instance devices; health polling) |
| Design records | [ADR 0002](../design/0002-driver-published-config-schemas.md), [ADR 0004](../design/0004-dynamic-resources.md), [ADR 0014](../design/0014-first-class-layer-3-routing.md), [ADR 0021](../design/0021-dynamic-instances-in-the-wiring.md) |
| Related guides | [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md), [USER_GUIDE.md](../USER_GUIDE.md), [ROLES.md](../ROLES.md), [BULK_IMPORT_EXPORT.md](../BULK_IMPORT_EXPORT.md), [DRIVERS.md](../DRIVERS.md), [ENV_VARS.md](../ENV_VARS.md) |

All API paths below are the inventory service's own paths. Through the gateway they are
prefixed with `/api/inventory` (for example `GET /api/inventory/devices`).

## 1. Purpose

Inventory is the lab's catalogue: every device, its ports, the templates that define
what a device of a given kind records, the driver packages that know how to talk to it,
the hypervisors that can host virtual instances, and the device groups that decide which
users can see which devices. Admins maintain it; every signed-in user browses the part
of it their groups grant. Inventory stores device status, but it does not decide when a
device is held: reservations writes that (`reservations.md`). It does not load or run
drivers, poll health, or store cabling.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). How a token is verified and how the
role claim is read belongs to `identity-and-access.md`; every inventory route reads the
role from the JWT claim alone. Rules beyond role (device-group visibility, password
redaction) are numbered rules in section 8.

| Actor | May | May not |
|---|---|---|
| Unauthenticated caller | Nothing (every user-facing route answers 401) | Anything |
| User | List and read devices and ports visible through their device groups (password values masked); fetch visible devices in a batch; list and read templates (a dynamic template only when visible to them, INV-TPL-25); see an instance device their own live reservation holds (INV-VIS-9); list, read, and download driver packages; read a driver's config schema; look up their own visible device ids; read the device groups of a visible device | Create, edit, or delete anything; see devices outside their groups; list device groups; export or import; see hypervisors |
| Admin | Everything a user may, on every device, with password values in clear; create, edit, and delete devices, ports, templates, driver packages, hypervisors, and device groups; manage group membership and grants; export and import devices and templates; look up any user's visible devices | Delete a device a live reservation depends on or a cable names (INV-DEL-1 to INV-DEL-6); delete a template, driver, or hypervisor something still references |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Set a device's status; read a device, template, or hypervisor in full; batch-read device identity and type; resolve device names; list resolved poll intervals; download a driver package; create and delete dynamic-instance devices; list the hypervisors that reference a secret (section 7) | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Device template | A kind of device or port: typed custom field definitions grouped in sections, an optional driver, hardware identity (vendor, model, part number), an icon, the exclusive flag, and an optional poll interval. `template_type` is `device`, `port`, or `dynamic`; a dynamic one may name the port template of its instances' ports, `port_template_id` | inventory | `device_templates` (`DeviceTemplate` in `services/inventory/app/models/template.py`) |
| Field definition | One custom field: `key`, `label`, `type` (`string`, `number`, `boolean`, `dropdown`, `password`), `required`, optional `default`, and `options` for a dropdown | inventory | inside `device_templates.sections` (JSON) |
| Device | One piece of lab equipment (or one materialized virtual instance): name, template, topology type, status, `field_data` values, optional poll interval, audit names | inventory | `devices` (`Device` in `services/inventory/app/models/device.py`) |
| Topology type | `PHYSICAL` or `CLOUD`; reservations and cabling refuse to mix them | inventory (set per device) | `devices.topology_type` |
| Device status | `AVAILABLE`, `RESERVED`, `OFFLINE`, or `MAINTENANCE` (section 4) | inventory (written by admins and reservations) | `devices.status` |
| Exclusive flag | Whether one reservation at a time may hold a device of this template; read by reservations on every booking | inventory | `device_templates.exclusive`, echoed on every device read |
| Port | A named port on a device, created from a port template, with its own `field_data` | inventory | `ports` (`Port`) |
| Driver package | An admin-uploaded `.zip` or `.tar.gz` archive with a connection type, SHA256, and two capability flags read from `driver_metadata.json` | inventory | `driver_packages` (`DriverPackage`) plus the archive in local storage or MinIO |
| Connection type | `Management`, `Layer 1 Switch`, `Layer 2 Switch`, `Layer 3 Switch`, or `Hypervisor`. A device's connection type is its template's driver's; a device is a DUT when that is `Management` | inventory | `driver_packages.connection_type` |
| Hypervisor | A registered virtualization host: endpoint, type, enabled flag, a reference to a credential, and the device group whose users may book its dynamic templates. `secret_id` is a bare secrets-service id, no foreign key; `device_group_id` is a foreign key to `device_groups`, and `switch_device_id`, the device that stands for the hypervisor in the wiring, one to `devices` | inventory | `hypervisors` (`Hypervisor`) |
| Device group | A named set of devices, granted to user groups. `user_group_id` is a bare auth-service id, no foreign key | inventory | `device_groups`, `device_group_devices`, `device_group_permissions` |
| No Pool | The default device group every new device joins | inventory | a `device_groups` row named `No Pool` |
| Dynamic-instance device | A device materialized from a `dynamic` template by execution; `request_id` is the booking's dynamic-request id, a bare reservations id. `ports_reported` says that it was stored with the ports its recipe reported | inventory (created on execution's request) | `devices.request_id`, `devices.ports_reported` |
| Network card | The port template an instance's ports are made from when its template names no other | inventory | a `device_templates` row with a fixed id, named `Network card` unless an admin renamed it |
| Config versions and apply jobs | Device configuration history and scheduled applies | inventory | `device_config_versions`, `device_config_apply_jobs`; specified in `device-configuration.md` |

## 4. State model

The device status is the only lifecycle inventory stores. A device's status records
who holds it; the rule for when a device is held is the reservations area's (its rules
RES-HOLD-1 to RES-HOLD-13 in `reservations.md`). Inventory itself enforces no transition
order: every writer below may set any of the four statuses.

**Statuses.**

- `AVAILABLE`: free to book now. The default for a new device.
- `RESERVED`: held by a live reservation (written by reservations), or a dynamic-instance
  device (written at creation).
- `OFFLINE`: set by an admin; no service sets it automatically.
- `MAINTENANCE`: set by an admin; no service sets it automatically.

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | any status (default `AVAILABLE`) | `POST /devices` | admin; device template | nothing | INV-STATUS-1, INV-STATUS-8, INV-STATUS-9 |
| (none) | any status (default `AVAILABLE`) | `POST /devices/import` (create row) | admin | nothing | INV-STATUS-8, INV-STATUS-9 |
| (none) | `RESERVED` | `POST /devices/internal` | internal token; dynamic template | nothing | INV-STATUS-3 |
| any | any | `PUT /devices/{id}` with `status` | admin | nothing | INV-STATUS-4, INV-STATUS-7, INV-STATUS-9 |
| any | any | `POST /devices/import` (update row) | admin | nothing | INV-STATUS-2, INV-STATUS-9 |
| any | any | `POST /devices/{id}/status` | internal token | nothing | INV-STATUS-5, INV-STATUS-6 |
| any | any, for every listed device or none | `POST /devices/status/batch` | internal token | nothing | INV-STATUS-6, INV-STATUS-10 to INV-STATUS-15 |

**Concurrency.** A status write overwrites the column, so the last writer wins
(INV-STATUS-7), but for a status batch that names the status it changes (`only_from`,
INV-STATUS-14) or carries a number (`write_number`, INV-STATUS-15). The status batch alone
takes row locks: it reads its rows `FOR UPDATE` in id order before it writes, so a concurrent write
or delete of one of them waits for it, and two overlapping batches lock their common rows
in the same order (INV-STATUS-11).

**Rules.**

- **INV-STATUS-1.** A device created without a status starts `AVAILABLE`. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceCreate`); `services/inventory/app/models/device.py` (`DeviceStatus`, `Device`) \
  Pinned by: `services/inventory/tests/test_storage_constraints.py` (`test_device_defaults_to_available_status`)
- **INV-STATUS-2.** A device import update row writes the status its row carries. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_import_existing_device_is_update`)
- **INV-STATUS-3.** A dynamic-instance device is created `RESERVED` with topology type
  `CLOUD`, whatever the request carries. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`_insert_dynamic_device`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_generates_name`)
- **INV-STATUS-4.** An admin `PUT /devices/{id}` that names a status writes it as
  given. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`update_device`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_update_device`)
- **INV-STATUS-5.** `POST /devices/{id}/status` (internal token) sets one device's status
  as given and answers the full device; an unknown id answers 404. No HERD service of
  this release calls it: reservations writes every hold through the status batch
  (INV-STATUS-10, issue #1351). It is kept for one release, by decision, for upgrades
  from the previous release: an upgrade recreates inventory before reservations, and a
  reservations of the previous release still sends this route, reading any 404 on an
  `AVAILABLE` write as a device already gone. It is to be removed in the release after
  this one. A device another request deleted after the write read it answers the same
  404: the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back
  after the commit (`db_refusal.read_committed`) finds none (issue #1829). \
  Enforced in: `services/inventory/app/routers/devices.py` (`update_device_status_internal`); `services/inventory/app/services/inventory_service.py` (`set_device_status`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_internal_status_update`, `test_internal_status_update_to_available`, `test_internal_status_update_to_maintenance`, `test_internal_status_update_nonexistent_device`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_around_its_internal_status_write_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_around_its_internal_status_write_answers_404`)
- **INV-STATUS-6.** When `HERD_FAULT_INJECTION` is on (`1`, `true`, `yes`, or `on`) and
  the device's name contains `__herd_fault_status__`, `POST /devices/{id}/status`
  answers 503 and writes nothing, and so does a `POST /devices/status/batch` that lists
  such a device, for every device in it, whatever the status. With the variable unset, or
  for any other device, the routes behave normally. Only `docker-compose.override.yml`
  sets the variable. \
  Enforced in: `services/inventory/app/routers/devices.py` (`_fault_injection_enabled`, `_FAULT_STATUS_SENTINEL`, `update_device_status_internal`, `update_device_statuses_batch_internal`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_fault_injection_fails_sentinel_device`, `test_fault_injection_skips_normal_device`, `test_fault_injection_inert_when_env_unset`); `services/inventory/tests/test_device_status_batch.py` (`test_the_fault_seam_refuses_a_batch_holding_a_sentinel_device_whole`, `test_the_fault_seam_needs_both_the_variable_and_the_name`); `tests/integration/test_provisioning_failed.py` (`test_provisioning_failure_lands_failed_and_leaves_no_device_reserved`)
- **INV-STATUS-7.** Status writes are plain overwrites with no compare-and-swap, so an
  admin write and a reservations hold write racing for one device leave whichever
  committed last. The exceptions are a status batch with `only_from` (INV-STATUS-14) and one
  with `write_number` (INV-STATUS-15); reservations' writes have both. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`set_device_status`, `set_device_statuses`, `update_device`) \
  Pinned by: none
- **INV-STATUS-8.** `POST /devices` and an import create row accept any of the four
  statuses, `RESERVED` included; the import uses `AVAILABLE` for an empty cell. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceCreate`); `services/inventory/app/services/bulk_service.py` (`import_devices`) \
  Pinned by: none
- **INV-STATUS-9.** No admin status write (create, update, or import) checks whether a
  reservation holds the device, so an admin can set a held device `AVAILABLE` or a free
  one `RESERVED`. Reservations sets the first `RESERVED` again within a tick of its sweep
  (`reservations.md`, RES-HOLD-15), and leaves the second. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_device`, `update_device`) \
  Pinned by: none
- **INV-STATUS-10.** `POST /devices/status/batch` (internal token) sets every listed
  device (with `only_from`, every one at that status, INV-STATUS-14) to the given status
  in one transaction, or none of them: a list naming an id no
  device has writes nothing and answers 404 with
  `{"error": "devices_not_found", "device_ids": [...]}`, every such id once, sorted; a
  database refusal of any row, or of the commit, leaves every row as it was. Repeated ids
  count once; the answer is `{status, device_ids, write_number, newer_number}` with the
  distinct ids now at the status, sorted: every listed one without `only_from` and
  `write_number`. The last two are INV-STATUS-15's. Sending
  the same batch again changes nothing, so a caller may retry after an unknown outcome.
  The transition order is not checked, as for every status writer (section 4). Its one
  caller is reservations (`reservations.md`, RES-HOLD-10). \
  Enforced in: `services/inventory/app/routers/devices.py` (`update_device_statuses_batch_internal`, `DeviceStatusBatchResponse`); `services/inventory/app/services/inventory_service.py` (`set_device_statuses`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_every_listed_device_takes_the_status_and_no_other_device_moves`, `test_a_device_listed_twice_is_written_once_and_answered_once`, `test_the_same_batch_sent_again_answers_the_same_and_changes_nothing`, `test_an_unknown_id_anywhere_writes_nothing_and_is_named`, `test_every_unknown_id_is_named_sorted_once`); `services/inventory/tests/test_device_status_batch_live_pg.py` (`test_an_unknown_id_writes_nothing_on_a_used_table`, `test_a_refusal_on_the_last_row_leaves_every_row_as_it_was`); `tests/integration/test_device_status_batch.py` (`test_the_internal_token_sets_the_whole_batch_or_nothing`)
- **INV-STATUS-11.** The batch runs at most three statements whatever its size: one SELECT of
  the listed rows `FOR UPDATE` in id order, then one UPDATE of the rows whose status
  differs, and, with `write_number`, one of the rows that take the number alone
  (INV-STATUS-15); a row whose status does not change keeps its `updated_at`. So two
  overlapping batches lock their common rows in the same order and both commit, and a
  device delete that commits while a batch waits for its row is seen by the batch, which
  then writes nothing and answers 404 naming it (INV-STATUS-10). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`set_device_statuses`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_one_select_and_one_update_for_each_kind_of_row_whatever_the_batch_size`, `test_rows_already_at_the_status_are_not_written`); `services/inventory/tests/test_device_status_batch_live_pg.py` (`test_every_listed_row_takes_the_status_and_only_changed_rows_are_written`, `test_overlapping_batches_lock_in_id_order_and_both_commit`, `test_a_delete_committed_while_the_batch_waits_writes_nothing_and_is_named`)
- **INV-STATUS-12.** The batch takes the internal token exactly as the per-device route
  does (INV-INT-1): a wrong or empty token, or none configured, answers 403
  `Invalid internal token`, a missing header 422, and either writes nothing. The gateway
  routes it to any caller, as it does every path under `/api/inventory`; the
  internal-token check is what refuses a caller who holds only a user's bearer token. \
  Enforced in: `services/inventory/app/routers/devices.py` (`update_device_statuses_batch_internal`); `services/common/herd_common/internal_auth.py` (`internal_token_matches`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_without_the_internal_token_nothing_is_written`, `test_an_unconfigured_token_refuses_every_caller`); `services/inventory/tests/test_refusal_wording.py` (`test_a_wrong_internal_token_answers_403_invalid_internal_token`); `tests/integration/test_device_status_batch.py` (`test_an_admin_without_the_internal_token_writes_nothing`)
- **INV-STATUS-13.** A batch lists between 1 and 500 ids (the read batches' cap, counted
  before repeats collapse), one of the four statuses, at most one as `only_from`, and at most one `write_number` from 1 to 2^63 - 1; any other body answers 422 and
  writes nothing. The largest set its caller sends is one reservation's devices, at most
  250 (200 booked plus one instance device for each of at most 50 dynamic requests). \
  Enforced in: `services/inventory/app/routers/devices.py` (`DeviceStatusBatchRequest`, `DEVICE_BATCH_MAX_IDS`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_the_cap_is_the_read_batch_cap_counted_before_deduplication`, `test_a_body_the_schema_refuses_answers_422_and_writes_nothing`)
- **INV-STATUS-14.** A status batch may name one of the four statuses as `only_from`: it then
  changes only the listed devices at that status, and leaves each other one as it is, which
  refuses nothing (issue #2531). The status is judged under the row lock of the batch's
  SELECT (INV-STATUS-11), so an admin's write that commits first stands, whenever the caller
  read the device, and one that commits after comes last. The answer's `device_ids` leaves
  out each listed device that was at neither status. Without `only_from`, or with null, the
  batch changes every listed device. An unknown id refuses the batch either way
  (INV-STATUS-10). \
  Enforced in: `services/inventory/app/routers/devices.py` (`DeviceStatusBatchRequest`, `update_device_statuses_batch_internal`); `services/inventory/app/services/inventory_service.py` (`set_device_statuses`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_only_from_changes_the_devices_at_that_status_and_no_other`, `test_only_from_still_writes_nothing_when_an_id_is_unknown`, `test_an_only_from_of_null_is_the_plain_write`); `services/inventory/tests/test_device_status_batch_live_pg.py` (`test_only_from_judges_the_status_a_write_under_way_leaves`); `tests/integration/test_device_status_batch.py` (`test_only_from_leaves_an_admins_status_alone`)
- **INV-STATUS-15.** A status batch may carry a `write_number`: a listed device that a write
  with a higher number has come to first is left as it is, which refuses nothing (issue
  #2533). `devices.status_write_number` is the newest number applied to the device, 0 for
  one that never had any. Every other listed device takes the number, one whose status the
  write does not change too (`only_from`), so once a write is answered none with a lower
  number changes any device it listed, however late it comes. The same number is the same
  write sent again, and is taken. The number is judged under the row lock of the batch's
  SELECT (INV-STATUS-11). The answer repeats the request's `write_number`, by which a caller
  tells an inventory that judges it from one that predates it, and gives as `newer_number`
  the highest number above it that a listed device had, null when there was none. Without
  `write_number`, or with null, no number is judged or stored, as for every other writer of
  the status, an admin's included. \
  Enforced in: `services/inventory/app/routers/devices.py` (`DeviceStatusBatchRequest`, `DeviceStatusBatchResponse`, `update_device_statuses_batch_internal`); `services/inventory/app/services/inventory_service.py` (`set_device_statuses`); `services/inventory/app/models/device.py` (`Device`); `services/inventory/migrations/versions/0029_device_status_write_number.py` (`upgrade`) \
  Pinned by: `services/inventory/tests/test_device_status_batch.py` (`test_a_write_that_arrives_after_a_newer_one_changes_nothing`, `test_a_write_with_the_newest_number_or_a_higher_one_is_taken`, `test_a_batch_is_judged_device_by_device`, `test_a_write_without_a_number_is_judged_by_none_and_leaves_it`, `test_a_numbered_write_an_unknown_id_refuses_takes_no_number`); `services/inventory/tests/test_device_status_batch_live_pg.py` (`test_of_two_writes_at_once_the_higher_number_stands`, `test_a_row_that_takes_the_number_alone_keeps_its_updated_at`); `tests/integration/test_device_status_batch.py` (`test_a_write_that_arrives_after_a_newer_one_changes_nothing`)

## 5. API surface

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/devices` | any signed-in user (non-admins: visible DUTs only) | 200 | INV-AUTH-1, INV-LIST-1 to INV-LIST-4, INV-LIST-17, INV-VIS-1 to INV-VIS-5, INV-RED-1 to INV-RED-4, INV-DEV-19, INV-RED-6 |
| POST | `/devices` | admin | 201 | INV-AUTH-2, INV-DEV-1 to INV-DEV-7, INV-FIELD-1 to INV-FIELD-7, INV-STATUS-1, INV-STATUS-8, INV-POLL-1, INV-POLL-5, INV-COL-1 to INV-COL-3, INV-COL-7, INV-COL-8 |
| POST | `/devices/batch` | any signed-in user (non-admins: visible devices only) | 200 | INV-AUTH-1, INV-BATCH-1 to INV-BATCH-5, INV-RED-1, INV-DEV-19, INV-RED-6 |
| GET | `/devices/{id}` | any signed-in user (non-admins: visible devices only) | 200 | INV-AUTH-1, INV-VIS-6, INV-VIS-7, INV-RED-1, INV-DEV-19, INV-RED-6 |
| PUT | `/devices/{id}` | admin | 200 | INV-AUTH-2, INV-DEV-8 to INV-DEV-11, INV-DEV-19, INV-STATUS-4, INV-STATUS-9, INV-POLL-1, INV-POLL-5, INV-COL-1 to INV-COL-3, INV-COL-7, INV-COL-8 |
| DELETE | `/devices/{id}` | admin | 204 | INV-AUTH-2, INV-DEL-1 to INV-DEL-9, INV-HYP-20 |
| GET | `/devices/{id}/ports` | any signed-in user (non-admins: visible devices only) | 200 | INV-AUTH-1, INV-PORT-1, INV-PORT-2, INV-PORT-12, INV-RED-1, INV-RED-6 |
| POST | `/devices/{id}/ports` | admin | 201 | INV-AUTH-2, INV-PORT-3, INV-PORT-4, INV-COL-1 to INV-COL-3, INV-COL-7, INV-COL-8, INV-DYN-14 |
| POST | `/devices/{id}/ports/bulk` | admin | 201 | INV-AUTH-2, INV-PORT-3, INV-PORT-5, INV-PORT-6, INV-PORT-9, INV-COL-1 to INV-COL-3, INV-COL-7, INV-DYN-14 |
| GET | `/ports/{id}` | any signed-in user (non-admins: ports of visible devices only) | 200 | INV-AUTH-1, INV-PORT-2, INV-PORT-12, INV-RED-1, INV-RED-6 |
| PUT | `/ports/{id}` | admin | 200 | INV-AUTH-2, INV-PORT-7, INV-PORT-10, INV-PORT-12, INV-COL-1 to INV-COL-3, INV-COL-5, INV-COL-7, INV-COL-8, INV-DYN-14 |
| DELETE | `/ports/{id}` | admin | 204 | INV-AUTH-2, INV-PORT-8, INV-DYN-14 |
| GET | `/templates` | any signed-in user | 200 | INV-AUTH-1, INV-TPL-1, INV-TPL-20, INV-TPL-25, INV-TPL-27, INV-RED-5, INV-TPL-34 |
| GET | `/templates/{id}` | any signed-in user | 200 | INV-AUTH-1, INV-TPL-1, INV-TPL-20, INV-TPL-25, INV-RED-5, INV-TPL-34 |
| POST | `/templates` | admin | 201 | INV-AUTH-2, INV-TPL-2 to INV-TPL-14, INV-TPL-32, INV-POLL-1, INV-POLL-5, INV-COL-1 to INV-COL-3, INV-COL-8, INV-TPL-36 |
| PUT | `/templates/{id}` | admin | 200 | INV-AUTH-2, INV-TPL-5, INV-TPL-14 to INV-TPL-18, INV-TPL-24, INV-TPL-31 to INV-TPL-33, INV-POLL-1, INV-POLL-5, INV-COL-1 to INV-COL-3, INV-COL-5, INV-TPL-34, INV-TPL-35, INV-COL-8, INV-TPL-36, INV-HYP-20 |
| DELETE | `/templates/{id}` | admin | 204 | INV-AUTH-2, INV-TPL-19, INV-TPL-37 |
| GET | `/drivers` | any signed-in user | 200 | INV-AUTH-1, INV-DRV-1 |
| GET | `/drivers/{id}` | any signed-in user | 200 | INV-AUTH-1, INV-DRV-1 |
| GET | `/drivers/{id}/download` | any signed-in user | 200 | INV-AUTH-1, INV-DRV-2, INV-DRV-17 |
| POST | `/drivers` (multipart) | admin | 201 | INV-AUTH-2, INV-DRV-3 to INV-DRV-9, INV-DRV-20, INV-DRV-25, INV-COL-8 |
| PUT | `/drivers/{id}` | admin | 200 | INV-AUTH-2, INV-DRV-10, INV-DRV-11, INV-DRV-25, INV-COL-5, INV-COL-8, INV-HYP-20 |
| PUT | `/drivers/{id}/file` (multipart) | admin | 200 | INV-AUTH-2, INV-DRV-3, INV-DRV-4, INV-DRV-12, INV-DRV-18, INV-DRV-20, INV-DRV-25 |
| DELETE | `/drivers/{id}` | admin | 204 | INV-AUTH-2, INV-DRV-13 |
| GET | `/drivers/{id}/config-schema` | any signed-in user | 200 | none here; belongs to `device-configuration.md` |
| GET | `/hypervisors` | admin | 200 | INV-HYP-1, INV-HYP-13 |
| GET | `/hypervisors/{id}` | admin | 200 | INV-HYP-1 |
| POST | `/hypervisors` | admin | 201 | INV-HYP-1 to INV-HYP-4, INV-HYP-11, INV-HYP-12, INV-HYP-14, INV-COL-1, INV-COL-2, INV-COL-8, INV-HYP-18 |
| PUT | `/hypervisors/{id}` | admin | 200 | INV-HYP-1, INV-HYP-2, INV-HYP-5, INV-HYP-6, INV-HYP-11, INV-HYP-12, INV-HYP-14, INV-COL-1, INV-COL-2, INV-COL-5, INV-COL-8, INV-HYP-18, INV-HYP-19 |
| DELETE | `/hypervisors/{id}` | admin | 204 | INV-HYP-1, INV-HYP-7, INV-HYP-19 |
| GET | `/device-groups` | admin | 200 | INV-AUTH-2, INV-GRP-1 |
| POST | `/device-groups` | admin | 201 | INV-AUTH-2, INV-GRP-2, INV-GRP-17, INV-COL-1, INV-COL-2, INV-COL-8 |
| GET | `/device-groups/{id}` | admin | 200 | INV-AUTH-2, INV-GRP-1 |
| PUT | `/device-groups/{id}` | admin | 200 | INV-AUTH-2, INV-GRP-2, INV-GRP-17, INV-GRP-18, INV-COL-1, INV-COL-2, INV-COL-5, INV-COL-8 |
| DELETE | `/device-groups/{id}` | admin | 204 | INV-AUTH-2, INV-GRP-3, INV-GRP-15, INV-GRP-16 |
| POST | `/device-groups/{id}/devices/bulk` | admin | 200 | INV-AUTH-2, INV-GRP-4 to INV-GRP-7 |
| POST | `/device-groups/{id}/devices/bulk-remove` | admin | 200 | INV-AUTH-2, INV-GRP-8, INV-GRP-15 |
| POST | `/device-groups/{id}/permissions/bulk` | admin | 200 | INV-AUTH-2, INV-GRP-9 |
| POST | `/device-groups/{id}/permissions/bulk-remove` | admin | 200 | INV-AUTH-2, INV-GRP-9 |
| GET | `/device-groups/visible-devices?user_id` | the user themself, or any admin | 200 | INV-VIS-8, INV-VIS-9 |
| GET | `/device-groups/device/{id}` | any signed-in user (non-admins: visible devices only) | 200 | INV-GRP-10 to INV-GRP-13, INV-VIS-6 |
| GET | `/devices/export`, `/templates/export` | admin | 200 | INV-BULK-1 to INV-BULK-3, INV-BULK-19, INV-BULK-21, INV-BULK-29, INV-BULK-35, INV-CSV-1, INV-CSV-2 |
| POST | `/devices/import`, `/templates/import` (multipart) | admin | 200 | INV-TPL-5, INV-TPL-32, INV-TPL-35, INV-BULK-4 to INV-BULK-16, INV-BULK-18 to INV-BULK-20, INV-BULK-25, INV-BULK-26, INV-BULK-28, INV-BULK-30, INV-BULK-31 (`create_only`), INV-BULK-34 (`template_id`, `template_updated_at`), INV-BULK-35, INV-CSV-3, INV-COL-1 to INV-COL-3, INV-COL-7, INV-COL-8 |
| POST | `/import/rehearsal` (multipart) | admin | 200 (writes nothing) | INV-BULK-23, INV-BULK-32 |
| `/devices/{id}/config-versions...`, `/devices/{id}/apply-jobs`, `/apply-jobs/...` | | see `device-configuration.md` | | none here |

`GET /devices` takes `template_id`, `topology_type`, `status`, `dut_only`, `search`,
`skip` (default 0), and `limit` (1 to 500, default 50), orders by `created_at`
descending, then id ascending (INV-LIST-17), and answers `{items, total, skip, limit}`.
`GET /templates` takes `template_type` (not validated; an unknown value matches
nothing), `skip`, and `limit` (same bounds) and orders by `created_at` descending, then
id ascending (INV-TPL-27). `GET /drivers` orders by name, `GET /hypervisors` by
`created_at` descending, then id ascending (INV-HYP-13), and `GET /device-groups` by
name (driver and group names are unique, so both orders are total); each takes `skip`
and `limit` with the same bounds. `GET /devices/{id}/ports` takes no `skip` or `limit`
and orders a device's ports oldest first by `created_at`, with no tie-break. A device response carries the template's name, icon, vendor, model, part
number, the driver's id, name, SHA256, filename, and connection type, the template's
exclusive flag, the audit fields, `poll_interval_seconds`,
`resolved_poll_interval_seconds`, `request_id` (INV-DYN-11), and `port_count` (INV-DYN-15).

## 6. Events

Inventory consumes no events. Since issue #1945 it publishes one, through its
transactional outbox: a config version that commits stages one `device.activity` event
on `herd.inventory.activity` in the stream `HERD_INVENTORY`, which inventory owns and
declares at startup on the outbox relay's NATS connection. The event and its rule are
in `device-configuration.md` (section 6, CFG-VER-16); the connection, the stream, and
the relay in `operations-and-observability.md` (OPS-NATS-1, OPS-NATS-19, OPS-OUTBOX-13).

## 7. Internal API

Every route here requires `X-Internal-Token` (INV-INT-1).

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| POST | `/devices/{id}/status` | `X-Internal-Token` | none since issue #1351; kept one release for upgrades | the device | INV-INT-1, INV-STATUS-5, INV-STATUS-6, INV-DEV-19 |
| POST | `/devices/status/batch` | `X-Internal-Token` | reservations (device holds) | `{status, device_ids, write_number, newer_number}` | INV-INT-1, INV-STATUS-6, INV-STATUS-10 to INV-STATUS-15 |
| GET | `/devices/{id}/internal` | `X-Internal-Token` | execution, ai-orchestrator | the device, password values in clear | INV-INT-1, INV-INT-2, INV-RED-3, INV-DEV-19 |
| POST | `/internal/devices/batch` | `X-Internal-Token` | cabling (L3 intent validation; device types; the names at the ends of the cables it lists; the names a topology export writes), execution (the switch names of the wiring status; whether the device of a health row still exists, and its poll interval), reservations (the status of the held devices, once a tick) | list of `{id, name, connection_type, status, exclusive, resolved_poll_interval_seconds}` | INV-INT-1, INV-INT-3, INV-INT-4 |
| POST | `/devices/resolve-by-name` | `X-Internal-Token` | cabling (topology import) | `{resolved: {name: id}}` | INV-INT-1, INV-INT-5 |
| GET | `/devices/health-config` | `X-Internal-Token` | execution (health scheduler) | list of `{device_id, resolved_interval_seconds}` | INV-INT-1, INV-POLL-3 |
| POST | `/devices/internal` | `X-Internal-Token` | execution (dynamic provisioning) | the created or existing device | INV-INT-1, INV-DYN-1 to INV-DYN-6, INV-DYN-9, INV-DYN-13, INV-STATUS-3, INV-COL-1 to INV-COL-3, INV-COL-7, INV-DEV-19, INV-COL-8 |
| DELETE | `/devices/{id}/internal` | `X-Internal-Token` | execution (dynamic teardown) | 204 | INV-INT-1, INV-DYN-7, INV-DYN-8, INV-DYN-14 |
| GET | `/templates/{id}/internal` | `X-Internal-Token` | execution, ai-orchestrator | the template, password-field defaults in clear | INV-INT-1, INV-TPL-20, INV-RED-5, INV-TPL-34 |
| GET | `/templates/{template_id}/recipe-hold/{hypervisor_id}/internal` | `X-Internal-Token` | execution (a dynamic instance create's hold read) | `{template_found, driver_id, hypervisor_id, hypervisor_found}` | INV-INT-1, INV-DYN-12 |
| GET | `/drivers/{id}/internal-download` | `X-Internal-Token` | execution (driver loader) | the archive bytes | INV-INT-1, INV-DRV-2 |
| GET | `/hypervisors/{id}/internal` | `X-Internal-Token` | execution (dynamic provisioning) | `{id, name, endpoint, hypervisor_type, secret_id, enabled, switch_device_id}` | INV-INT-1, INV-HYP-8 |
| GET | `/hypervisors/by-secret/{secret_id}/internal` | `X-Internal-Token` | secrets (delete guard) | list of `{id, name}` | INV-INT-1, INV-HYP-9 |

## 8. Features

### 8.1 Access to inventory routes

**What it does.** Every inventory page needs a signed-in user; browsing is open to every
role, and changing anything is for admins.

**Surfaces.** Every route in section 5. The token check itself is specified in
`identity-and-access.md`.

**Rules.**

- **INV-AUTH-1.** A request with no bearer token, or with a token that does not verify,
  is refused with 401 before the handler runs; any verified token passes the read
  routes. \
  Enforced in: `services/inventory/app/dependencies/auth.py` (`get_current_user_payload`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_list_devices_invalid_token`, `test_batch_invalid_token_returns_401`); `services/inventory/tests/test_device_groups.py` (`test_visible_devices_requires_auth`)
- **INV-AUTH-2.** Every create, update, and delete route for devices, ports, templates,
  drivers, and device groups, and the device group list and detail reads, answer 403
  `Admin or superadmin role required` to a caller whose role claim is not `admin` or
  `superadmin`. \
  Enforced in: `services/inventory/app/dependencies/auth.py` (`require_admin`) \
  Pinned by: `services/inventory/tests/test_rbac_denial.py` (`test_non_admin_denied_json`, `test_non_admin_denied_driver_upload`, `test_non_admin_denied_driver_file_replace`); `services/inventory/tests/test_devices.py` (`test_superadmin_can_create_device`)

**Out of scope.** Group-scoped admin rights do not exist: an admin manages every device.

### 8.2 Device and port templates

**What it does.** An admin defines a template for each kind of device or port: the
custom fields it records (text, number, yes or no, a pick list, or a password), their
defaults, which driver drives it, and its hardware identity. Devices and ports are then
created from templates.

**Surfaces.** User interface `frontend/src/pages/TemplatesPage.tsx` (list, type filter,
Copy, delete) and `frontend/src/pages/TemplateEditorPage.tsx` (view and edit); routes
`GET /templates`, `GET /templates/{id}`, `POST /templates`, `PUT /templates/{id}`,
`DELETE /templates/{id}`.

**Rules.**

- **INV-TPL-1.** Any signed-in user may list and read templates, except dynamic
  templates hidden from a non-admin (INV-TPL-25); the list filters by `template_type`
  when given. \
  Enforced in: `services/inventory/app/routers/templates.py` (`get_templates`, `get_template_by_id`); `services/inventory/app/services/template_service.py` (`list_templates`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_user_can_list_templates`, `test_user_can_get_template`, `test_list_templates_filter_by_type`)
- **INV-TPL-27.** The template list is ordered newest first by `created_at`, and
  templates created at the same instant by id ascending, so `skip` and `limit` pages
  never overlap or skip (issue #1589). \
  Enforced in: `services/inventory/app/services/template_service.py` (`list_templates`) \
  Pinned by: `services/inventory/tests/test_list_order_tiebreak.py` (`test_templates_list_breaks_created_at_ties_by_id`); `services/inventory/tests/test_list_bounds.py` (`test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`)
- **INV-TPL-2.** `template_type` is `device`, `port`, or `dynamic` and defaults to
  `device`. \
  Enforced in: `services/inventory/app/schemas/template.py` (`TemplateCreate`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_template_default_type_device`, `test_create_template_with_type_port`); `services/inventory/tests/test_dynamic_templates.py` (`test_create_dynamic_template`)
- **INV-TPL-3.** A template name is unique; a duplicate answers 409
  `Template with name '<name>' already exists`. A template another request deleted
  between the create's commit and its read-back (`db_refusal.read_committed`) answers
  404 `Template not found`, never a 500 (issue #1829, a decision: the unknown
  template's own refusal). \
  Enforced in: `services/inventory/app/services/template_service.py` (`create_template`, `_integrity_http_error`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_template_duplicate_name`); `services/inventory/tests/test_template_integrity_errors.py` (`test_create_duplicate_name_still_409`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`)
- **INV-TPL-4.** A template has at least one section, and every section name is
  not blank (INV-COL-8). \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_sections`, `SectionDefinition`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_template_empty_sections`, `test_create_template_empty_section_name`); `services/inventory/tests/test_not_blank.py` (`test_a_sections_name_is_judged_by_the_same_validator`)
- **INV-TPL-5.** A field key is non-empty and contains only letters, digits, and
  underscores, matched against the whole key, so a key ending in a newline is refused
  (the old rule's `$` let one final newline through); keys are unique within one
  section. A `device` or `dynamic` template may not add a key, in any case, that names
  what the execution service writes into a driver's context or the sandbox sets in the
  driver child's environment (`connection_type`, `device_id`, `device_name`,
  `hypervisor_endpoint`, `hypervisor_type`, `request_id`, `reservation_id`,
  `sandbox_rlimits`, `transcript_path`, `user_id`; on a `dynamic` template also any key
  starting `secret_`). The names are reserved on both template types for uniformity,
  although `hypervisor_endpoint`, `hypervisor_type`, and `request_id` never reach a
  device's driver and `device_id`, `device_name`, and `connection_type` never reach a
  recipe's context. Create answers 422 at `["body"]` with `Field keys reserved for driver
  context: <keys>`, each refused key once in the order given, from any section. An
  update refuses only a key that no section of the stored template already holds,
  exactly (a key moved between sections is not added): `PUT /templates/{id}` answers 422
  with the same words and changes nothing, and a template import answers 200 with the
  row rejected and those words as its reason (issue #1785). A key outside the character
  set is refused with `Field key must contain only alphanumeric characters and
  underscores: <keys>`, each offending key once, in order, quoted with Python's `repr`
  so a newline shows as `\n`, never raw (`'ip\n'`). A key ending in one newline follows
  the same stored-key rule as a reserved key: create answers 422 at `["body"]` with
  those words, an update that adds it answers 422 with them, and an update that keeps it
  is accepted; a key with any other character is refused at the key itself, on create
  and on update. A
  template stored with a reserved key keeps loading, an update that keeps the key or
  renames it away is accepted, and what its driver receives is stated once, in
  `docs/DRIVERS.md`, Execution metadata. When the inventory service starts it logs one
  WARNING per stored `device` or `dynamic` template that holds a reserved key, naming
  the template id, its type, and the keys, never a value; it changes nothing. A stored
  template of any type whose sections do not name its fields (INV-TPL-34) is skipped
  with one WARNING naming its id, and the check goes on to the next;
  a failure to read the templates at all is logged by its class name and ends the
  check; neither stops startup. A copy of such a template, or an export of it imported
  where no template has its name, is a create, rejected with the same words; so is a
  copy or such an import of a template stored with a key ending in a newline, refused
  with the character words naming that key. A `port` template's fields reach no driver and may use these names. Every
  other key in that character set is valid, the names of members every JavaScript object
  inherits (`constructor`, `toString`, `__proto__`) included: the user interface reads
  and sends them as data (INV-FIELD-8). \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_key_format`, `field_key_is_valid`, `field_key_characters_detail`, `validate_unique_field_keys`, `refuse_newline_and_reserved_field_keys`, `section_field_keys`); `services/inventory/app/services/template_service.py` (`_refuse_added_field_keys`, `stored_field_keys`, `report_stored_field_keys`); `services/inventory/app/main.py` (`lifespan`); `services/common/herd_common/driver_context.py` (`RESERVED_FIELD_KEYS`, `reserved_field_keys`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_template_invalid_field_key`, `test_create_template_duplicate_field_keys`); `services/inventory/tests/test_template_schema_validators.py` (`test_field_key_empty_rejected`); `services/inventory/tests/test_refusal_wording.py` (`test_duplicate_field_keys_are_refused_naming_only_the_repeats`); `services/inventory/tests/test_devices.py` (`test_field_keys_named_like_inherited_object_members_are_ordinary_keys`); `services/inventory/tests/test_template_reserved_field_keys.py` (`test_create_refuses_a_reserved_field_key_naming_it`, `test_create_names_every_reserved_key_once_in_order`, `test_the_secret_prefix_is_refused_on_a_dynamic_template_only`, `test_create_accepts_keys_that_only_resemble_a_reserved_one`, `test_a_port_template_may_use_a_reserved_name`, `test_update_refuses_adding_a_reserved_field_key_and_changes_nothing`, `test_a_stored_reserved_key_keeps_loading_and_an_update_that_keeps_it_is_accepted`, `test_a_reserved_key_stored_in_section_2_may_be_kept_or_moved`, `test_a_stored_reserved_key_may_be_renamed_away`, `test_an_update_beside_a_stored_reserved_key_refuses_only_the_added_ones`, `test_a_reserved_key_added_in_section_2_beside_a_stored_one_is_refused`, `test_an_update_of_a_port_template_may_add_a_reserved_name`, `test_create_refuses_a_field_key_with_a_newline_or_other_character`, `test_create_names_every_key_with_a_newline_once_in_order`, `test_create_accepts_the_plain_key`, `test_update_refuses_adding_a_field_key_with_a_newline`, `test_a_stored_key_ending_in_a_newline_loads_stays_editable_and_can_be_renamed`, `test_a_bulk_import_refuses_a_row_that_creates_or_adds_a_reserved_key`, `test_a_bulk_import_refuses_a_row_that_creates_a_key_ending_in_a_newline`, `test_startup_reports_each_stored_template_holding_a_reserved_key`, `test_startup_report_never_raises_on_a_database_error`, `test_a_malformed_stored_template_is_skipped_and_the_check_goes_on`, `test_the_service_runs_the_report_at_startup`); `services/common/tests/test_driver_context.py` (`test_a_reserved_name_is_refused_in_every_case`, `test_a_name_that_only_resembles_a_reserved_one_is_not_refused`, `test_refused_keys_are_listed_once_each_in_first_seen_order`); `services/execution/tests/test_driver_context_metadata_keys.py` (`test_the_reserved_list_is_exactly_the_names_the_code_writes`, `test_no_herd_key_is_written_into_a_dict_outside_the_context_builders`, `test_the_builders_write_only_the_field_keys_and_the_secret_entries_as_templates`, `test_real_calls_agree_with_the_scan`); `tests/integration/test_driver_flow.py` (`test_a_template_may_not_add_a_field_key_the_driver_context_reserves`)
- **INV-TPL-6.** The same key may appear in two sections; device validation then treats
  it as one field defined by the later section. Two different keys that differ only in
  case are INV-TPL-32. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: none
- **INV-TPL-7.** A `dropdown` field needs a non-empty options list with no blank option;
  any other type may not carry options. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_options_and_default`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_dropdown_without_options`, `test_create_template_dropdown_empty_options_list`, `test_non_dropdown_with_options`, `test_create_template_dropdown_empty_option_string`); `services/inventory/tests/test_template_schema_validators.py` (`test_dropdown_rejects_empty_options_list`)
- **INV-TPL-8.** A field default must match the field type (a string for `string` and
  `password`, a number for `number`, a boolean for `boolean`), and a dropdown default
  must be one of its options. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_options_and_default`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_template_default_type_mismatch`, `test_template_dropdown_default_not_in_options`); `services/inventory/tests/test_template_schema_validators.py` (`test_string_default_must_be_string`, `test_number_default_must_be_number`, `test_boolean_default_must_be_boolean`)
- **INV-TPL-9.** A `device` template needs a driver and a non-blank vendor and model; a
  `port` template needs neither, and a missing vendor or model is stored as `unknown`. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_sections`); `services/inventory/app/services/template_service.py` (`create_template`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_device_template_without_driver_returns_422`, `test_create_device_template_requires_vendor_and_model`, `test_create_port_template_without_identity_succeeds`)
- **INV-TPL-10.** Vendor, model, and part number, when given, must not be blank or
  whitespace, on create, on update, and in an import row, for a template that exists and one
  that does not (INV-COL-8; issue #2494: an update took a blank part number). Null still
  clears the part number. \
  Enforced in: `services/inventory/app/schemas/template.py` (`TemplateString`, `TemplateCreate`, `TemplateUpdate`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_device_template_rejects_whitespace_vendor`); `services/inventory/tests/test_template_schema_validators.py` (`test_template_part_number_whitespace_rejected`); `services/inventory/tests/test_not_blank.py` (`test_a_field_and_its_update_refuse_the_same_values`, `test_a_null_and_an_absent_part_number_are_accepted`, `test_a_template_stored_with_a_blank_part_number_keeps_it_until_it_is_changed`, `test_an_import_row_with_a_blank_part_number_is_rejected_new_or_stored`, `test_what_an_export_of_rows_stored_blank_does_when_it_is_imported_back`)
- **INV-TPL-11.** A `port` template may not carry a driver, and only a `dynamic` template
  may carry a hypervisor. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_sections`) \
  Pinned by: `services/inventory/tests/test_template_schema_validators.py` (`test_template_driver_on_port_template_rejected`); `services/inventory/tests/test_dynamic_templates.py` (`test_hypervisor_id_on_device_template_422`)
- **INV-TPL-12.** A `dynamic` template needs both a driver (its recipe) and a hypervisor;
  it is exempt from the vendor and model requirement. See ADR 0004. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_sections`) \
  Pinned by: `services/inventory/tests/test_dynamic_templates.py` (`test_create_dynamic_template`, `test_dynamic_template_missing_driver_422`, `test_dynamic_template_missing_hypervisor_422`)
- **INV-TPL-13.** On create, a `dynamic` template's driver must be a `Hypervisor`
  package and a `device` template's driver must not be. \
  Enforced in: `services/inventory/app/services/template_service.py` (`_validate_driver_connection_type`, `create_template`) \
  Pinned by: `services/inventory/tests/test_dynamic_templates.py` (`test_dynamic_template_non_hypervisor_driver_422`, `test_device_template_hypervisor_driver_422`)
- **INV-TPL-14.** A driver or hypervisor id that does not exist answers 422
  `Referenced hypervisor or driver does not exist`, never a name conflict, on create
  and on an update whether or not its body names the template (issue #1654: an
  update that did not name it answered 500). The refusal is classified by its
  SQLSTATE, or SQLite's extended error code, never by its text. The one exception: an
  update of a `dynamic` template that has an instance device and names an unknown
  `driver_id` or `hypervisor_id` is a change, so it answers INV-TPL-33's 409 before
  this check is reached. \
  Enforced in: `services/inventory/app/services/template_service.py` (`_integrity_kind`, `_integrity_http_error`, `update_template`) \
  Pinned by: `services/inventory/tests/test_template_integrity_errors.py` (`test_create_fk_violation_is_422_not_name_conflict`, `test_update_fk_violation_without_a_name_is_422_not_a_500`, `test_integrity_kind_postgres_sqlstates`, `test_integrity_kind_sqlite_error_codes`, `test_integrity_kind_never_reads_a_class_from_the_text`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_dynamic_template_naming_a_deleted_hypervisor_answers_422`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_hypervisor_deleted_before_the_template_create_inserts_answers_422`)
- **INV-TPL-15.** `PUT /templates/{id}` changes only the fields the body names: an
  omitted field is kept, and an explicit null clears a nullable one (`icon`,
  `description`, `part_number`, `poll_interval_seconds`; a null on a NOT NULL field
  is INV-COL-5). An unknown id answers 404, and so does a template another request
  deleted after the update read it: the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back after the commit (`db_refusal.read_committed`) finds none (issue #1829), as a port update answers (INV-PORT-7). \
  Enforced in: `services/inventory/app/schemas/template.py` (`TemplateUpdate`); `services/inventory/app/services/template_service.py` (`update_template`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_update_template`, `test_update_template_icon`, `test_update_template_can_clear_part_number`, `test_update_template_can_clear_description`, `test_update_template_omitted_description_is_kept`, `test_update_template_not_found`); `services/inventory/tests/test_poll_interval.py` (`test_update_template_can_clear_poll_interval_to_null`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`)
- **INV-TPL-30.** A template stores the id of the account that created it as `created_by`
  (issue #2621). `POST /templates` and an import row that creates, with `create_only` and
  without it, store the caller's id for every template type, and leave `modified_by` null.
  The id is the `sub` of the request's validated token; a `created_by` in a body, a query
  parameter, a header, or an import row is ignored. A create whose token has a `sub` that
  is not a UUID answers 401 `Invalid subject in token` (IAM-CLAIM-3) and stores nothing. No
  route creates a template for an `X-Internal-Token`. One function of the service inserts
  templates for a caller, and it cannot be called without a creator; the startup stores
  "Network card" with none (INV-TPL-37). No later write changes
  `created_by` or `created_at`: an update, through `PUT /templates/{id}` or an import,
  records the caller's id as `modified_by`, and an update that changes a stored value
  advances `updated_at`. A template stored before migration 0030, or by an inventory of the earlier release that still
  ran after it, has a null `created_by`, and keeps it: null says that the creator is not
  known, and no reader may take it for the caller. Every answer that carries `modified_by`
  carries `created_by`, for the same readers (INV-TPL-1), as a device's does (INV-DEV-5).
  The export has neither, and no page shows `created_by`. \
  Enforced in: `services/inventory/app/routers/templates.py` (`create_new_template`, `update_template_by_id`, `_template_to_response`); `services/inventory/app/services/template_service.py` (`create_template`, `update_template`); `services/inventory/app/services/bulk_service.py` (`_import_template_row`); `services/inventory/app/models/template.py` (`DeviceTemplate`) \
  Pinned by: `services/inventory/tests/test_template_creator.py` (`test_a_created_template_names_the_account_of_the_request`, `test_every_template_answer_has_the_creator_beside_the_last_editor`, `test_no_update_changes_the_creator`, `test_an_import_that_updates_leaves_the_creator`, `test_no_later_write_moves_the_time_of_the_create`, `test_a_refused_create_leaves_the_creator`, `test_a_template_stored_before_names_nobody_and_stays_so`, `test_an_account_named_by_the_request_itself_is_ignored`, `test_a_token_that_names_no_account_creates_nothing`, `test_the_internal_token_creates_no_template`, `test_a_rehearsed_create_is_the_callers_and_stores_nothing`, `test_the_export_names_no_creator`, `test_a_create_that_names_no_creator_cannot_be_called`, `test_one_function_of_the_service_makes_a_template_row_for_a_caller`); `services/inventory/tests/test_bulk_create_only.py` (`test_each_kind_of_row_has_its_exact_answer_and_leaves_exactly_its_writes`, `test_the_mode_leaves_every_column_of_a_template_that_an_import_writes`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_of_two_requests_for_one_name_exactly_one_gets_it`, `test_beside_every_other_write_a_template_names_whose_create_won`); `services/inventory/tests/test_device_audit.py` (`test_template_driver_and_hypervisor_updates_stamp_the_editor`, `test_bulk_import_stamps_the_importing_user`); `tests/integration/test_bulk_import_export.py` (`test_a_create_only_import_leaves_a_stored_template_as_it_was`)
- **INV-TPL-16.** An update whose body names `driver_id` or `hypervisor_id` re-runs the
  create-time requirements of INV-TPL-9, INV-TPL-11, and INV-TPL-12 and the
  connection-type rule of INV-TPL-13 on the merged driver and hypervisor against the
  stored template type, answering 422 with the create path's words (for example
  `Device templates must have a driver`, `Dynamic templates must have a hypervisor`,
  `hypervisor_id is only valid on dynamic templates`), so an update cannot clear a
  device template's driver or a dynamic template's hypervisor. An update that names
  neither is not re-checked. On a `dynamic` template the checks run on the values the
  row holds once the update has read it `FOR UPDATE` (INV-TPL-33), and a change of
  either that passes them is still refused while an instance device of the template
  exists (INV-TPL-33). On a `device` template a change of the driver is also judged by
  INV-HYP-20. \
  Enforced in: `services/inventory/app/services/template_service.py` (`update_template`, `_judge_merged_references`, `_lock_template_row`, `_validate_driver_and_hypervisor_presence`, `_validate_driver_connection_type`) \
  Pinned by: `services/inventory/tests/test_dynamic_templates.py` (`test_update_device_template_clearing_driver_is_422`, `test_update_device_template_to_hypervisor_driver_is_422`, `test_update_device_template_adding_hypervisor_is_422`, `test_update_dynamic_template_clearing_hypervisor_or_driver_is_422`, `test_update_template_driver_swap_within_contract_still_succeeds`)
- **INV-TPL-17.** An update that replaces `sections` keeps at least one section and
  does not re-validate existing devices' `field_data` against the new sections. \
  Enforced in: `services/inventory/app/schemas/template.py` (`TemplateUpdate`); `services/inventory/app/services/template_service.py` (`update_template`) \
  Pinned by: `services/inventory/tests/test_template_schema_validators.py` (`test_template_update_empty_sections_rejected`); `services/inventory/tests/test_template_device_flow.py` (`test_template_update_does_not_break_existing_devices`)
- **INV-TPL-18.** The exclusive flag defaults to true and may be changed by an update;
  every device read reports its template's current flag. \
  Enforced in: `services/inventory/app/models/template.py` (`DeviceTemplate`); `services/inventory/app/routers/devices.py` (`_device_to_response`) \
  Pinned by: `services/inventory/tests/test_templates.py` (`test_create_template_exclusive_default`, `test_update_template_exclusive`); `services/inventory/tests/test_devices.py` (`test_device_response_includes_exclusive`, `test_every_device_read_answers_the_stored_template_and_driver_fields`)
- **INV-TPL-19.** A template that any device or port still references, or that a dynamic
  template names as its port template (INV-TPL-36, issue #2653), cannot be deleted:
  409 `Cannot delete template: devices still reference it` (checked first),
  `Cannot delete template: ports still reference it`, or `Cannot delete template: dynamic
  templates still name it for their ports`. Otherwise one DELETE statement
  removes the row and the commit follows (issue #1829). A device, dynamic instance,
  or port committed by another request after the counts makes the foreign key refuse
  the delete, at the statement or at the commit (a dynamic instance create holds the
  template `FOR SHARE`, so the delete waits for it and is then refused); the delete is
  rolled back and answers the same 409, naming devices, ports, or dynamic templates as the
  counts, run again, find them, and devices when the reference was already removed again. Only a
  foreign-key refusal (SQLSTATE 23503, through `db_refusal.sqlstate_of`) answers the
  409; any other refusal is not reported as a reference and answers 500. A DELETE that
  matches no row (another delete committed first) answers 404 `Template not found`. A
  `dynamic` template is also held while execution tracks a live instance of it (issue
  #2005): its delete reads the row `FOR UPDATE` (`_lock_template_row`, bounded as in
  INV-TPL-33) before the counts and holds it until the DELETE commits, and after the
  reference counts, which answer first with no call, asks execution for the live
  ledger rows (`CREATING` or `ACTIVE`) that name the template (`dynamic-resources.md`,
  DYN-HOLD-2): one or more answers 409 `Cannot delete template: execution still tracks
  an instance of it (one being created, or one whose teardown has not finished)`, and an
  answer it cannot use, or none, 503 `The execution service could not say whether a
  dynamic instance still depends on this; nothing was changed. Try again once the
  execution service answers`; nothing is deleted. A create whose row the ask did not
  count reads the template again `FOR SHARE` after its row is committed (INV-DYN-12) and
  finds it gone before any recipe step. A `device` or `port` template is deleted
  without a lock or a call. \
  Enforced in: `services/inventory/app/services/template_service.py` (`delete_template`, `_refuse_while_referenced`, `_lock_template_row`, `TEMPLATE_DEVICES_DETAIL`, `TEMPLATE_PORTS_DETAIL`); `services/inventory/app/services/live_ledger.py` (`refuse_while_live_rows`, `TEMPLATE_LIVE_ROWS_DETAIL`, `LIVE_ROWS_UNKNOWN_DETAIL`); `services/inventory/app/services/db_refusal.py` (`sqlstate_of`, `FOREIGN_KEY_VIOLATION`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`); `services/inventory/app/services/template_service.py` (`_refuse_while_referenced`, `TEMPLATE_NAMED_DETAIL`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_delete_template_blocked_by_devices`); `services/inventory/tests/test_ports.py` (`test_delete_port_template_blocked_by_ports`); `services/inventory/tests/test_template_service_unit.py` (`test_delete_template_with_port_refs`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_reference_committed_after_the_counts_makes_the_template_delete_answer_409`, `test_a_template_delete_refused_at_its_commit_answers_the_count_checks_409`, `test_a_template_delete_refused_by_a_reference_gone_again_answers_the_device_409`, `test_a_template_delete_refused_for_another_reason_is_not_the_reference_409`, `test_a_template_deleted_by_another_request_after_the_read_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_committed_after_the_counts_makes_the_template_delete_answer_409`, `test_an_open_instance_create_makes_the_template_delete_wait_then_answer_409`, `test_a_port_committed_after_the_counts_makes_the_template_delete_answer_409`); `services/inventory/tests/test_live_ledger_rows.py` (`test_a_dynamic_template_delete_asks_execution`, `test_a_device_or_port_template_is_deleted_without_a_call`, `test_the_device_count_of_a_dynamic_template_delete_answers_first`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it`, `test_an_open_hold_read_makes_the_write_wait_then_count_the_row`); `tests/integration/test_dynamic_resources.py` (`test_a_live_row_with_no_device_holds_its_templates_recipe`); `services/inventory/tests/test_machine_ports.py` (`test_a_port_template_a_dynamic_template_names_is_not_deleted`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_a_refused_delete_of_a_port_template_changes_no_row`, `test_a_port_templates_delete_beside_a_template_that_names_it`)
- **INV-TPL-20.** A template read returns the driver's name, SHA256, filename, and
  connection type (null for a template without a driver), and returns its sections as
  stored for admin and internal callers; a non-admin read masks password-field defaults
  (INV-RED-5). \
  Enforced in: `services/inventory/app/routers/templates.py` (`_template_to_response`) \
  Pinned by: `services/inventory/tests/test_templates_internal.py` (`test_internal_template_exposes_driver_sha256_and_filename`, `test_internal_template_null_driver_fields_for_port_template`); `services/inventory/tests/test_template_default_redaction.py` (`test_admin_template_reads_return_password_defaults_in_clear`, `test_internal_template_read_returns_password_defaults_in_clear`)
- **INV-TPL-21.** The templates page's Copy creates `Copy of <name>` carrying the
  type, driver, hypervisor, exclusive flag, icon, description, identity, poll interval,
  and sections, and shows the server's detail when the create is refused. The copy's
  name always fits its column: a source name too long for the prefix is cut from its
  end, by characters, to make `Copy of <name>` exactly 255 characters. \
  Enforced in: `frontend/src/pages/TemplatesPage.tsx` (`handleCopy`); `frontend/src/lib/copyName.ts` (`copyName`, `NAME_MAX_LENGTH`) \
  Pinned by: `frontend/src/test/pages/TemplatesPage.test.tsx` (`copies a dynamic template with template_type, driver_id, and hypervisor_id (issue #473)`, `copies a device template with its driver and identity fields`, `surfaces the backend detail on a copy failure`, `cuts a long template name so the copy's name fits its 255-character column`); `frontend/src/test/lib/copyName.test.ts` (`a %i-character name gives a copy name within the 255-character column`, `never splits a character outside the BMP`)
- **INV-TPL-22.** The templates page offers All, Device, Port, and Dynamic type filters,
  and shows Create Template, Copy, and Delete only to admins. \
  Enforced in: `frontend/src/pages/TemplatesPage.tsx` (`TYPE_FILTER_OPTIONS`, `TemplatesPage`) \
  Pinned by: `frontend/src/test/pages/TemplatesPage.test.tsx` (`offers a Dynamic option and filters by it (issue #473)`); `frontend/src/test/pages/TemplatesPage.states.test.tsx` (`a non-admin sees no Create Template button and no Actions column`, `an admin sees the Create Template button and Actions column`)
- **INV-TPL-23.** The template editor disables the type select when editing an existing
  template, offers only non-Hypervisor drivers for a device template and only Hypervisor
  drivers for a dynamic one. Each driver option (`<name> (<connection type>)`) and each
  hypervisor option of a dynamic template (`<name> (<hypervisor type>)`) puts the name
  through `isolated`, its value the id, and the read-only view's driver line holds the
  driver's name in a `<bdi>` holding `containedText` of it and carrying
  `BREAK_ANYWHERE_CLASS` (CONVENTIONS, Toasts; issue #1854). \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`TemplateEditorPage`); `frontend/src/lib/operatorText.ts` (`isolated`, `containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`Type select is disabled once editing an existing template`, `renders the read-only summary fields`); `frontend/src/test/pages/TemplateEditorPage.test.tsx` (`device type: driver dropdown excludes Hypervisor-type drivers`, `dynamic type: shows a Recipe Driver selector filtered to Hypervisor-type drivers`, `each driver and hypervisor option names it through its isolate, the value its id (issue #1854)`)
- **INV-TPL-24.** The update body has no `template_type` field, so a template's type
  never changes after create; a `template_type` sent in the body is ignored. \
  Enforced in: `services/inventory/app/schemas/template.py` (`TemplateUpdate`) \
  Pinned by: none
- **INV-TPL-25.** A non-admin sees a `dynamic` template only when its hypervisor's
  `device_group_id` is a device group one of their user groups holds a permission on
  (the same grants as INV-VIS-1); a hypervisor with no device group makes its templates
  admin-only. A hidden dynamic template is left out of the list and its `total`, and its
  read answers the same 404 `Template not found` as an unknown id. The group lookup runs
  only for a dynamic template read, or a listing whose type filter allows dynamic
  templates while at least one exists, and fails closed with 503 like INV-VIS-2. Admins
  are not filtered (issue #1053; `dynamic-resources.md`, DYN-REQ-9). \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`resolve_visible_dynamic_hypervisor_ids`, `dynamic_template_visible`, `dynamic_templates_exist`); `services/inventory/app/routers/templates.py` (`get_templates`, `get_template_by_id`); `services/inventory/app/services/template_service.py` (`list_templates`) \
  Pinned by: `services/inventory/tests/test_dynamic_visibility.py` (`test_dynamic_template_visible_through_its_hypervisors_device_group`, `test_hidden_dynamic_template_answers_like_an_unknown_id`, `test_admin_sees_every_dynamic_template_without_a_group_lookup`, `test_physical_template_read_needs_no_group_lookup`, `test_dynamic_template_read_fails_closed_when_auth_cannot_answer`, `test_template_list_hides_invisible_dynamic_templates_and_counts_what_it_shows`, `test_template_list_of_another_type_skips_the_group_lookup`, `test_user_with_no_groups_sees_no_dynamic_template`)
- **INV-TPL-26.** When an existing template's read fails, the editor renders no form,
  no Edit, and no Save: a 404 shows `Template not found`, and any other failure (no
  answer, a 5xx) shows `Could not load this template.` with the server's reason and
  Retry. A failed driver or hypervisor list shows `Could not load drivers.` or `Could not
  load hypervisors.` with Retry under its picker instead of an empty picker (issue
  #1320). When a refresh of a template already shown fails, the page stays and
  `Could not refresh this template.` with Retry shows above it. \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`TemplateEditorPage`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`shows the not-found message when the fetch answered 404`, `shows a load error with Retry, and no editor, when the fetch failed otherwise (#1320)`); `frontend/src/test/pages/pageLoadFailureForms.test.tsx` (`a 404 keeps the deliberate 'Template not found'`, `Retry loads the template`, `a failed driver list shows its own load error under the driver picker`, `a failed hypervisor list shows its own load error under the hypervisor picker`, `keeps the record on screen and says the refresh failed, with Retry`)

- **INV-TPL-28.** While the template editor is in edit mode, its form is unsaved when
  any value differs from the template it opened (for `/templates/new`, from the blank
  form), sections and their fields compared by value; a value typed and typed back is no
  change, and a field's `default` and `options` read the same whether missing,
  `undefined`, or `null`, so the type of a field with no default and no options changed
  and changed back is no change. While unsaved, the browser asks before a reload, a tab
  close, or a navigation to another document (`beforeunload`), and an in-app navigation
  that changes the path or the query string opens `Leave without saving?` reading `This
  template has changes that are not saved. If you leave, they are lost.`, with `Keep
  editing` (stays, edits intact) and `Leave` (goes once), the same guard as the topology
  editor (`topology.md`, TOPO-UI-25 and TOPO-UI-26). Viewing never asks; the form's Cancel
  puts the template back, so leaving after it does not ask; a successful update leaves
  edit mode and shows the template the server answered (a trimmed name, a description
  a blank field cleared, INV-TPL-29), so the next Edit opens clean, unless the form was
  edited after Save. The form stays editable while an update is in flight: once the
  update answers, the form shows the answer and leaves edit mode only when it still holds
  what was sent or Cancel already left edit mode; a form edited after Save stays in edit
  mode with those edits, unsaved against the answer, so a navigation held meanwhile keeps
  the question open (issue #1660). From the update's
  answer on, the template the form is compared with, and the one Cancel puts back, is
  that answer, whether the refetch after the update succeeds, fails, or is still in
  flight (the update writes it into the template's cached read, issue #1660). A
  navigation held while the form was unsaved goes where the user was going once the form
  reads clean with no answer from the user (an update that lands while the question is
  open, or a refetch that answers what the form holds), the same guard decision as
  TOPO-UI-26; an update that fails leaves the question open. A successful
  create goes to `/templates` without asking, though that render still reads the form as
  unsaved; a refused create keeps the edits at stake (issue #1342). \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`hasUnsavedChanges`, `savedForm`, `useUnsavedChangesGuard`, `UNSAVED_TEMPLATE_TEXT`, `handleCancel`); `frontend/src/lib/templateForm.ts` (`templateFormChanged`, `templateFormFrom`, `NEW_TEMPLATE_FORM`); `frontend/src/api/templates.ts` (`useUpdateTemplate`); `frontend/src/hooks/useUnsavedChangesGuard.ts` (`useUnsavedChangesGuard`) \
  Pinned by: `frontend/src/test/lib/templateForm.test.ts` (`templateFormChanged (issue #1342)`, `templateFormFrom (issue #1342)`); `frontend/src/test/pages/TemplateEditorPage.UnsavedChanges.test.tsx` (`the blank form is clean: Back goes to the list at once`, `a typed name asks before Back; Keep editing keeps it; Leave goes`, `a successful create goes to the list without asking, though the form still read as unsaved`, `a refused create keeps the edits at stake`, `viewing, and editing with nothing changed, never ask`, `an edit asks before leaving; the form's Cancel puts the template back and nothing is asked`, `a successful update leaves edit mode, so leaving does not ask`, `after an update with a padded name the next Edit is clean before a keystroke`, `after an update that cleared the description the next Edit is clean and empty before a keystroke`, `a field's type changed and changed back is no edit (its null default and options read the same)`); `frontend/src/test/pages/TemplateEditorPage.UpdateRefetch.test.tsx` (`the refetch answers %s: the next Edit is clean before a keystroke, and Cancel puts back the stored name`, `the refetch still in flight: the page reads clean once the update answers, and an Edit after Cancel is clean`, `the refetch still in flight: a navigation goes without asking`, `an update in flight, then a nav click: the question opens, and once the update lands the user is where they clicked`, `an update in flight, a further edit, then a nav click: once the update lands the question is still open and the further edit is kept`, `an update in flight that fails after a further edit, then a nav click: the question stays open and the further edit is kept`, `Cancel while an update is in flight, then Edit and a new edit: once the update lands the edit is kept and the question is still open`, `Cancel while an update is in flight: once the update lands the next Edit opens the stored template, clean`, `an update in flight that fails, then a nav click: the question stays open and Keep editing keeps the edit`, `a refetch that lands the name the form holds (another admin stored it): the held navigation goes`); `frontend/src/test/api/templates.test.tsx` (`useUpdateTemplate puts its answer under useTemplate's key, so the detail reads it when the refetch %s (#1660)`)
- **INV-TPL-29.** On an update, the template editor sends a blank or whitespace-only
  description as null, which clears it (INV-TPL-15), and an untouched one as stored;
  every other key of the body is the same either way. On a create a blank description
  is left out of the body (issue #1654). \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`TemplateEditorPage`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`an untouched description is sent as stored, with every other key as stored (#1654)`, `clearing the description on edit sends null and leaves every other key as before (#1654)`); `frontend/src/test/pages/TemplateEditorPage.UnsavedChanges.test.tsx` (`after an update that cleared the description the next Edit is clean and empty before a keystroke`)
- **INV-TPL-31.** An update of a `dynamic` template whose sections do not keep one of
  its password fields is refused with 409 `A password field of a dynamic template cannot
  be removed, renamed, or retyped while instance devices of the template exist; wait for
  those instances to be torn down, or end the reservations that hold them, then edit the
  template` while any device of the template exists (an instance device row exists
  until teardown deletes it, INV-DYN-7; the admin create refuses a dynamic template,
  INV-DYN-8, so every such row is an instance; the count is the one INV-TPL-19 makes). A
  password field is kept when the new sections still define that exact key, in any
  section, as a field that counts as `password` (INV-RED-4): removing it, renaming it,
  re-casing it (another key), or retyping it to `string`, `number`, `boolean`, or
  `dropdown` does not keep it; moving it between sections, reordering, changing its
  label, default, or `required`, adding a field, and editing, retyping, or removing a
  non-password field all keep it. The refused update changes nothing, other fields of
  the same body included. A template import that updates the template through the
  same update rejects the row with the same words as its reason. With no instance
  device, and on a `device` or `port` template, the update is not refused. The rule
  keeps an instance's stored password value under a key the template types as
  `password`: on a dynamic template a key the template does not define is kept as
  stored (INV-RED-4). The update and an instance create are serialized on the template
  row: a dynamic template update with sections reads the row `FOR UPDATE`, its stored
  sections refreshed, before it judges the sections and counts the instances, and the
  instance create (INV-DYN-1) reads it `FOR SHARE` before it validates the instance's
  `field_data` and copies the template's defaults in, holding it until its insert
  commits or rolls back; after a refused insert of a generated name it reads the row
  again before the next name. So an update counts every instance whose create read the
  row before it, and a create that reads the row after an update stores against the
  updated sections. Each takes the template row before any other row and holds no other
  template row. The other writers that lock the row: a dynamic template update whose
  body names `driver_id` or `hypervisor_id` reads it `FOR UPDATE` the same way
  (INV-TPL-33); any other template update without sections, or of another type, locks
  it with its own UPDATE at commit; a template delete
  (INV-TPL-19) with its DELETE statement, after its unlocked counts, but a `dynamic`
  template's delete `FOR UPDATE` before its counts; execution's hold read takes it
  `FOR SHARE` (INV-DYN-12); every path that takes it `FOR UPDATE` first bounds each lock
  wait of its transaction to 1 s (INV-TPL-33); a device or port
  insert takes a key-share lock on its template as its foreign key check (the admin
  device create and a device import row refuse a dynamic template before inserting);
  a template import updates each row through `update_template` and commits it on its
  own, while a dry run holds every row it updated until the rehearsal ends. \
  Enforced in: `services/inventory/app/services/template_service.py` (`update_template`, `_lock_template_row`, `_refuse_password_field_change_with_instances`, `PASSWORD_FIELD_IN_USE_DETAIL`); `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `_read_instance`); `services/common/herd_common/field_masking.py` (`password_keys_not_kept`); `services/inventory/app/services/bulk_service.py` (`_import_template_row`) \
  Pinned by: `services/inventory/tests/test_dynamic_template_instance_lock_live_pg.py` (`test_an_open_instance_create_makes_the_update_wait_and_then_refuse_it`, `test_an_open_update_makes_the_instance_create_wait_and_store_the_new_fields`, `test_a_generated_name_retry_reads_the_template_again_after_its_rollback`, `test_an_update_that_waited_judges_the_sections_stored_while_it_waited`); `services/common/tests/test_field_masking.py` (`test_each_change_to_a_templates_fields_keeps_or_drops_its_password_keys`, `test_a_duplicate_stored_key_is_one_password_key`, `test_a_stored_template_with_no_password_field_keeps_everything`); `services/inventory/tests/test_dynamic_template_password_fields.py` (`test_a_password_field_change_is_refused_while_an_instance_exists`, `test_a_password_field_change_is_allowed_with_no_instance`, `test_a_password_field_change_is_allowed_once_the_instances_are_torn_down`, `test_an_edit_that_keeps_every_password_field_is_allowed_with_an_instance`, `test_an_update_without_sections_is_allowed_with_an_instance`, `test_a_device_templates_password_field_change_is_not_refused`, `test_a_template_import_row_that_renames_a_password_field_is_rejected`, `test_the_refusal_text_is_the_one_the_service_raises`)
- **INV-TPL-32.** A `device` or `dynamic` template may not hold two different field
  keys that differ only in case (`ip` and `IP`), in one section or in two: the sandbox
  names each variable of the driver child's environment by the key upper-cased, so the
  two would be one variable holding whichever value came last, and the masking
  (INV-RED-4) treats them as one key. Two keys differ only in case when
  `herd_common.field_masking.any_case_match` joins them (`str.upper` or `str.casefold`
  gives them one form), the same comparison the masking makes, so the refusal is never
  looser than it; keys a chain of such matches links form one group. Every key the API
  accepts is ASCII (`_FIELD_KEY` allows letters, digits, and underscores, and a stored
  key an update keeps may end in a newline, INV-TPL-5), and on ASCII text the two folds
  join exactly the same pairs; the second fold guards a future widening of the key
  rule. The same key
  repeated in two sections is one key (INV-TPL-6). Create answers 422 at `["body"]` with
  `Field keys that differ only in case: <groups>`, each group's keys once in the order
  given, groups in the order of their first key, separated by `; ` (`ip, IP; mask,
  MASK`); a body that also breaks INV-TPL-5 gets that refusal alone. An update refuses
  only a group that holds a key no section of the stored template already holds,
  exactly, naming the whole group: `PUT /templates/{id}` answers 422 with the same words
  and changes nothing, and a template import answers 200 with the row rejected and those
  words as its reason. A template stored with such a pair keeps loading, and an update
  that keeps the pair, moves it between sections, or renames one key away is accepted.
  A re-cased key that has no partner in the new sections is accepted (`ip` to `IP`);
  re-casing a member of a stored pair adds a key and is refused (`ip, IP` to `ip, Ip`
  answers 422 naming `ip, Ip`). When the inventory service starts it logs one WARNING per stored
  `device` or `dynamic` template holding such a group, naming the template id, its type,
  and the groups, never a value, through the same check as INV-TPL-5's report. A `port`
  template's fields reach no driver and may hold such keys. What a driver receives for a
  stored pair, and for the other ways two such keys still meet in one driver call, is
  stated in `docs/DRIVERS.md`, Field keys that differ only in case (issue #1802). \
  Enforced in: `services/common/herd_common/field_masking.py` (`keys_differing_only_in_case`); `services/common/herd_common/driver_context.py` (`case_colliding_field_keys`, `case_colliding_field_keys_detail`); `services/inventory/app/schemas/template.py` (`refuse_case_colliding_field_keys`); `services/inventory/app/services/template_service.py` (`_refuse_added_field_keys`, `report_stored_field_keys`) \
  Pinned by: `services/common/tests/test_driver_context.py` (`test_the_groups_are_the_classes_any_case_match_links`, `test_keys_the_environment_folds_together_are_always_one_group`, `test_each_fold_alone_joins_a_pair_the_grouping_keeps`, `test_groups_list_each_key_once_in_first_seen_order`, `test_a_key_repeated_exactly_is_one_key`, `test_a_driver_template_reports_each_group`, `test_a_template_whose_fields_reach_no_driver_has_no_group`, `test_added_keeps_only_the_groups_holding_an_added_key`, `test_the_detail_names_each_group`); `services/inventory/tests/test_template_case_colliding_field_keys.py` (`test_create_refuses_keys_that_differ_only_in_case_naming_them`, `test_create_accepts_keys_that_are_not_case_only_spellings`, `test_a_port_template_may_hold_keys_that_differ_only_in_case`, `test_a_body_breaking_two_rules_gets_the_reserved_refusal_alone`, `test_update_refuses_adding_keys_that_differ_only_in_case_and_changes_nothing`, `test_a_stored_pair_keeps_loading_and_an_update_that_adds_no_key_to_it_is_accepted`, `test_a_re_cased_key_with_no_partner_is_accepted`, `test_re_casing_a_member_of_a_stored_pair_adds_a_key_and_is_refused`, `test_an_update_beside_a_stored_pair_refuses_only_the_groups_it_adds_to`, `test_an_update_of_a_port_template_may_add_keys_that_differ_only_in_case`, `test_a_bulk_import_refuses_a_row_that_creates_or_adds_keys_that_differ_only_in_case`, `test_startup_reports_each_stored_template_holding_keys_that_differ_only_in_case`); `services/inventory/tests/test_template_reserved_field_keys.py` (`test_startup_reports_each_stored_template_holding_a_reserved_key`); `services/execution/tests/test_field_keys_differing_only_in_case_env.py` (`test_a_stored_pair_of_fields_gives_the_variable_the_later_stored_value`, `test_a_stored_pair_with_a_password_field_has_no_variable`, `test_a_recipe_key_beside_a_template_field_gives_the_later_stored_value`, `test_a_key_a_device_template_does_not_define_never_takes_the_fields_variable`, `test_a_recipe_context_gives_the_variable_the_later_fields_default`)

- **INV-TPL-33.** An update of a `dynamic` template that changes its `driver_id` is
  refused with 409 `The driver of a dynamic template cannot be changed while instance
  devices of the template exist; wait for those instances to be torn down, or end the
  reservations that hold them, then edit the template`, and one that changes its
  `hypervisor_id` with 409 `The hypervisor of a dynamic template cannot be changed while
  instance devices of the template exist; wait for those instances to be torn down, or
  end the reservations that hold them, then edit the template`, while any device of the
  template exists (the count INV-TPL-31 makes). A body that names the field with the
  value the row holds is not a change and is not refused; the template editor sends both
  on every save. With both changed the answer is the driver's text. The refusal comes
  after INV-TPL-16's checks and the 422s of INV-TPL-5 and INV-TPL-32, and before
  INV-TPL-31's; a driver or hypervisor id that does not exist is a change, so with an
  instance it answers this 409 rather than INV-TPL-14's 422. The refused update changes
  nothing, other fields of the same body included. A template import that updates the
  template through the same update rejects the row with the same words as its reason,
  and a row that names the stored driver and hypervisor (an exported file re-imported)
  is not a change. With no instance device, and on a `device` or `port` template, the
  update is not refused (a device template's hypervisor is INV-TPL-16's 422). The update
  reads the row `FOR UPDATE`, its stored values refreshed, before INV-TPL-16's checks,
  the comparison, and the count, so, as in INV-TPL-31, it counts every instance whose
  create (INV-DYN-1) read the row `FOR SHARE` before it, and a create that reads the row
  after it stores its instance beside the changed template. Why: teardown of an
  instance loads the template's current recipe driver (`dynamic-resources.md`,
  DYN-DESTROY-4; execution's ledger row keeps no driver) and acts on the hypervisor the
  ledger row names (DYN-LEDGER-9), which INV-HYP-7 protects only while a template
  references it. Issues #1988 and #1989. A live ledger row of execution (`CREATING` or
  `ACTIVE`) can exist with no instance device (a create in flight, a row a failed create
  or teardown left live, a row whose device an admin deleted), so when that count is 0
  the change asks execution for the template's live rows (`dynamic-resources.md`,
  DYN-HOLD-2; issue #2004): one or more answers 409 `The driver of a dynamic template
  cannot be changed while execution still tracks an instance of the template (one being
  created, or one whose teardown has not finished); wait for it to be torn down, then
  edit the template`, or for a hypervisor change `The hypervisor of a dynamic template
  cannot be changed while execution still tracks an instance of the template (one being
  created, or one whose teardown has not finished); wait for it to be torn down, then
  edit the template` (the driver's when both change), and an answer it cannot use, or
  none, 503 `The execution service could not say whether a dynamic instance still
  depends on this; nothing was changed. Try again once the execution service answers`;
  either refusal changes nothing. The two checks compose in this order: the device
  count first, whose 409 answers with no call, then the ask. No call is made for a
  `device` or `port` template, a value equal to the stored one, or a body naming neither
  field. The row lock is held across the ask until the update commits, and every lock
  wait of the transaction (the lock itself, the UPDATE's foreign key checks) is bounded
  by a `lock_timeout` of 1 s (`ADMIN_LOCK_TIMEOUT_MS`), past which the update answers
  409 `Another change to this template or hypervisor is in progress; nothing was
  changed. Try again`. A change that commits between a create's first read of the
  template and its row insert meets no row; the create's hold read (INV-DYN-12) after
  its insert sees it and stops before any recipe step. A template import rejects the
  row with the same words. What the rule does not hold: the template's sections, and a
  driver package's file replaced in place (INV-DRV-12). \
  Enforced in: `services/inventory/app/services/template_service.py` (`update_template`, `_lock_template_row`, `_refuse_recipe_change_with_instances`, `_instance_device_count`, `DRIVER_IN_USE_DETAIL`, `HYPERVISOR_IN_USE_DETAIL`); `services/inventory/app/services/live_ledger.py` (`refuse_while_live_rows`, `live_rows`, `set_lock_timeout`, `refuse_lock_timeout`, `DRIVER_LIVE_ROWS_DETAIL`, `HYPERVISOR_LIVE_ROWS_DETAIL`, `ROW_BUSY_DETAIL`); `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `_read_instance`); `services/inventory/app/services/bulk_service.py` (`_import_template_row`) \
  Pinned by: `services/inventory/tests/test_dynamic_template_recipe_held_by_instances.py` (`test_a_recipe_change_is_refused_exactly_while_an_instance_of_the_template_exists`, `test_the_change_is_allowed_once_the_instances_are_torn_down`, `test_the_hypervisor_of_a_template_with_an_instance_cannot_be_deleted`, `test_the_refusals_come_after_the_body_checks_and_before_the_password_rule`, `test_a_template_import_row_that_moves_the_recipe_is_rejected`, `test_the_refusal_texts_are_the_ones_the_service_raises`); `services/inventory/tests/test_dynamic_template_instance_lock_live_pg.py` (`test_an_open_instance_create_makes_a_recipe_change_wait_and_then_refuse_it`, `test_an_open_recipe_change_makes_the_instance_create_wait_and_commits_first`, `test_a_recipe_change_that_waited_judges_the_value_stored_while_it_waited`); `services/inventory/tests/test_live_ledger_rows.py` (`test_the_texts_are_the_ones_the_specification_states`, `test_a_recipe_change_is_refused_while_execution_counts_a_live_row`, `test_a_recipe_change_goes_through_when_execution_counts_no_live_row`, `test_a_recipe_change_fails_closed_when_execution_cannot_answer`, `test_a_write_that_changes_no_recipe_makes_no_call`, `test_an_instance_device_answers_first_with_no_call`, `test_a_template_import_row_that_changes_the_driver_is_rejected`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it`, `test_an_open_hold_read_makes_the_write_wait_then_count_the_row`, `test_a_second_write_on_a_held_row_answers_busy_while_the_first_asks`); `tests/integration/test_dynamic_resources.py` (`test_a_live_instance_holds_its_templates_driver_and_hypervisor`, `test_a_live_row_with_no_device_holds_its_templates_recipe`)
- **INV-TPL-34.** A stored template names its fields when its `sections` is a list of at
  least one object, each with a list of `fields`, each an object with a non-empty text
  `key` (`herd_common.field_masking.sections_name_their_fields`; a field's type and a
  section's name are not part of it). INV-TPL-4 and INV-TPL-5 let no request store
  anything else, but the column takes any JSON value. Such a row stays readable and
  repairable. An admin read and the internal read answer its `sections` as stored when
  it is a list of objects and as `[]` when it is null or anything else, and the read of
  a non-admin who may see the template (INV-TPL-25) answers `[]`, each with 200, in the
  list and by id; a read changes nothing stored. The Templates page counts no field for
  a section without `fields`. `PUT /templates/{id}` with `sections`, or a template
  import row with them, replaces the value on every template type, while devices, ports,
  or instance devices of the template exist too, when the new sections define what
  INV-TPL-35 asks for: every key it holds is an added one for INV-TPL-5 and INV-TPL-32
  unless a well-formed field of the stored value holds it or a row of the template
  stores it (INV-TPL-35), and INV-TPL-31 counts only the stored password fields that are
  well formed. An update without `sections` leaves the value as it is. From the save on,
  rows of the template are answered by the new sections (INV-RED-4). Until then a device
  or port write validates against a template that defines no field (INV-FIELD-1): stored
  values sent back are kept and another key is refused. When the inventory service
  starts it logs one WARNING for each such template, naming its id (INV-TPL-5's report). \
  Enforced in: `services/common/herd_common/field_masking.py` (`sections_name_their_fields`, `password_keys_not_kept`); `services/inventory/app/services/field_redaction.py` (`answerable_sections`, `redact_template_sections`); `services/inventory/app/routers/templates.py` (`_template_to_response`); `services/inventory/app/services/template_service.py` (`stored_field_keys`, `report_stored_field_keys`); `services/inventory/app/services/inventory_service.py` (`validate_field_data`); `frontend/src/pages/TemplatesPage.tsx` (`fieldCount`) \
  Pinned by: `services/common/tests/test_field_masking.py` (`test_sections_that_do_not_name_their_fields_are_the_third_answer`, `test_sections_that_name_their_fields_are_answered_with_a_set`, `test_stored_sections_that_name_no_field_hold_no_password_key_to_keep`); `services/inventory/tests/test_unnamed_template_fields.py` (`test_every_role_opens_a_template_that_does_not_name_its_fields`, `test_an_admin_repairs_the_template_by_saving_its_sections`, `test_a_template_edit_without_sections_leaves_the_rows_withheld`, `test_a_template_import_repairs_it_too`, `test_an_admin_saves_a_row_of_such_a_template`, `test_an_instance_created_on_such_a_template_is_answered_withheld_to_a_user`); `services/inventory/tests/test_unnamed_template_fields_live_pg.py` (`test_each_role_opens_the_template_and_an_admin_repairs_it`); `services/inventory/tests/test_template_default_redaction.py` (`test_redact_template_sections_answers_no_section_of_a_template_that_does_not_name_its_fields`); `services/inventory/tests/test_template_reserved_field_keys.py` (`test_a_malformed_stored_template_is_skipped_and_the_check_goes_on`); `frontend/src/test/pages/TemplatesPage.test.tsx` (`counts no field for a stored section without fields, and lists every template`)
- **INV-TPL-35.** A template whose stored sections do not name its fields (INV-TPL-34)
  takes only new sections that define every field its devices and ports store. An
  update with `sections` of such a template, of any type, reads the keys of
  `field_data` of every device and port of the template, and answers 409 `The devices
  and ports of this template store fields that the new sections do not define; define
  each one, with the type password for a password, then save the template again.
  Missing: <keys>` while one of them is not defined, naming the missing keys, sorted,
  and never a value (a key ending in a newline quoted with `repr`, as in INV-TPL-5). A
  key counts when at least one row stores a value under it: null and an empty text,
  list, or object are no value, `0` and `false` are. Only the keys of `field_data`
  itself count, not those of an object stored under one. A key is defined when a field
  of the new sections has that key, in the same or another case
  (`herd_common.field_masking.any_case_match`), whatever the field's type. A key
  outside a field key's character set (INV-TPL-5) can belong to no field, only to what
  a recipe returned (INV-DYN-3), and is not asked for. A key a row stores, with or
  without a value, is not an added key for INV-TPL-5 and INV-TPL-32, so neither rule refuses
  sections that list every stored key a field may have. The check comes after
  INV-TPL-5's and INV-TPL-32's 422s and the 409s of INV-TPL-33 and INV-TPL-31; the
  refused update changes nothing, other fields of the same body included, and a
  template import rejects the row with the same words. With no device and no port of
  the template there is no key to define. An update of a template that names its
  fields, or one without `sections`, does not read the rows. The rows are read 500 at
  a time and only their keys are kept. \
  Enforced in: `services/inventory/app/services/template_service.py` (`update_template`, `_row_field_keys`, `_refuse_undefined_row_fields`, `_refuse_added_field_keys`, `UNDEFINED_ROW_FIELDS_DETAIL_PREFIX`, `ROW_FIELD_KEYS_BATCH`); `services/inventory/app/services/bulk_service.py` (`_import_template_row`) \
  Pinned by: `services/inventory/tests/test_unnamed_template_fields.py` (`test_the_missing_fields_text_is_the_one_the_service_raises`, `test_a_save_must_define_every_field_the_templates_rows_store`, `test_a_stored_password_field_left_out_beside_an_instance_answers_the_password_refusal`, `test_a_stored_key_is_defined_by_its_spelling_in_another_case`, `test_a_key_counts_when_a_row_stores_a_value_under_it`, `test_the_keys_of_every_row_of_the_template_count_and_no_other_templates`, `test_a_template_with_no_row_is_saved_with_any_sections`, `test_a_save_that_lists_every_stored_key_is_accepted`, `test_a_missing_key_that_ends_in_a_newline_is_named_quoted`, `test_a_key_no_template_can_define_is_not_asked_for`, `test_a_template_import_row_that_leaves_a_stored_field_out_is_rejected`, `test_an_edit_of_a_template_that_names_its_fields_never_reads_its_rows`, `test_an_update_without_sections_never_reads_the_rows`); `services/inventory/tests/test_unnamed_template_fields_live_pg.py` (`test_a_save_must_define_every_field_the_rows_store`, `test_a_stored_value_holding_an_escaped_nul_does_not_stop_the_save`); `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`shows which stored fields the sections of a template opened without any still miss, and keeps the form`)
- **INV-TPL-36.** A `dynamic` template may name the port template its instances' ports are
  made from, as `port_template_id` (issue #2653, ADR 0021); null, the default and the value
  of every template stored before migration 0031, means "Network card" (INV-TPL-37). On
  create and on update an id no template has answers 422 `Port template does not exist`, an
  id of a template of another type 422 `port_template_id must name a port template`, and any
  id on a `device` or `port` template 422 `port_template_id is only valid on dynamic
  templates`; nothing is changed. An update may name another one or clear it at any time,
  while instances exist too: the ports there are keep the template they were made from, and
  the next instance's are made from the new one. The write holds the port template's row, so
  one that another request deletes first is answered as one that does not exist, and a
  delete that comes after waits and is refused (INV-TPL-19). Every template answer carries
  the field, for the readers of the template. \
  Enforced in: `services/inventory/app/schemas/template.py` (`validate_sections`, `PORT_TEMPLATE_ON_DYNAMIC_ONLY_MESSAGE`); `services/inventory/app/services/template_service.py` (`create_template`, `_judge_merged_references`); `services/inventory/app/services/network_card.py` (`validate_port_template`, `port_template_for`); `services/inventory/app/routers/templates.py` (`_template_to_response`) \
  Pinned by: `services/inventory/tests/test_machine_ports.py` (`test_the_ports_are_made_from_the_port_template_the_template_names`, `test_an_update_names_another_port_template_and_clears_it`, `test_only_a_port_template_can_be_named`, `test_only_a_dynamic_template_names_a_port_template`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_a_port_templates_delete_beside_a_template_that_names_it`, `test_a_naming_waits_for_an_open_delete_of_the_port_template`)
- **INV-TPL-37.** Inventory stores the port template "Network card" at every startup when it
  is not there (issue #2653), so that an instance's ports need nothing set up first. It has
  a fixed id, no fields, and a null `created_by`, and it is known by the id alone: renamed
  or edited, which an admin may do as with any port template, it stays the one, and no
  second one is stored. A name another template has is left to it, and the next free one of
  `Network card (2)`, `Network card (3)`, and so on is taken. Of services that start at the
  same moment one stores it. It cannot be deleted: 409 `Cannot delete template: the network
  cards of dynamic instances are made from it when their template names no other`. Were its
  row gone all the same, an instance with ports whose template names no other answers 503
  `The port template for network cards is not stored; restart the inventory service, which
  stores it at startup`, and stores nothing. \
  Enforced in: `services/inventory/app/services/network_card.py` (`ensure_network_card_template`, `port_template_for`, `NETWORK_CARD_TEMPLATE_ID`); `services/inventory/app/services/template_service.py` (`delete_template`); `services/inventory/app/main.py` (`lifespan`) \
  Pinned by: `services/inventory/tests/test_machine_ports.py` (`test_network_card_is_an_ordinary_port_template_that_stays`, `test_startup_leaves_a_taken_name_to_its_template`, `test_a_card_with_no_port_template_stored_is_asked_for_again`, `test_an_error_at_startup_that_is_no_taken_name_is_not_swallowed`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_services_that_start_together_store_one_network_card`)

**Out of scope.** The AI identity suggestion in the editor (`ai-features.md`). What a
dynamic template does at booking time (`dynamic-resources.md`).

### 8.3 Devices

**What it does.** An admin adds a device by choosing a device template and filling in
its fields; the device then appears in the inventory list, can be edited, copied, and
deleted, and can be booked.

**Surfaces.** User interface `frontend/src/pages/admin/AddDevicePage.tsx` (create),
`frontend/src/pages/DevicePage.tsx` (detail, edit, delete), and the inventory list
(section 8.6); routes `POST /devices`, `GET /devices/{id}`, `PUT /devices/{id}`,
`DELETE /devices/{id}`. Status writes are section 4.

**Rules.**

- **INV-DEV-1.** A device name is 1 to 255 characters and unique; a duplicate answers
  409 `Device with name '<name>' already exists` on create and on rename. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceCreate`, `DEVICE_NAME_MAX_LENGTH`); `services/inventory/app/services/inventory_service.py` (`create_device`, `update_device`, `_device_write_refused`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_create_device_duplicate_name`, `test_update_device_duplicate_name`); `services/inventory/tests/test_schema_bounds.py` (`test_device_create_name_empty_rejected`, `test_device_create_name_over_cap_rejected`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_device_create_whose_name_is_taken_is_a_name_clash`); `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_of_two_creates_of_one_name_exactly_one_stores_its_device`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`)
- **INV-DEV-2.** `POST /devices` accepts only a template of type `device`: an unknown
  template answers 422 `Template not found`, a port or dynamic template 422. A device
  another request deleted between the create's commit and its read-back
  (`db_refusal.read_committed`) answers 404 `Device not found`, never a 500 (issue
  #1829, a decision: the unknown device's own refusal). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_device`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_create_device_invalid_template`, `test_create_device_with_port_template_fails`); `services/inventory/tests/test_devices_internal.py` (`test_admin_create_device_rejects_dynamic_template_422`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_between_the_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_between_the_create_commit_and_its_read_back_answers_404`)
- **INV-DEV-3.** A device cannot be created from a template whose vendor or model is
  `unknown`; the 422 names the template and asks for vendor and model. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_device`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_create_device_blocked_when_template_vendor_unknown`, `test_create_device_succeeds_when_template_identity_known`)
- **INV-DEV-4.** A new device joins the `No Pool` device group, when that group exists.
  The device and its membership are stored in one transaction, both or neither, whoever
  creates the device (`POST /devices`, an import row, the internal dynamic instance
  create): `_store_new_device` is the one place a device is stored (issue #2599). When the
  membership cannot be written, or anything else fails before the commit is done, the
  create fails (a 500, an import row's `reject`) and no device is stored; of a request
  that is cut off, both are stored or neither. One case is open: a connection lost while
  the commit itself is under way fails the create, and the database may have finished that
  commit, of both rows. The membership is one statement that finds the group by its name,
  holds its row `FOR KEY SHARE`, and inserts, so an edit of the group's description under
  way holds up no create. A group that is missing, or that another
  request deletes or renames before that statement or while it waits for such a change to
  end, gives the device no membership and is no error (a group deleted and made again in
  the change it waits for included); neither is a membership that is there already. A
  delete or a rename of the group after the statement waits for the create, and the delete
  then removes the membership and leaves the device. After the commit the create reads its
  device back (`db_refusal.read_committed`): a device another request deleted since then
  answers 404 `Device not found`, never a 500 (issue #1829), and a read-back that fails
  answers the device as the create stored it, a 201 or a `create` row, with a warning that
  names the error's class only, since the device is stored. A create writes no port and no
  outbox row, and calls no other service. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`_store_new_device`, `_read_back_created_device`, `create_device`, `_insert_dynamic_device`); `services/inventory/app/services/device_group_service.py` (`add_device_to_no_pool`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_new_device_auto_assigned_to_no_pool`); `services/inventory/tests/test_device_group_service_unit.py` (`test_add_device_to_no_pool_success`, `test_add_device_to_no_pool_commits_nothing`, `test_add_device_to_no_pool_no_group`, `test_add_device_to_no_pool_duplicate`); `services/inventory/tests/test_device_stored_with_its_group.py` (`test_a_create_whose_membership_is_refused_stores_no_device`, `test_the_one_place_a_device_is_stored_rolls_back_before_it_raises`, `test_a_failed_read_back_is_answered_with_the_device_as_stored`, `test_a_create_cut_off_at_its_read_back_stays_cut_off`, `test_a_create_is_one_transaction_of_five_statements`); `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_a_membership_that_cannot_be_written_leaves_no_device`, `test_a_commit_that_is_refused_leaves_no_device`, `test_a_read_back_that_fails_after_the_commit_is_not_a_failed_create`, `test_the_answer_without_a_read_back_is_the_one_with_it`, `test_a_group_changed_before_the_membership_never_fails_the_create`, `test_a_create_waits_for_a_change_of_the_group_under_way`, `test_a_create_does_not_wait_for_an_edit_that_keeps_the_groups_name`, `test_a_group_delete_after_the_membership_waits_for_the_create`, `test_a_create_that_fails_gives_its_name_to_the_one_that_waits`, `test_a_create_cut_off_at_any_step_leaves_both_or_neither`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_once_it_is_stored_in_its_group_answers_404`, `test_a_device_create_joins_no_pool_and_answers_the_stored_row`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_before_its_create_commits_or_after_it`)
- **INV-DEV-5.** Create records the caller's id and `username` claim as `created_by`
  and `created_by_name`, and leaves `modified_by` and `modified_by_name` null. \
  Enforced in: `services/inventory/app/routers/devices.py` (`create_new_device`); `services/inventory/app/services/inventory_service.py` (`create_device`) \
  Pinned by: `services/inventory/tests/test_device_audit.py` (`test_create_device_records_created_by_and_name`, `test_device_create_and_update_stamp_each_actor_through_the_api`, `test_bulk_import_stamps_the_importing_user`)
- **INV-DEV-6.** A device's topology type is `PHYSICAL` or `CLOUD`, set on create, and
  the list filters on it. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceCreate`); `services/inventory/app/services/inventory_service.py` (`list_devices`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_filter_by_topology_type`)
- **INV-DEV-7.** A device's driver (id, name, SHA256, file name, connection type) is its
  template's driver, and its exclusive flag is its template's; none is stored on the
  device. \
  Enforced in: `services/inventory/app/routers/devices.py` (`_device_to_response`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_device_response_includes_driver_info`); `services/inventory/tests/test_devices.py` (`test_device_response_carries_driver_sha256_and_filename`, `test_device_response_includes_exclusive`); `services/inventory/tests/test_devices_internal_batch.py` (`test_batch_returns_identity_and_connection_type`)
- **INV-DEV-8.** `PUT /devices/{id}` changes only the fields the body names (name,
  topology type, status, `field_data`, poll interval); an unknown id answers 404, and
  so does a device another request deleted after the update read it: the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back after the commit (`db_refusal.read_committed`) finds none (issue #1829), as a port update answers (INV-PORT-7). A `field_data` the template refuses is judged first and answers its own 422. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceUpdate`); `services/inventory/app/services/inventory_service.py` (`update_device`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_update_device`, `test_update_device_not_found`, `test_update_device_name_to_same_name`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`, `test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`, `test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device`)
- **INV-DEV-9.** An update that names `field_data` replaces the whole object after
  validating it against the device's template (INV-FIELD-1 to INV-FIELD-7). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`update_device`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_update_device_field_data`, `test_update_device_invalid_field_data`)
- **INV-DEV-10.** An update records the caller's id and username as `modified_by` and
  `modified_by_name`, and an update that changes a stored value advances `updated_at`. \
  Enforced in: `services/inventory/app/routers/devices.py` (`update_device_by_id`); `services/inventory/app/models/device.py` (`Device`) \
  Pinned by: `services/inventory/tests/test_device_audit.py` (`test_update_device_records_modified_by_and_name`, `test_device_create_and_update_stamp_each_actor_through_the_api`, `test_bulk_import_stamps_the_importing_user`)
- **INV-DEV-11.** An update that sends an explicit null for `name`, `topology_type`,
  `status`, or `field_data` (NOT NULL columns) answers 422 `<field> cannot be null; omit
  the field to leave it unchanged`; an omitted field is left unchanged, and a null
  `poll_interval_seconds` still clears the override. On the insert of a create and at the
  commit of an update alike, only a unique violation answers 409 `Device with name
  '<name>' already exists`; any other integrity error (a template deleted after the create read it, a
  NOT NULL, a CHECK, or one a trigger raises) answers 409 `Device violates a database
  constraint`, naming no constraint and no statement. The refusal is classified by its
  SQLSTATE, or SQLite's extended error code, never by its text, and the log line
  names the SQLSTATE only. An error of the create's later steps, its group membership and
  its commit, is not the device's refusal: it fails the create as INV-DEV-4 says. \
  Enforced in: `services/inventory/app/schemas/device.py` (`DeviceUpdate`); `services/inventory/app/services/inventory_service.py` (`create_device`, `_store_new_device`, `update_device`, `_device_write_refused`, `DEVICE_CONSTRAINT_DETAIL`); `services/inventory/app/services/db_refusal.py` (`sqlstate_of`, `UNIQUE_VIOLATION`, `SQLITE_SQLSTATES`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`, `UNIQUE_VIOLATION`, `SQLITE_SQLSTATES`) \
  Pinned by: `services/inventory/tests/test_schema_bounds.py` (`test_device_update_explicit_null_on_not_null_column_rejected_by_name`, `test_device_update_explicit_null_poll_interval_still_clears_the_override`); `services/inventory/tests/test_inventory_service_unit.py` (`test_update_device_duplicate_name`, `test_update_device_non_unique_integrity_error_is_not_a_name_clash`, `test_create_device_unique_violation_is_a_taken_name`, `test_create_device_other_integrity_error_is_not_a_name_clash`, `test_update_device_unique_violation_is_a_taken_name`, `test_update_device_other_integrity_error_is_not_a_name_clash`); `services/inventory/tests/test_db_refusal.py` (`test_an_asyncpg_sqlstate_is_read_as_given`, `test_a_sqlite_error_name_maps_to_its_sqlstate`, `test_a_real_sqlite_unique_violation_reads_23505`, `test_text_alone_names_no_class`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_device_create_refused_for_anything_but_its_name_is_not_a_name_clash`, `test_a_template_deleted_before_a_device_insert_is_not_a_name_clash`); `services/inventory/tests/test_bulk.py` (`test_put_device_explicit_null_status_is_422_naming_the_field`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_template_deleted_after_the_device_create_read_it_answers_409`)
- **INV-DEV-12.** Deleting a device removes its ports and its group memberships with it. \
  Enforced in: `services/inventory/app/models/device.py` (`Device`); `services/inventory/app/models/device_group.py` (`DeviceGroupDevice`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_delete_device_cascades_ports`); `services/inventory/tests/test_device_groups.py` (`test_delete_device_cascades_from_group`); `services/inventory/tests/test_storage_constraints.py` (`test_delete_device_cascades_device_group_device`)
- **INV-DEV-13.** The device page shows each of the device's field values by the rule
  of INV-PORT-11, the one its ports section follows, for every role: a value under a
  `password` field, a field whose type is missing or not `string`, `number`,
  `boolean`, or `dropdown`, or a key defined twice where either definition counts as
  `password` shows as `********`, an empty or null value as `-`, a stored boolean under
  a `boolean` field as `Yes` or `No`, and any other value as stored, whatever the
  field's type (`"false"`, `"0"`, and `0` under a `boolean` field show as `false`,
  `0`, and `0`), an object or a list as its JSON text (issue #1828). Its delete shows
  the refusal in words; a `device_cabled` refusal stays on the page with the
  connection count and a link to Connections. \
  Enforced in: `frontend/src/pages/DevicePage.tsx` (`handleDelete`, `DevicePage`, `UntypedFieldValues`); `frontend/src/lib/untypedFieldKeys.ts` (`fieldValueText`, `definedFieldTypes`); `frontend/src/api/inventory.ts` (`deleteDeviceErrorMessage`, `deviceCabledCount`) \
  Pinned by: `frontend/src/test/pages/DevicePage.test.tsx` (`renders device details with template fields and masks passwords`, `toasts a readable message when delete is blocked by an active reservation (409)`, `keeps the cabled refusal on the page with the count and a link to Connections (issue #940)`); `frontend/src/test/pages/DevicePageFieldValues.test.tsx` (`a %s sees one rule on both sections, whatever the answer holds (%s)`)
- **INV-DEV-14.** The delete refusal text names member and transit holders separately
  and reports the true connection total, not the capped id sample. Up to three
  transit holders are each named by purpose and owner, either one alone when the other is
  blank, and by the first 8 characters of the id only when the server sent neither
  (issue #2153); past three, `and N more` gives the count of the rest. \
  Enforced in: `frontend/src/api/inventory.ts` (`deleteDeviceErrorMessage`, `transitHolderLabel`, `transitHoldersText`); `frontend/src/lib/connectionSharing.ts` (`reservationLabel`, `sentReservationName`) \
  Pinned by: `frontend/src/test/api/deleteDeviceErrorMessage.test.ts` (`names a single transit-only reservation`, `names the transit holder %j by purpose and owner`, `falls back to the short id when the names are %j`, `names up to three of the transit holders %j, then counts the rest`, `gives the short id of each of several holders the server did not name`, `mentions both causes when the device is a member and a transit hop`, `reports the true total, not the capped id sample`)
- **INV-DEV-15.** Edit copies the device as it stands at that moment into the form, and
  the device page's Save sends only the fields the admin changed since then (name,
  topology type, status, or the whole `field_data` object); a status the admin did not
  touch is never sent, and a save with no change sends nothing (issue #1020), except on
  a device whose answer Edit copied and whose current answer both carry
  `field_data_withheld` true, where Save always sends `field_data` (INV-DEV-20). \
  Enforced in: `frontend/src/lib/deviceEdit.ts` (`deviceEditPayload`); `frontend/src/pages/DevicePage.tsx` (`DevicePage`) \
  Pinned by: `frontend/src/test/pages/DevicePage.test.tsx` (`a rename does not write back a status that changed server-side after the page loaded`, `Edit starts from the current device, not the copy taken when the page opened`, `saving with nothing changed sends no request and leaves edit mode`); `frontend/src/test/lib/deviceEdit.test.ts` (`sends only the changed name, trimmed, and never the status`)
- **INV-DEV-16.** When the device read fails, the device page renders no details, no
  Edit, and no sections: a 404 shows `Device not found`, and any other failure shows
  `Could not load this device.` with the server's reason, Retry, and Back to Inventory.
  When the device's template read fails, the page says `Could not load this device's
  template.` with Retry where the template's fields would be (issue #1320). When a
  refresh of a device already shown fails with anything but a 404, the page stays and
  `Could not refresh this device.` with Retry shows above it; a 404 on refresh shows
  `Device not found`. \
  Enforced in: `frontend/src/pages/DevicePage.tsx` (`DevicePage`) \
  Pinned by: `frontend/src/test/pages/DevicePage.test.tsx` (`renders an error state when the device is not found`); `frontend/src/test/pages/pageLoadFailureForms.test.tsx` (`Retry loads the device`, `a failed template load says so where the device's fields would be`, `DevicePage: a refresh Retry reads Retrying..., is aria-disabled, and keeps focus`, `a refresh that answers 404 shows Device not found, not the stale device`, `keeps the record on screen and says the refresh failed, with Retry`)

- **INV-DEV-17.** On a device whose template is not dynamic, the device page lists each
  stored key the template does not define as a field under `Values with no template
  field`, sorted, its value shown as `********` (an empty or null value as `-`), never
  the stored text, for every role; the edit form lists them with a Remove button each,
  and Save then sends the field data without the removed keys, while the keys left in
  place are sent back unchanged (INV-FIELD-1). A dynamic instance's page lists none
  (INV-RED-4). \
  Enforced in: `frontend/src/pages/DevicePage.tsx` (`UntypedFieldValues`, `DevicePage`); `frontend/src/lib/untypedFieldKeys.ts` (`untypedFieldKeys`, `withoutFieldKey`) \
  Pinned by: `frontend/src/test/pages/DevicePageUntypedFieldKeys.test.tsx` (`lists each untyped key with its value masked like a password field`, `lists nothing for a dynamic template, whose instance keeps a recipe's attributes`, `Remove drops the key from the field data Save sends`, `a Save that changes a typed field sends every untyped key back unchanged`, `names only keys no section defines, sorted, and keeps a key named like an inherited member`, `a %s sees each untyped key masked, whatever the answer holds (%s)`); `tests/e2e/test_device_untyped_field_values_playwright.py` (`test_a_value_left_under_a_renamed_field_is_listed_masked_and_can_be_removed`)
- **INV-DEV-18.** The field inputs of the device page's edit form, Add Device, and Add
  Port follow INV-DEV-13's classification (`definedFieldTypes`): a field whose key any
  definition in the template gives a type that counts as `password` (`password`, a
  missing type, or any type but `string`, `number`, `boolean`, and `dropdown`), and a
  field whose key is not a non-empty string, renders the password input (placeholder
  `password`), or `********` when read-only, so a key defined twice gets it for both
  definitions, its value is never shown in clear, and an admin can still type one;
  every other field renders the input of its own type (issue #1828). \
  Enforced in: `frontend/src/components/devices/DynamicFieldRenderer.tsx` (`DynamicFieldRenderer`); `frontend/src/lib/untypedFieldKeys.ts` (`definedFieldTypes`, `isPasswordType`) \
  Pinned by: `frontend/src/test/components/DynamicFieldRenderer.test.tsx` (`renders both definitions of a key defined as %s as password inputs`, `keeps a key defined twice as text when neither definition is a password`, `renders a field with %s as a password input an admin can type into`, `shows %s read-only as ********, never the stored text`)

- **INV-DEV-19.** A device whose stored `field_data` is nested deeper than 63 levels
  (`JSON_OBJECT_MAX_DEPTH`, the `field_data` object itself being level 1) is answered
  without the top-level keys whose values make it too deep, by every route that answers
  a device: `GET /devices`, `GET /devices/{id}`, `POST /devices/batch` (for an admin and
  for a non-admin who can see it), `GET /devices/{id}/internal`, `POST
  /devices/{id}/status`, `PUT /devices/{id}`, and `POST /devices/internal` (a create,
  and a repost with an existing row's `request_id`, INV-DYN-4). A key is kept exactly
  when the object holding only that key nests at most 63 levels, so a shallow key and a
  key at the bound are answered as stored, in the stored order, and only the keys that
  nest past it are left out (all of them when every key does). Every answer carries
  `field_data_withheld`: true when a key was left out, false for every other device, so
  an answer missing keys is never mistaken for the stored value; a non-admin's answer
  then masks the kept keys as INV-RED-1 says. Every other field of the answer, and
  every other device in a list or a batch, is answered as stored, and the stored value
  is not changed by a read. A non-admin's answer carries the flag true for one other
  cause, a template that does not name its fields (INV-RED-6). Each answer that leaves keys out logs one WARNING per such
  device with `action` `device_field_data_withheld` and `device_id`, naming no key and
  no content, in its message or its extras. Since INV-COL-7 no request stores such a
  value, so only a row stored before issue #1842 can be one; past 255 levels no
  response could serialize it, and every one of those reads, and the update and the
  status write after their commit, answered 500. The admin export
  `GET /devices/export` (INV-BULK-1) is not a device answer and never writes a record
  with keys left out: it leaves such a device out of the file whole, with one warning
  naming it (INV-BULK-29), and writes every other device's `field_data` as stored,
  under INV-BULK-3.
  Execution drives no device answered
  with `field_data_withheld` true (`device-configuration.md` CFG-EXEC-17,
  `provisioning-and-wiring.md` WIRE-DRIVER-9). An admin finds the row in the device
  list (the warning names its id) and removes it with `DELETE /devices/{id}`, or an
  update that names `field_data` replaces the value (INV-DEV-9), which the device
  page's Save sends for such a device (INV-DEV-20). A port's `field_data` is answered
  by the same rule (INV-PORT-12). \
  Enforced in: `services/inventory/app/routers/devices.py` (`_device_to_response`); `services/inventory/app/schemas/device.py` (`DeviceResponse`); `services/common/herd_common/json_depth.py` (`answer_stored_object`, `answerable_object`, `nested_deeper_than`, `JSON_OBJECT_MAX_DEPTH`); `services/inventory/app/services/bulk_service.py` (`exportable_device_records`) \
  Pinned by: `services/inventory/tests/test_field_data_depth.py` (`test_every_device_read_answers_a_row_stored_past_the_bound_with_field_data_withheld`, `test_a_write_to_a_row_stored_past_the_bound_answers_it_withheld_and_never_500`, `test_an_internal_repost_onto_a_row_stored_past_the_bound_answers_it_withheld`, `test_a_row_stored_at_the_bound_is_answered_in_full_with_no_warning`, `test_every_device_answer_says_field_data_withheld_false_for_an_ordinary_row`, `test_the_list_and_the_delete_reach_a_row_stored_past_the_bound`, `test_the_export_leaves_out_a_row_stored_past_the_bound_with_one_warning`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_field_data_at_the_depth_bound_is_stored_and_a_deeper_row_reads_withheld`); `services/common/tests/test_json_depth.py` (`test_an_object_within_the_bound_is_answered_as_the_same_object`, `test_only_the_keys_that_make_the_object_too_deep_are_left_out`, `test_an_object_whose_every_key_is_too_deep_is_answered_empty`, `test_a_stored_value_that_is_not_an_object_is_answered_whole_or_empty`, `test_a_value_far_past_the_recursion_limit_is_answered_without_recursion`)
- **INV-DEV-20.** The device page of a device inventory answered with
  `field_data_withheld` true (INV-DEV-19) shows a notice, role `status`, above the
  device's fields in the detail view and in the edit form, headed `Some stored field
  values are not shown`. An admin's notice says that part of the device's stored field
  data is nested too deeply to show and is left out, that no driver runs against the
  device until its fields are saved again (CFG-EXEC-17), and `Saving this device
  replaces the stored field data with the values this page holds, so the values left out
  are deleted.` A role that cannot edit reads `Some of this device's stored field values
  cannot be shown, so they are left out here. Ask an admin to check the device and its
  template.`: its answer may be withheld for that cause or for INV-RED-6's and does not
  say which, so the notice names no cause and says nothing of drivers. The notice follows the device's current answer, so a refetch that answers
  the flag false removes it, in the edit form too. The edit form's Save sends
  `field_data` whether or not a field changed (the exception to INV-DEV-15) exactly
  when both the answer Edit copied and the device's current answer carry the flag
  true; a save then replaces the stored value (INV-DEV-9) without the keys left out,
  and the device's next answer has `field_data_withheld` false. When either does not,
  Save keeps INV-DEV-15: a refetch during the edit that shows the device repaired puts
  Save back on sending only what changed, and an Edit that copied an answer with the
  flag false keeps INV-DEV-15 even if a later answer carries it. The inventory list
  marks such a device's row `Values withheld` beside its name, and its Duplicate says
  the withheld values were not copied (INV-LIST-20). A flag that is false, missing (an
  inventory from before issue #1842), or any value but `true` shows no notice and no
  marker and leaves INV-DEV-15 as it is. No browser end-to-end test covers this: no
  route stores a `field_data` past the bound (INV-COL-7), so no test can seed such a
  row through the stack. \
  Enforced in: `frontend/src/components/devices/FieldDataWithheldNotice.tsx` (`FieldDataWithheldNotice`); `frontend/src/pages/DevicePage.tsx` (`DevicePage`, `FieldDataWithheldNotice`); `frontend/src/lib/deviceEdit.ts` (`deviceEditPayload`); `frontend/src/pages/InventoryPage.tsx` (`DeviceRow`); `frontend/src/components/devices/ValuesWithheldBadge.tsx` (`ValuesWithheldBadge`) \
  Pinned by: `frontend/src/test/components/FieldDataWithheldNotice.test.tsx` (`tells an admin what is left out, that no driver runs, and what saving does`, `tells a user who cannot save to ask an admin, and names no cause, driver, or save`, `renders nothing when the flag is %s`); `frontend/src/test/pages/DevicePageFieldDataWithheld.test.tsx` (`shows an admin the notice above the fields, in the detail view and the edit form`, `Save with nothing changed sends the field data the page holds, and the notice goes once it is replaced`, `Save after editing sends the edited field data and every answered key, nothing more`, `Save with nothing changed sends a password field's stored value and a key the template does not define, verbatim`, `a refetch during the edit that shows the device repaired removes the notice, and Save with nothing changed sends nothing`, `a refetch during the edit that still answers the flag true keeps the notice, and Save with nothing changed sends the field data`, `an Edit begun after a repair sends nothing for a save with nothing changed, even when a refetch answers the flag true again`, `tells a user who cannot edit to ask an admin, with no Edit and no saving sentence`, `shows a user the notice on a device answered with no field value and a template with no section (INV-RED-6)`, `with the flag %s there is no notice and a save with nothing changed sends nothing`); `frontend/src/test/lib/deviceEdit.test.ts` (`sends the form's field_data when nothing changed`, `sends the edited field_data, and only the other fields that changed`, `sends nothing when nothing changed and nothing is withheld`); `frontend/src/test/pages/InventoryPage.test.tsx` (`marks only the row of a device answered with field_data withheld (INV-DEV-20)`, `with the source's field data withheld %s, copies the answered values and words the toast to match`); `frontend/src/test/lib/deviceCopy.test.ts` (`words outcome %# with the sentence last`)
- **INV-DEV-21.** When the Add Device form's device template list answers successfully
  with no template, the line under the Template select reads `No device templates yet.
  Create one under Templates first.`, Templates a link to `/templates`, and the select
  is described by it; while the list loads, after a failed read (which shows its load
  error instead), and once a device template exists, there is no such line. \
  Enforced in: `frontend/src/components/admin/CreateDeviceForm.tsx` (`CreateDeviceForm`, `noTemplates`); `frontend/src/lib/firstRun.ts` (`NO_DEVICE_TEMPLATES_TEXT`, `NO_DEVICE_TEMPLATES_ID`) \
  Pinned by: `frontend/src/test/components/CreateDeviceForm.test.tsx` (`names what must exist first, links to Templates, and describes the select`, `is absent once a device template exists`, `is absent on a failed read, which shows the load error instead`)

**Out of scope.** Changing a device's template: the update body has no template
field. The configuration section of the device page and the ports section's
config actions (`device-configuration.md`); the health badge
(`operations-and-observability.md`).

### 8.4 Typed custom fields

**What it does.** A device or port records the values its template asks for; inventory
checks every value against the field's type and fills in defaults.

**Surfaces.** Device create and update, port create and update, and the internal
dynamic-instance create.

**Rules.**

- **INV-FIELD-1.** A key the template does not define is refused with 422
  `Unknown fields: <keys>`, except on the internal dynamic-instance create (INV-DYN-3).
  A device or port update may carry such a key only with the value the row already
  stores under it, judged by INV-FIELD-9 (the template changed after the value was
  written), which keeps it; an update that leaves the key out removes it, and any other
  value (another value, another JSON type, the key in another case, a key the row does
  not hold) is the same 422 and writes nothing. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`, `_same_json`, `update_device`); `services/inventory/app/services/port_service.py` (`update_port`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_unknown_field`); `services/inventory/tests/test_devices.py` (`test_create_device_unknown_field`); `services/inventory/tests/test_field_data_untyped_keys.py` (`test_an_update_keeps_an_untyped_key_sent_back_unchanged_and_drops_one_left_out`, `test_an_update_that_changes_or_adds_an_untyped_key_is_refused`)
- **INV-FIELD-2.** A field that is missing, null, or the empty string takes its default
  when it has one. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_default_applied`); `services/inventory/tests/test_devices.py` (`test_create_device_with_default_applied`, `test_default_not_overridden`)
- **INV-FIELD-3.** A required field that is still missing, null, or empty after defaults
  answers 422 `Required field missing: <key>`. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_required_missing`); `services/inventory/tests/test_devices.py` (`test_create_device_missing_required_field`)
- **INV-FIELD-4.** A `string` or `password` value must be a string. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_string_type_check`, `test_validate_field_data_password_type`)
- **INV-FIELD-5.** A `number` value must be an integer or a float, and a boolean is not
  a number. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_number_type_check`, `test_validate_field_data_number_rejects_bool`)
- **INV-FIELD-6.** A `boolean` value must be a boolean, and a `dropdown` value must be
  one of the options. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_boolean_type_check`, `test_validate_field_data_dropdown_invalid_value`)
- **INV-FIELD-7.** An optional field left null or empty is stored as given and skips the
  type check. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`) \
  Pinned by: `services/inventory/tests/test_inventory_service_unit.py` (`test_validate_field_data_empty_value_skipped`); `services/inventory/tests/test_devices.py` (`test_create_device_optional_fields_omitted`)
- **INV-FIELD-8.** The user interface reads a field's value only from the device's or
  port's own `field_data` entry under the field's key, whatever the key is named. A
  field keyed like a member every JavaScript object inherits (`constructor`,
  `toString`, `valueOf`, `hasOwnProperty`, `__proto__`) with no stored value shows `-`
  on the device page and an empty input (or its default, or an unchecked box) in the
  field form used by Add Device, the device page's Edit, and the ports section; a
  stored value shows as itself; and a value entered in the form is sent under that key
  (issue #1772). The browser's cached device or port keeps every stored value, the
  one under `__proto__` included, through any number of refetches that change it and
  through the cache write after a Save, so the field keeps showing it and the device
  page's next Save that changes any field value sends it back (issue #1778). \
  Enforced in: `frontend/src/lib/ownValue.ts` (`ownValue`); `frontend/src/components/devices/DynamicFieldRenderer.tsx` (`DynamicFieldRenderer`); `frontend/src/pages/DevicePage.tsx` (`DevicePage`); `frontend/src/lib/createQueryClient.ts` (`shareUnchangedOwnEntries`, `createQueryClient`) \
  Pinned by: `frontend/src/test/components/DynamicFieldRenderer.test.tsx` (`DynamicFieldRenderer fields keyed like inherited members`); `frontend/src/test/pages/DevicePageInheritedFieldKeys.test.tsx` (`DevicePage fields keyed like inherited members (issue #1772)`, `DevicePage values under keys named like inherited members, across refetches (issue #1778)`); `frontend/src/test/lib/ownValue.test.tsx` (`ownValue`); `frontend/src/test/lib/createQueryClient.test.ts` (`shareUnchangedOwnEntries keeps entries keyed like inherited members`, `no QueryClient escapes createQueryClient`); `frontend/src/test/api/userKeyedQueryResults.test.tsx` (`query results keep user-keyed entries through a refetch (issue #1778)`)
- **INV-FIELD-9.** A value an update sends under a key the template does not define is
  the value the row stores under it (INV-FIELD-1) exactly when it is that value as a
  client sends it back after a JSON round trip (issue #1859): the same JSON type at
  every depth, the same object keys in any order, lists of the same length in the same
  order, equal strings, booleans, and nulls, while `true` is never `1` and `false`
  never `0`. A sent number is the stored number exactly when it is (i) equal to it in
  value, so `8` is `8.0` and `100` is `1e2`; (ii) equal to the IEEE double nearest it;
  or (iii) an integer equal to the text a browser writes for that double. A browser
  reads every JSON number as a double, and `JSON.stringify` writes a whole double below
  1e21 as the shortest digits that read back as that double, padded with zeros: the
  device page sends a stored `8.0` back as `8`, a stored 2**63 - 1 as
  9223372036854776000, and a stored `1152921504606846976.0` as 1152921504606847000.
  Every other number is refused, even one a double cannot tell apart from the stored
  one (9223372036854775999 for a stored 2**63 - 1): a stored 2**53 is its own nearest
  double, which a browser writes 9007199254740992, so 2**53 + 1 is not it. An integer
  no double holds (past about 1.8e308) is only itself, so a browser, which sends null
  for it, cannot keep it. NaN and Infinity cannot be stored through any route
  (INV-COL-3). For each key kept this way the update writes the stored value, not the
  sent spelling, so a save never changes its stored form (`8.0` stays `8.0`). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`, `_same_json`, `_same_number`) \
  Pinned by: `services/inventory/tests/test_field_data_untyped_keys.py` (`test_the_browser_emulation_matches_node`, `test_the_browser_emulation_changes_what_a_browser_changes`, `test_a_kept_value_is_the_same_as_each_form_a_client_sends_back`, `test_numbers_compare_by_value`, `test_any_other_value_is_not_the_same`, `test_a_kept_key_keeps_the_stored_value_not_the_sent_spelling`, `test_a_save_that_sends_whole_floats_back_as_integers_keeps_them_stored`, `test_every_stored_value_sent_back_by_a_browser_is_kept_as_stored`, `test_a_save_that_changes_a_stored_untyped_value_is_still_refused`); `frontend/src/test/pages/DevicePageUntypedFieldKeys.test.tsx` (`a Save from a device whose untyped values hold whole-number floats sends them back in integer form (%s)`); `tests/e2e/test_device_untyped_field_values_playwright.py` (`test_a_save_keeps_a_whole_float_left_under_a_removed_number_field`)

**Out of scope.** Device configuration payloads are validated by
`device-configuration.md`'s rules, not by template fields.

### 8.5 Device visibility and password redaction

**What it does.** A non-admin user sees only the devices in device groups granted to one
of their user groups, and never sees the value of a password field, neither on a device
or port nor as a template field's default. Admins see everything.

**Surfaces.** `GET /devices`, `POST /devices/batch`, `GET /devices/{id}`, the port
reads, `GET /device-groups/device/{id}`, `GET /device-groups/visible-devices`,
`GET /templates`, `GET /templates/{id}`. Other
areas call `check_device_read_visibility` for their own device-scoped reads
(`device-configuration.md`).

**Rules.**

- **INV-VIS-1.** A non-admin's visible devices are the members of every device group
  granted to any user group the auth service reports for them. A user in no user
  group, or whose groups have no grants, sees no device. \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`get_visible_device_ids`); `services/inventory/app/services/device_visibility.py` (`_resolve_visible_device_ids`) \
  Pinned by: `services/inventory/tests/test_device_group_service_unit.py` (`test_get_visible_device_ids_with_permissions`, `test_get_visible_device_ids_empty`, `test_get_visible_device_ids_no_permissions`, `test_visibility_reads_only_the_grants_of_the_named_user_groups`); `tests/integration/test_device_group_visibility.py` (`test_non_admin_visibility_requires_device_group_permission`)
- **INV-VIS-2.** The user groups are read from auth's `GET /groups/user/{id}` with the
  caller's own JWT. A transport error, a non-200 answer, or a 200 whose body is unusable
  fails closed with 503; it never falls back to showing every device. The body is read
  through `read_json_body` and is unusable when it is not JSON, is not a list, or holds
  an item that is not an object with an `id` that is a UUID string; that 503's detail is
  `auth service answered an unusable body when fetching user groups` (issue #1992). A
  log line names auth's status code or the body's fixed reason (`not_json`, `too_deep`,
  `wrong_type`, `wrong_field`), never anything auth sent. \
  Enforced in: `services/inventory/app/services/auth_groups.py` (`fetch_user_group_ids`, `_group_id`, `_unusable_body`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_fetch_user_group_ids_raises_on_auth_service_5xx`, `test_fetch_user_group_ids_raises_on_connection_error`, `test_fetch_user_group_ids_unusable_200_is_503_logged_by_reason`, `test_auth_group_reads_log_a_non_200_without_auths_body`, `test_device_list_for_a_non_admin_answers_503_when_auth_answers_an_unusable_200`); `services/inventory/tests/test_devices.py` (`test_device_list_fails_closed_on_auth_outage`)
- **INV-VIS-3.** A visibility lookup, or a user-group name lookup that has user groups
  to name, without an Authorization header to forward answers 500. A name lookup with
  no user group to name answers no names and asks auth nothing, so it needs no header. \
  Enforced in: `services/inventory/app/services/auth_groups.py` (`fetch_user_group_ids`, `fetch_user_group_names`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_fetch_user_group_ids_missing_authorization_raises_500`); `services/inventory/tests/test_refusal_wording.py` (`test_a_visibility_lookup_without_an_authorization_header_answers_500`, `test_a_group_name_lookup_without_an_authorization_header_answers_500`, `test_a_group_name_lookup_with_no_user_group_to_name_needs_no_header`)
- **INV-VIS-4.** `GET /devices` for a non-admin returns only visible devices and forces
  `dut_only` on, so a granted non-Management device is not listed, nor is an instance
  device their own reservation holds (INV-VIS-9). The name of a hidden
  device cabled to a visible device under test (INV-LIST-3) reaches them with the cable,
  not from here (`topology.md`, TOPO-CONN-15). \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_non_admin_forced_dut_only`); `services/inventory/tests/test_dynamic_visibility.py` (`test_who_may_read_the_page_of_each_device_of_a_reservation`, `test_the_owners_listing_leaves_out_the_instance_device_the_batch_read_names`); `tests/integration/test_device_group_visibility.py` (`test_non_admin_sees_only_dut_devices_in_granted_group`)
- **INV-VIS-5.** `GET /devices` from a non-admin whose token subject is not a UUID
  answers 401 `invalid token subject`. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices`) \
  Pinned by: `services/inventory/tests/test_router_edge_cases.py` (`test_list_devices_malformed_token_subject_401`)
- **INV-VIS-6.** A device-scoped read by a non-admin answers a hidden device with the
  same 404 status and detail the route gives an unknown id, and a visibility lookup
  failure with 503. `GET /devices/{id}` and the port reads do this inline;
  `GET /device-groups/device/{id}` and other areas' device reads go through
  `check_device_read_visibility`. \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`check_device_read_visibility`); `services/inventory/app/routers/devices.py` (`get_device_by_id`) \
  Pinned by: `services/inventory/tests/test_device_read_visibility_gate.py` (`test_hidden_device_404_matches_unknown_id_404`, `test_visibility_unavailable_fails_closed_503`, `test_non_admin_inside_groups_sees_same_body_as_admin`); `services/inventory/tests/test_devices.py` (`test_get_device_non_admin_denied_when_not_visible`, `test_single_device_read_fails_closed_on_auth_outage`); `services/inventory/tests/test_refusal_wording.py` (`test_a_hidden_row_answers_the_body_of_an_unknown_one`)
- **INV-VIS-7.** Admins are never filtered and never trigger a visibility lookup; a
  non-admin whose token subject is not a UUID gets the route's not-found 404 on a
  single-device read, a device's port list, and a single-port read. \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`check_device_read_visibility`); `services/inventory/app/routers/devices.py` (`get_device_by_id`); `services/inventory/app/routers/ports.py` (`get_device_ports`, `get_port_by_id`) \
  Pinned by: `services/inventory/tests/test_device_read_visibility_gate.py` (`test_admin_never_consults_visibility`); `services/inventory/tests/test_router_edge_cases.py` (`test_get_device_malformed_token_subject_404`); `services/inventory/tests/test_refusal_wording.py` (`test_a_token_subject_that_is_not_a_uuid_reads_as_unknown`)
- **INV-VIS-8.** `GET /device-groups/visible-devices` answers only for the caller's own
  `user_id` unless the caller is an admin; another user's id answers 403
  `Cannot query visible devices for another user`. An auth failure answers 503. \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`_authorize_subject`, `get_visible_devices_endpoint`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_visible_devices_foreign_user_forbidden_for_user_role`, `test_visible_devices_self_lookup_allowed_for_user_role`, `test_visible_devices_admin_foreign_user_allowed`, `test_visible_devices_superadmin_foreign_user_allowed`, `test_visible_devices_endpoint_returns_503_when_auth_service_down`)
- **INV-VIS-9.** A non-admin's visible devices also include each instance device (a
  device carrying `request_id`) that one of their own `PENDING_PROVISION` or `ACTIVE`
  reservations holds, read from reservations' internal `GET /internal/held-devices`
  (`reservations.md`, RES-INTERNAL-8). Physical devices never gain visibility this way.
  Reservations is asked only when an instance device exists outside the caller's group
  visibility; a lookup that cannot be answered (no internal token, transport error,
  non-200, a body that is not an object holding a list of UUID strings) grants nothing and logs `instance_device_grant_unavailable`.
  Every read gated by `_resolve_visible_device_ids`, `GET /device-groups/visible-devices`
  included, carries the grant (issue #1030); the device list then leaves the instance out
  all the same (INV-VIS-4). In the browser the page of the instance is reached from the
  reservation's dialog (`reservations.md`, RES-VIEW-12). \
  Enforced in: `services/inventory/app/services/device_visibility.py` (`_resolve_visible_device_ids`, `_instance_devices_held_by`, `_fetch_held_device_ids`); `services/inventory/app/routers/device_groups.py` (`get_visible_devices_endpoint`) \
  Pinned by: `services/inventory/tests/test_dynamic_visibility.py` (`test_owner_sees_the_instance_device_their_live_reservation_holds`, `test_instance_device_not_held_by_the_caller_stays_hidden`, `test_physical_device_is_never_granted_through_a_reservation`, `test_unanswerable_grant_lookup_grants_nothing_and_logs`, `test_grant_lookup_without_an_internal_token_grants_nothing`, `test_reservations_is_not_asked_when_no_instance_device_is_hidden`, `test_who_may_read_the_page_of_each_device_of_a_reservation`, `test_a_destroyed_instance_has_no_page_for_anyone`); `tests/integration/test_dynamic_resources.py` (`test_non_admin_owner_sees_and_keeps_their_instance_in_a_mixed_edit`); `services/inventory/tests/test_peer_body_reads.py` (`test_an_unusable_held_devices_answer_grants_nothing`)
- **INV-RED-1.** Every non-admin device and port read (list, batch, single device, port
  list, single port) replaces with `********` the value of each stored key treated as
  password-typed (INV-RED-4), keeping the key. Every answer that carries a stored
  `field_data` is built by `_device_to_response` or `_port_to_response`, which mask
  through `redact_row_field_data`; a new route whose response carries `field_data`
  fails `test_field_data_read_guard.py` until it is listed as an admin write, an
  internal-token route, or a non-admin read, each checked against the route (the
  guard's docstring states what each check sees), and a non-admin read must be one
  the masking matrix of `test_field_data_untyped_keys.py` requests. \
  Enforced in: `services/inventory/app/services/field_redaction.py` (`masked_field_keys`, `redact_row_field_data`, `redact_field_data`); `services/inventory/app/routers/devices.py` (`_device_to_response`); `services/inventory/app/routers/ports.py` (`_port_to_response`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_non_admin_get_device_masks_password_fields`, `test_non_admin_list_devices_masks_password_fields`, `test_batch_non_admin_gets_only_visible_with_passwords_redacted`); `services/inventory/tests/test_ports.py` (`test_port_password_field_redacted_for_non_admin`); `services/inventory/tests/test_device_read_visibility_gate.py` (`test_every_non_admin_read_masks_each_devices_own_password_fields`); `services/inventory/tests/test_field_data_read_guard.py` (`test_every_route_that_answers_field_data_is_listed_as_the_kind_it_is`, `test_every_non_admin_field_data_route_is_driven_by_the_matrix`, `test_the_route_check_fails_on_a_new_route_or_a_kind_the_route_is_not`, `test_every_answer_with_field_data_is_built_through_the_masking_rule`, `test_the_scan_fails_on_a_builder_that_skips_the_rule_or_a_route_that_bypasses_it`); `services/inventory/tests/test_field_data_untyped_keys.py` (`test_the_matrix_drives_each_route_it_names`)
- **INV-RED-2.** An empty or null password value is left as it is, so a masked value
  always means a secret is set. \
  Enforced in: `services/inventory/app/services/field_redaction.py` (`redact_field_data`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_non_admin_empty_password_value_not_falsely_masked`)
- **INV-RED-3.** Admin reads and the internal device read return password values, and
  every other stored value, in clear, whatever the row's template holds. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_device_by_id`, `get_device_by_id_internal`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_admin_get_device_returns_password_fields_unmasked`, `test_internal_get_device_returns_password_fields_unmasked`, `test_batch_admin_passwords_not_redacted`); `services/inventory/tests/test_field_data_untyped_keys.py` (`test_admin_and_internal_reads_return_every_stored_value_in_clear`)
- **INV-RED-4.** Redaction reads the row's current template, and a stored value is
  treated as password-typed unless the template defines that exact key as a field of a
  known type that is not `password` (`string`, `number`, `boolean`, `dropdown`): a key
  the template defines as `password`, a key whose field has no type or a type outside
  that set, and a key it does not define at all (a field renamed, re-cased, or removed
  after the value was stored, or a key never in any template), are masked; a key the
  template defines as a known non-password type (a field retyped from `password`
  included) is returned as stored. A row whose device or port template names its fields
  and defines none has every non-empty value masked; one whose template does not name
  its fields is INV-RED-6's. On a dynamic template's instance device a key the template
  does not define is the recipe's returned attribute (INV-DYN-3) and is returned as
  stored, unless it equals a password field's key in another case (`docs/DRIVERS.md`,
  Credentials in returned field_data). A dynamic template's password field cannot be
  removed, renamed, re-cased, or retyped while an instance device of it exists, and the
  update and an instance create are serialized on the template row (INV-TPL-31), so an
  instance row holds a former password field's key only when it was stored before that
  rule, or when the recipe itself returned that key after the field changed (a recipe
  returns a credential only under a key the template declares as `password`,
  `docs/DRIVERS.md`); the read rule for such a row is unchanged. "In another case" is one
  comparison on every surface, `herd_common.field_masking.any_case_match`: two keys are
  the same key in another case when `str.upper` (the form the driver child's environment
  names a key by) gives them one form or `str.casefold` does, so a key spelled with a
  dotless i (U+0131) where `pin` has an i is `pin` in another case (joined by
  `str.upper`), and so is a key spelled with the Kelvin sign (U+212A) where `key` has a
  k (joined by `str.casefold`). The rule is
  `herd_common.field_masking.keys_treated_as_password`, the one execution and the
  assistant's tools also ask. \
  Enforced in: `services/common/herd_common/field_masking.py` (`keys_treated_as_password`, `defined_field_types`, `is_password_type`, `any_case_match`, `NON_PASSWORD_FIELD_TYPES`); `services/inventory/app/services/field_redaction.py` (`masked_field_keys`) \
  Pinned by: `services/inventory/tests/test_device_read_visibility_gate.py` (`test_every_non_admin_read_masks_each_devices_own_password_fields`, `test_masking_follows_the_template_as_it_is_now`, `test_password_field_keys_names_only_password_typed_keys`); `services/inventory/tests/test_field_data_untyped_keys.py` (`test_every_non_admin_read_masks_each_stored_key_the_template_does_not_type`, `test_against_main_every_read_only_adds_masking_and_keeps_typed_fields`, `test_admin_and_internal_reads_return_every_stored_value_in_clear`, `test_a_template_rename_through_the_api_masks_the_value_left_under_the_old_key`, `test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_masked`, `test_a_field_whose_type_is_missing_or_unknown_is_masked_like_a_password`, `test_the_known_non_password_types_are_the_template_schemas_other_types`); `services/common/tests/test_field_masking.py` (`test_every_key_history_on_a_device_or_port_template`, `test_a_field_retyped_from_password_to_text_is_shown_as_text`, `test_on_a_dynamic_template_an_undefined_key_is_kept_as_stored_unless_it_spells_a_password_key`, `test_no_password_field_is_an_empty_set_and_not_the_third_answer`, `test_malformed_sections_and_fields_define_nothing`, `test_a_key_defined_twice_is_password_if_either_definition_is`, `test_a_field_whose_type_is_missing_or_not_a_known_type_counts_as_password`, `test_each_known_non_password_type_is_shown`, `test_the_known_non_password_types`, `test_a_key_defined_twice_keeps_a_definition_with_no_type_as_password`, `test_a_key_that_either_fold_joins_to_a_password_fields_key_is_that_key_in_another_case`, `test_a_key_that_neither_fold_joins_is_another_key`, `test_each_fold_alone_misses_a_key_the_other_joins`, `test_any_case_match_reads_its_keys_once_and_matches_a_key_itself`, `test_folded_key_is_the_environment_variable_form`); `tests/integration/test_field_data_untyped_keys.py` (`test_a_renamed_password_field_keeps_the_stored_value_masked_for_a_non_admin`)
- **INV-RED-5.** A non-admin template read (`GET /templates`, `GET /templates/{id}`)
  replaces the `default` of every `password` field, and of every field whose type is
  missing or outside the known non-password types (INV-RED-4), with `********` when it
  is a non-empty string, because a device created without a value for the field stores
  that default (INV-FIELD-2). An empty or null default and every other field are
  returned as stored, the sections are a copy (the stored template is never changed),
  and a payload with no role counts as a user. Admin, superadmin, create, update, and
  internal template reads return the default in clear; the template export is
  admin-only. \
  Enforced in: `services/inventory/app/services/field_redaction.py` (`redact_template_sections`); `services/common/herd_common/field_masking.py` (`is_password_type`); `services/inventory/app/routers/templates.py` (`_template_to_response`, `get_templates`, `get_template_by_id`) \
  Pinned by: `services/inventory/tests/test_template_default_redaction.py` (`test_non_admin_get_template_masks_password_defaults`, `test_non_admin_list_templates_masks_password_defaults`, `test_template_read_without_a_role_claim_is_masked`, `test_admin_template_reads_return_password_defaults_in_clear`, `test_internal_template_read_returns_password_defaults_in_clear`, `test_non_admin_read_does_not_rewrite_the_stored_default`, `test_redact_template_sections_never_mutates_its_input`, `test_redact_template_sections_masks_only_non_empty_password_defaults`, `test_admin_template_create_and_update_answer_password_defaults_in_clear`, `test_every_template_of_a_non_admin_read_masks_its_own_password_defaults`, `test_redact_template_sections_masks_a_default_whose_field_type_is_missing_or_unknown`)
- **INV-RED-6.** When inventory cannot learn from a row's template which of its fields
  are passwords (the row has no template, or the template does not name its fields,
  INV-TPL-34), every non-admin read of the device or port (the five of INV-RED-1)
  answers `field_data` as `{}` and `field_data_withheld` as true, the withheld shape of
  INV-DEV-19, on every template type; a row that stores no key is answered `{}` with the
  flag false. The one rule answers this case with
  `herd_common.field_masking.FIELDS_UNKNOWN`. A template that names its fields is
  answered by INV-RED-4, one that types no field `password` included. The rows beside
  it in a list or a batch are answered by their own templates. A non-admin has no route
  that writes a device or a port (INV-AUTH-2), so the stored values stay as they are. \
  Enforced in: `services/common/herd_common/field_masking.py` (`keys_treated_as_password`, `sections_name_their_fields`, `FIELDS_UNKNOWN`); `services/inventory/app/services/field_redaction.py` (`masked_field_keys`, `redact_row_field_data`); `services/inventory/app/routers/devices.py` (`_device_to_response`); `services/inventory/app/routers/ports.py` (`_port_to_response`) \
  Pinned by: `services/common/tests/test_field_masking.py` (`test_sections_that_do_not_name_their_fields_are_the_third_answer`, `test_no_password_field_is_an_empty_set_and_not_the_third_answer`, `test_the_third_answer_cannot_be_used_as_a_set`); `services/inventory/tests/test_unnamed_template_fields.py` (`test_the_reads_are_the_guards`, `test_a_user_is_answered_no_field_value_when_the_template_does_not_name_its_fields`, `test_an_admin_reads_every_value_whatever_the_template_holds`, `test_a_row_that_stores_no_value_is_not_answered_withheld`, `test_a_value_nested_too_deep_beside_an_unnamed_template_is_withheld_once`, `test_a_template_with_one_section_and_no_password_field_shows_its_values`, `test_a_template_with_a_password_field_masks_that_field_in_any_case_and_no_other`, `test_a_user_cannot_write_over_values_that_were_withheld`); `services/inventory/tests/test_unnamed_template_fields_live_pg.py` (`test_each_role_is_answered_by_the_rule`, `test_a_template_that_names_its_fields_is_answered_by_them`); `services/inventory/tests/test_field_data_untyped_keys.py` (`test_a_row_with_no_template_is_answered_with_no_value`)

**Out of scope.** Cabling's and reservations' use of visibility (`topology.md`,
`reservations.md`); granting user groups to device groups is section 8.9.

### 8.6 Inventory list page and search

**What it does.** Everyone can browse the device list: search by name, filter by
status, template, and topology type, page through it, and expand a row to see its
ports and what each port is cabled to. The page remembers the filters and the page
size per user. Admins can also copy and bulk-delete devices.

**Surfaces.** User interface `frontend/src/pages/InventoryPage.tsx`,
`frontend/src/lib/inventoryFilters.ts`, the empty-state copy in
`frontend/src/lib/deviceEmptyState.ts`; route `GET /devices` (and the port and cabling
connection reads for an expanded row, and Copy's reads of the source's ports and of
`GET /templates/{id}` for its device and port templates). Import and export controls
and Copy render for admins only. Copy names the new device `Copy of <name>` (cut to
fit, INV-LIST-16) and sends the source's template, topology type, and `field_data`
without the keys its template does not define, or all of it as answered when that
template cannot be read (INV-LIST-20), leaving the status to the default; the Template
filter pages through the device templates instead of stopping at the first 500
(issue #1336).

**Rules.**

- **INV-LIST-1.** `GET /devices` filters by `template_id`, `topology_type`, and
  `status` when given, all combined with AND. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`list_devices`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_filter_by_status`, `test_filter_by_template_id`, `test_combined_filters`)
- **INV-LIST-2.** `search` keeps the devices whose name holds the trimmed text,
  compared without case and with every character taken literally: `%`, `_`, and a
  backslash match only themselves (issue #2291). A text of whitespace alone filters
  nothing. The page's rows and `total` are read with the same filter. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`list_devices`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_search_devices_by_name`, `test_search_devices_no_match`, `test_the_search_is_trimmed_and_every_character_is_literal`); `services/inventory/tests/test_inventory_service_unit.py` (`test_a_literal_search_narrows_within_the_other_filters`)
- **INV-LIST-3.** `dut_only=true` keeps only devices whose template's driver is a
  `Management` package: HERD's one definition of a device under test, which cabling's
  cable list judges by too (`topology.md`, TOPO-CONN-15). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`list_devices`); `services/common/herd_common/connection_types.py` (`DUT_CONNECTION_TYPES`, `connection_type_is_dut`) \
  Pinned by: `services/inventory/tests/test_dut_connection_types.py` (`test_every_connection_type_is_classified`, `test_the_shared_set_is_exactly_the_dut_members`, `test_dut_only_keeps_exactly_the_devices_the_shared_judgment_calls_duts`); `services/inventory/tests/test_devices.py` (`test_list_devices_dut_only_filter`); `services/inventory/tests/test_drivers.py` (`test_dut_only_filters_infrastructure_devices`)
- **INV-LIST-4.** `skip` is at least 0 and `limit` is 1 to 500 (default 50); `total`
  counts every matching device, not just the page. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices`); `services/inventory/app/services/inventory_service.py` (`list_devices`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_pagination_limit`, `test_pagination_skip`, `test_pagination_skip_exceeds_total`); `services/inventory/tests/test_inventory_service_unit.py` (`test_list_devices_pagination`); `services/inventory/tests/test_list_bounds.py` (`test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`, `test_a_skip_without_a_limit_pages_fifty_and_a_limit_without_a_skip_starts_at_zero`, `test_the_published_parameters_carry_the_bounds_and_defaults`, `test_a_page_parameter_out_of_range_is_refused`, `test_the_edges_of_the_range_are_accepted_and_reach_the_query`, `test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_an_empty_list_answers_a_total_of_zero`)
- **INV-LIST-17.** `GET /devices` is ordered newest first by `created_at`, and devices
  created at the same instant by id ascending, so `skip` and `limit` pages never overlap
  or skip (issue #1589). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`list_devices`) \
  Pinned by: `services/inventory/tests/test_list_order_tiebreak.py` (`test_devices_list_breaks_created_at_ties_by_id`); `services/inventory/tests/test_list_bounds.py` (`test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`)
- **INV-LIST-5.** The page sends no parameter for a filter at All, one parameter per set
  filter, the search with them in the same request, and goes back to the first page on
  any filter change. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`sends no filter parameter at All, and labels templates with vendor and model`, `each filter sends its own parameter, and All removes it again`, `composes the filters with the search in one request`, `resets to the first page on a filter change and shows the filtered total`)
- **INV-LIST-6.** The Template filter lists device templates, each labelled with its
  vendor and model. An option's label takes text only, so the template's name, its vendor,
  and its model each go through `isolated`, an empty vendor or model is left out, and the
  option's value stays the template's id (CONVENTIONS, Toasts; issue #1854). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`templateOptionLabel`); `frontend/src/api/templates.ts` (`useTemplates`); `frontend/src/lib/operatorText.ts` (`isolated`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`sends no filter parameter at All, and labels templates with vendor and model`); `tests/e2e/test_inventory_filters_playwright.py` (`test_inventory_status_and_template_filters`)
- **INV-LIST-7.** The saved filter is read and written only through
  `parseSavedInventoryFilter` and `serializeInventoryFilter`: a filter at All is
  omitted, and an old object holding only `search` still loads. \
  Enforced in: `frontend/src/lib/inventoryFilters.ts` (`parseSavedInventoryFilter`, `serializeInventoryFilter`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`persists every field, merges the search write with the filters, and round-trips`, `an old saved { search } object keeps working`, `restores saved filters into the controls and the first request`)
- **INV-LIST-8.** A saved status or topology outside the known values falls back to All
  and is never sent. A saved template id is checked against the device templates, and only
  a read of that list that succeeded counts (issue #2226): when the list read does not have
  the id, the filter falls back to All and the id is not sent; it stays stored, and is
  checked again on each visit, until the person picks a template or clears the filters,
  since a save of another filter changes only that one (OPS-PREF-15). While the list is
  loading or its read has failed, the id is
  not sent either, and it stays saved. While the list loads, the
  device query waits and the page shows its loading state and no device, not even one
  fetched before the preferences arrived, so nothing can be selected. When the read failed, the page asks for the devices without the
  Template filter and shows, beside that filter, `Could not load templates.` with the
  reason and Retry (`LoadError`), and, when a template is saved, `Your saved Template
  filter is not applied until the templates load.` The error stays until the list is read:
  while a Retry, or a return to the window, reads it again, the button reads `Retrying...`
  and keeps the focus. Any other filter changed meanwhile is asked for at once. In both states the select shows the
  saved choice, not All, as `Loading name` or `Unknown template`, and Clear filters is
  offered, so an explicit All or Clear filters erases the saved template at any moment.
  When a later read succeeds and has the template, the filter applies and the list goes
  back to its first page. Rendering alone never saves a filter.
  From the first keystroke that makes the search box's text differ from the search applied
  until it is applied (INV-LIST-9), and then, as after any other changed filter or page,
  while the request is out, the devices listed do not answer the filters shown (issue
  #2252): their selection boxes are `aria-disabled` and ignore a click, so one with the
  focus keeps it, an earlier selection is dropped, and Delete Selected is not offered.
  While the request is out they are also dimmed (`aria-busy`), under a `Loading
  devices...` status only a screen reader gets. A row's link, Expand, and Duplicate stay
  live.
  A text typed and erased before the saved preferences are read is a choice too, on all
  three list pages: once a read succeeds, no search is applied, and the empty text is
  saved over the saved search (issue #2273). When the text was erased before it applied,
  that happens 300 ms after the read: until then the list shows the saved search's rows,
  inert, and leaving the page before then gives up the choice.
  Confirm of the delete confirmation acts only while the dialog is open.
  An empty previous view is not dimmed (INV-LIST-19).
  A background read of the same view (a return to the window) dims nothing and keeps the
  selection. \
  Enforced in: `frontend/src/lib/inventoryFilters.ts` (`parseSavedInventoryFilter`); `frontend/src/hooks/useCheckedFilter.ts` (`checkFilter`, `useCheckedFilter`); `frontend/src/components/ui/FilterListError.tsx` (`FilterListError`); `frontend/src/lib/rowsOnScreen.ts` (`rowsOnScreen`); `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`falls back to All for a stale saved status, topology, or template and never sends them`, `a stale saved template leaves the filter this tab holds at the next write while other fields persist`); `frontend/src/test/hooks/useCheckedFilter.test.ts` (`checks a value against a list that is %s`, `applies %j whatever state the list is in`, `stays failed with its reason while a failed list is read again, until it is read`, `reports each change of the applied value once, and no other change of the list`); `frontend/src/test/pages/rowsDuringTypedSearch.test.tsx` (`%i ms after a keystroke nothing is selected or sent, and the rows that answer it act`, `a confirmation opened before the keystroke sends nothing %i ms after it`, `a text erased before it applies makes the same rows live again, with nothing selected`, `a saved search that arrives after a text was typed and erased does not leave the rows inert`, `a row control that destroys nothing stays live`, `Confirm of the closed bulk confirmation sends nothing, and of the open one acts`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`is no search, applied and saved, when the first read answers $when`, `is no search, applied and saved, when the first read ends in $how and $again reads again`, `a text $what ends as the last one, applied and saved once`, `and erased before it applied is no search, applied and saved, once Retry reads`); `frontend/src/test/pages/savedFilterChecked.test.tsx` (`a %s change keeps the saved value in what is saved, and no later save drops it`, `a typed search keeps the saved value in what is saved`, `an explicit All erases the saved value for good`, `Clear filters is offered for the saved value alone, and erases it`, `while the list loads, holds the rows, shows no error, and saves nothing by itself`, `a failed list shows the rows unfiltered under the error, and Retry applies the saved filter`, `while a Retry runs, the error, its sentence, and the focus on its button stay, and the rows stay live`, `a return to the window that reads a failed list again never removes the error`, `while the list loads, rows fetched before are not shown under another filter`, `while the list loads, no row can be selected and no bulk action is offered`, `after a failure, another filter's rows are asked for at once, and until they come the old ones cannot be selected`, `while a changed filter's rows load, a status says so and a focused %s box keeps the focus`, `a background read of the same view dims nothing and keeps the selection`, `an empty previous view says it is loading, undimmed, not that nothing matches`, `when Retry applies the saved filter, the list goes back to its first page`, `with no saved value, a failed list shows the error without the saved-filter sentence`, `a value the loaded list lacks is not sent, and a save of another filter does not name it`); `tests/e2e/test_inventory_filters_playwright.py` (`test_a_saved_template_filter_outlives_a_failed_template_list`); `tests/e2e/test_inventory_saved_search_late_load_playwright.py` (`test_a_search_erased_after_a_failed_preferences_read_stays_erased`)
- **INV-LIST-9.** A saved search applies at once, never through the debounce; typing is
  debounced 300 ms before it is applied and saved. A filter change made before the
  preferences are read, whether their read is still out or has failed, is held until a
  read succeeds and then saved merged over the stored filter, so a change of
  another filter never saves an empty search over the saved one; only an emptied search
  box (INV-LIST-8) and Clear filters do (OPS-PREF-12; issues #985 and #2253). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`); `frontend/src/stores/preferencesStore.ts` (`usePreferencesStore`, `mergeUnsavedFilter`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`a filter change made before the preferences load keeps the saved search (issue #985)`, `a saved search that loads after mount applies at once and survives a filter change`, `typing after the load still debounces, then applies and persists the typed value`, `debounces user input into the query and persists it as a saved filter`); `frontend/src/test/pages/preferencesNotRead.test.tsx` (`another filter changed meanwhile is saved by the read, and the emptied search 300 ms after it`)
- **INV-LIST-10.** Clear filters resets the search and every filter, the request, and
  the saved state; an empty filtered result shows a second Clear filters control. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`Clear filters resets every control, the request, and the saved state`, `shows a filtered-empty state with a working Clear control, not the no-devices state`)
- **INV-LIST-11.** Rows per page offers 25, 50, 100, and 200, defaults to 50, is saved
  per user, and returns to the first page when changed. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`PAGE_SIZE_OPTIONS`, `InventoryPage`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`changing the page-size selector updates the store, resets to the first page, and debounces a preferences patch`)
- **INV-LIST-12.** When the listed rows change, an expanded row that is still listed
  stays expanded and an expanded row that left the list is dropped. The bulk selection
  is tagged with the view it was made in (page, rows per page, applied search, and
  filters): another view clears it, and under its own view it holds only listed rows,
  so a row that left the list leaves it (issue #1782). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`keeps an expanded row open when a list change still contains it`, `drops an expanded row whose id left the list and does not resurrect it`, `still clears the bulk selection on a list change while keeping the expansion`); `frontend/src/test/pages/InventoryPage.test.tsx` (`prunes expansion and clears selection when a filter changes the list`, `keeps a refused row and a listed row with no usable answer selected, and drops the deleted ones once the list is read`)
- **INV-LIST-13.** An expanded row lists the device's ports and, per port, the device
  and port it is cabled to, matched by port name and drawn as TOPO-CONN-16 says
  (`topology.md`). When the ports fetch fails, the row
  shows `Could not load this device's ports.` and the server's reason with Retry in place
  of the list, never `No ports configured`; a device whose ports fetch answered empty
  shows `No ports configured` whatever its connections fetch did. For a device with
  ports, a failed connections fetch shows `Could not load this device's connections.`
  and the reason with Retry in place of the list, never a column of `Not connected`
  (issue #1320); a failed connections refresh while the list shows keeps the peers and
  shows `Could not refresh this device's connections.` with the reason and Retry above
  the list (issue #1590). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`ExpandedPortsRow`); `frontend/src/components/ui/LoadError.tsx` (`LoadErrorNotice`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`resolves a connected port to the other device's name and port, linked to that device`, `shows an unconnected port as Not connected`, `a device with no ports shows No ports configured even when its connections read fails`, `a failed connections refresh keeps the peers under a refresh notice`); `frontend/src/test/pages/pageLoadFailureSecondary.test.tsx` (`a failed load shows the load error where it would fill, and Retry clears it`)
- **INV-LIST-14.** Selection checkboxes and the Actions column (Copy) are shown to admins
  only; the bulk-action bar appears once an admin selects a device. Each row checkbox is
  named `Select device <name>` and the header checkbox `Select all devices on this page`;
  the header checkbox is mixed while some but not all listed rows are selected (issue
  #1405). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`, `DeviceRow`, `SelectAllCheckbox`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`hides admin-only controls for a non-admin user`, `shows the bulk-action bar after an admin selects a device`, `names each row checkbox by its device and the select-all box by its scope (issue #1405)`, `selects from the keyboard and shows the mixed state on select-all (issue #1405)`)
- **INV-LIST-15.** Select-all covers the current page only. Bulk delete calls the
  single delete route once per selected device with no bulk endpoint, waits for every
  call, and reports the counts; when any refusal was `device_cabled` it says to remove
  their cables first. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`handleBulkDelete`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`selects and deselects every row`, `deletes every selected device and reports the count on full success`, `reports a partial failure count when one delete fails`, `says remove the cables first when a bulk delete is refused as cabled (issue #940)`)
- **INV-LIST-16.** Copy creates a new device and then copies the source's ports one at
  a time; the toast reports how many ports were copied or failed, and a failed port
  copy does not undo the device. The copy's name always fits its column, cut as
  INV-TPL-21 says. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`handleCopy`); `frontend/src/lib/copyName.ts` (`copyName`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`duplicates a device with its ports and reports the count`, `reports the count of ports that failed to copy without failing the whole operation`, `shows an error toast when the device create itself fails`, `cuts a long device name of %s so the copy's name fits its column`)
- **INV-LIST-20.** Copy reads everything it needs before it writes anything: the
  source's ports, then the device's template and each distinct port template, each
  read fresh by id. A ports read that fails, or answers anything but a list of
  objects each with a string `name` and `template_id` and an object `field_data`
  (`portsForCopy`), copies nothing and says `Could not read the device's ports, so
  nothing was copied.` with the reason (`loadFailureDetail`); a device whose own
  `field_data` cannot be read copies nothing and says `Could not read the device's
  values, so nothing was copied.` with the reason. A failure while a port is copied
  counts as that port's failure. The device and each port are created without the keys their template does not
  define, compared exactly as a create's check compares them (INV-FIELD-1), so a
  value left under a renamed, re-cased, or removed field never makes the copy answer
  `Unknown fields`; every other value is sent as stored. A template whose read fails,
  or answers something not of a template's shape (`copySections`: sections that are
  not a list, a section that is not an object or whose `fields` is not a list, a field
  that is not an object with a string `key`), leaves nothing out: the values are sent as stored and inventory's own check judges
  them, so no key is dropped on a guess and a refusal is reported with its reason. A
  source device or a source port answered with `field_data_withheld` true (INV-DEV-19,
  INV-PORT-12) is copied from the answered `field_data`, which lacks the withheld keys
  (INV-DEV-20). A
  device create that is refused shows the server's text through `errorDetail`
  (fallback `Failed to duplicate device`). When no port was refused, nothing was left
  out, and neither the source's `field_data_withheld` nor any source port's is `true`, the toast is INV-LIST-16's
  count. When ports were refused, an error toast that stays until dismissed reads
  `Device duplicated, but <failed> of <total> port(s) failed to copy:` naming each
  refused port with the server's reason in parentheses; otherwise, when keys were left
  out or the source's or a source port's `field_data_withheld` is `true`, a success toast that stays until
  dismissed reads `Device duplicated with <total> port(s).` (or `Device
  duplicated.`). Either adds, when keys were left out, `Values with no template field
  were left out:` naming `the device` and each port copied (`port <name>`) with its
  keys, sorted; a refused port's keys are not listed. Either ends, when the source's
  or a source port's `field_data_withheld` is `true`, with the page's own fixed sentence `Values nested
  too deeply to show were not copied.` (`COPY_WITHHELD_TEXT`). Each port name, each key, and
  each refused port's reason (the server's text, which can name operator-written keys)
  goes through `isolated`, and both until-dismissed toasts take `BREAK_ANYWHERE_CLASS`
  (CONVENTIONS, Toasts). Each list names at
  most `COPY_ENTRIES_SHOWN` (3) devices, ports, or failures and each entry at most
  `COPY_KEYS_SHOWN` (3) keys, each followed by `and <N> more`, and each list is cut to
  `COPY_LIST_MAX_LENGTH` (300) characters, counting code points, ending in one U+2069
  for each isolate the cut left open and `...`, so a long list cannot overflow the
  toast (issue #1827). \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`handleCopy`, `readTemplateSections`); `frontend/src/lib/deviceCopy.ts` (`fieldDataForCopy`, `copySections`, `portsForCopy`, `copyOutcomeText`, `droppedKeysText`, `portFailuresText`, `COPY_ENTRIES_SHOWN`, `COPY_KEYS_SHOWN`, `COPY_LIST_MAX_LENGTH`, `COPY_WITHHELD_TEXT`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`); `frontend/src/lib/untypedFieldKeys.ts` (`untypedFieldKeys`); `frontend/src/lib/toastUntilDismissed.ts` (`toastSuccessUntilDismissed`, `toastErrorUntilDismissed`) \
  Pinned by: `frontend/src/test/lib/deviceCopy.test.ts` (`after %s, leaves out exactly the keys the template does not define`, `leaves out nothing when the template could not be read`, `treats a key named like an inherited member as its own key`, `names at most COPY_KEYS_SHOWN keys per entry and COPY_ENTRIES_SHOWN entries`, `cuts a list longer than COPY_LIST_MAX_LENGTH characters, counting code points`, `names each refused port with its reason, at most COPY_ENTRIES_SHOWN`, `words outcome %# as its toast text`, `isolates each port name and key, so a direction control in one reorders nothing after it`, `closes every isolate a cut inside %s leaves open, within COPY_LIST_MAX_LENGTH`, `closes the isolate a cut leaves open in the port failures list`, `adds no closer when the cut falls outside every isolate`, `closes the reason's isolate, and every one it opened, when the cut falls inside it`, `isolates a port's reason holding %s, so it reorders nothing after it (issue #1841)`, `is the page's own fixed sentence`, `words outcome %# with the sentence last`, `closes every isolate a cut list leaves open before the sentence`, `reads the sections of a template-shaped answer`, `reads an answer with %s as unreadable (null)`, `passes a list of ports through`, `refuses a ports answer with %s`); `frontend/src/test/lib/toastUntilDismissed.test.tsx` (`stays past the default success duration until its Dismiss button closes it, with the class on its box`); `frontend/src/test/pages/InventoryPage.test.tsx` (`sends the values as stored when a template read answers sections that are not a list`, `sends a port's values as stored when its template's sections hold a non-object`, `isolates a port name holding a direction control in the toast`, `copies nothing when the device's own field data is not an object, and says why`, `copies nothing when the ports answer is %s, and says why`, `leaves the device's untyped keys out of the copy and names them`, `leaves each port's untyped keys out of its copy and names them, reading the port template once`, `leaves untyped keys out of the device and its ports together and names both`, `bounds the list of keys left out, per device or port and in all`, `sends a port's values as stored when its template cannot be read, and names the refusal`, `names a port refused for another reason with its reason, never as keys left out`, `sends the device's values as stored when its template cannot be read, and shows the refusal`, `shows a 422 list's entries for a device create refused for another reason`, `copies nothing when the ports cannot be read, and says why`, `reports the count of ports that failed to copy without failing the whole operation`, `shows an error toast when the device create itself fails`, `with the source's field data withheld %s, copies the answered values and words the toast to match`, `says the withheld values were not copied when the %s source port was answered withheld (INV-PORT-12)`, `names the keys left out and then says the withheld values were not copied`); `tests/e2e/test_device_untyped_field_values_playwright.py` (`test_duplicate_leaves_out_values_under_renamed_fields_and_names_them`); `frontend/src/test/lib/operatorText.test.ts` (`wraps text between U+2068 and U+2069, and leaves a plain or right-to-left name as it is`, `the two reported shapes stay inside: db, U+2069, U+202E, -root; and U+05D0, U+2067, x`, `treats an unmatched opener, an extra closer, a nested pair, and a separator together, each by its own rule`, `holds the invariant for every one, ordered pair, and ordered triple of the class, between ordinary and right-to-left letters`)
- **INV-LIST-18.** When the list answers no device at all (`total` 0) and no search or
  filter is applied, the message depends on the viewer's role (issue #1334): any role
  other than `admin` and `superadmin`, or no account loaded, reads `No devices to show.
  You can see devices in the device groups you belong to. Ask an administrator to add you
  to a device group. If you already belong to one, it has no devices you can reserve
  here.` (INV-VIS-1); an admin or superadmin reads `No devices yet. Add one
  under Administration, Add Device.`, Add Device a link to `/admin/add-device`. Neither
  names the seed command. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`); `frontend/src/components/devices/NoDevicesMessage.tsx` (`NoDevicesMessage`); `frontend/src/lib/deviceEmptyState.ts` (`NO_VISIBLE_DEVICES_TEXT`, `NO_DEVICES_ADMIN_LEAD`, `ADD_DEVICE_PATH`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`with no filter and an empty answer, a %s reads the copy for that role`, `with no account loaded, reads the non-admin copy`, `renders an empty-row message when the page has no devices`)
- **INV-LIST-19.** An empty page shows the role message of INV-LIST-18 in no other case:
  under a search or filter it reads `No devices match the current filters.` with Clear
  filters (INV-LIST-10) for every role; while the rows shown are the previous filters'
  answer and the new one loads, it reads `Loading devices...`; a page past the last row
  (`total` above 0) reads `No devices on this page.` with a `Go to the first page` button
  that returns to the first page. While the list loads, or after a failed load, no empty
  row shows. \
  Enforced in: `frontend/src/pages/InventoryPage.tsx` (`InventoryPage`); `frontend/src/lib/deviceEmptyState.ts` (`NO_FILTER_MATCH_TEXT`, `NO_DEVICES_ON_PAGE_TEXT`) \
  Pinned by: `frontend/src/test/pages/InventoryPage.test.tsx` (`a %s whose search matched nothing reads the no-match line, never the role copy`, `while cleared filters load, the previous filters' empty answer does not read as no devices`, `a page past the last row says so and offers the first page, never no devices`, `shows no empty state while the device list is pending`, `shows the load error, not the access explanation, to a user whose list fails`)

**Out of scope.** The filter panel's layout component (`ListFilterPanel`) is shared by
every list page and carries no inventory rule. Cabling connections shown in an
expanded row are `topology.md`'s.

### 8.7 Batch device fetch

**What it does.** A caller that needs many devices at once (the topology canvas,
reservations) fetches them by id in one request instead of one request per device.

**Surfaces.** Route `POST /devices/batch`.

**Rules.**

- **INV-BATCH-1.** The body holds at most 500 ids; more answers 422 before any work. \
  Enforced in: `services/inventory/app/routers/devices.py` (`DeviceBatchRequest`, `DEVICE_BATCH_MAX_IDS`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_batch_over_cap_returns_422`, `test_batch_at_cap_accepted`); `tests/integration/test_device_batch_fetch.py` (`test_batch_over_cap_returns_422`)
- **INV-BATCH-2.** Repeated ids are collapsed, and an empty list answers
  `{"items": []}`. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_batch_dedupes_repeated_ids`, `test_batch_empty_list_returns_empty_items`)
- **INV-BATCH-3.** Unknown ids, and for a non-admin ids outside their visibility, are
  left out of the answer; the batch never answers 403 or 404 for them, and the order
  of `items` is not guaranteed. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_batch_admin_gets_all_requested_and_unknown_ids_omitted`, `test_batch_non_admin_with_no_visible_ids_returns_empty`); `tests/integration/test_device_batch_fetch.py` (`test_non_admin_batch_omits_devices_outside_visibility`)
- **INV-BATCH-4.** Unlike the list, the batch does not force `dut_only` for a
  non-admin: a visible non-Management device is returned. By decision; see the
  `get_devices_batch` docstring. The reservation screens' shared name source completes
  a non-admin's DUT-only list with it (`reservations.md`, RES-VIEW-5). \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_non_admin_batch_names_a_granted_switch_the_list_leaves_out`)
- **INV-BATCH-5.** A non-admin batch fails closed: 401 `invalid token subject` for a
  non-UUID subject and 503 when the visibility lookup fails. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_batch_malformed_token_subject_returns_401`, `test_batch_fails_closed_on_auth_outage`)

**Out of scope.** How reservations and cabling use the batch (`reservations.md`,
`topology.md`).

### 8.8 Ports

**What it does.** An admin adds ports to a device, one at a time or many at once with a
name prefix and a starting number; users see the ports of devices they can see.

**Surfaces.** User interface `frontend/src/components/devices/PortsSection.tsx` on the
device page; routes under `/devices/{id}/ports` and `/ports/{id}`.

**Rules.**

- **INV-PORT-1.** For an admin, the port list of an unknown device id is an empty list,
  not a 404. \
  Enforced in: `services/inventory/app/routers/ports.py` (`get_device_ports`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_list_ports_nonexistent_device_returns_empty`)
- **INV-PORT-2.** A non-admin reading the port list of a hidden or unknown device, or a
  single port on a hidden device, gets 404. \
  Enforced in: `services/inventory/app/routers/ports.py` (`get_device_ports`, `get_port_by_id`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_user_denied_ports_of_invisible_device`, `test_user_lists_ports_of_visible_device`, `test_user_gets_port_of_visible_device`); `services/inventory/tests/test_refusal_wording.py` (`test_a_hidden_row_answers_the_body_of_an_unknown_one`)
- **INV-PORT-3.** A port is created on an existing device (404 `Device not found`
  otherwise) from a template of type `port` (422 `Template not found` or
  `Template is not a port template` otherwise), with `field_data` validated by
  INV-FIELD-1 to INV-FIELD-7. A create or bulk create the database refuses at its commit
  is rolled back and stores no port (issue #1829). A foreign-key refusal (SQLSTATE
  23503, through `db_refusal.sqlstate_of`) whose device is gone when the create looks
  again (another request deleted it after this one read it) answers the create's own
  404 `Device not found` (a decision: the route's unknown-device refusal); every other
  refusal, its template deleted the same way included, answers 409 `Port violates a
  database constraint`, as a device create answers that overlap (INV-DEV-11). The
  answer names no constraint and no statement, and the log line names the SQLSTATE
  only. Ports have no unique constraint (INV-PORT-9). A port committed before its
  device's delete is removed with the device (INV-DEV-12); when that delete comes
  between the create's commit and its read-back (`db_refusal.read_committed`), the
  create answers the same 404 `Device not found`. \
  Enforced in: `services/inventory/app/services/port_service.py` (`create_port`, `create_ports_bulk`, `_commit_port_write`, `PORT_CONSTRAINT_DETAIL`, `DEVICE_NOT_FOUND_DETAIL`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_create_port_device_not_found`, `test_create_port_template_not_found`, `test_create_port_wrong_template_type`, `test_create_port_unknown_field`, `test_bulk_create_ports_wrong_template_type`, `test_bulk_create_ports_device_not_found`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_port_write_whose_reference_was_deleted_after_its_read_answers_its_refusal`, `test_a_port_write_refused_for_another_reason_answers_the_same_409`, `test_a_row_deleted_between_the_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_reference_deleted_after_the_port_write_read_it_answers_its_refusal`, `test_ports_committed_before_the_device_delete_go_with_their_device`, `test_a_device_deleted_between_the_create_commit_and_its_read_back_answers_404`)
- **INV-PORT-4.** A port name is 1 to 255 characters. \
  Enforced in: `services/inventory/app/schemas/port.py` (`PortCreate`) \
  Pinned by: `services/inventory/tests/test_schema_bounds.py` (`test_port_name_empty_rejected`, `test_port_name_over_cap_rejected`)
- **INV-PORT-5.** Bulk create makes `instances` ports (1 to 200) named
  `<name_prefix><starting_index + i>`, with a prefix of 1 to 200 characters (one of only white space
  included, since the index makes the name not blank) and a
  starting index of at least 0, all sharing one template and one `field_data`. \
  Enforced in: `services/inventory/app/schemas/port.py` (`BulkPortCreate`); `services/inventory/app/services/port_service.py` (`create_ports_bulk`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_bulk_create_ports`, `test_bulk_create_ports_instances_exceeds_max`, `test_bulk_create_ports_invalid_instances_zero`, `test_bulk_create_ports_negative_starting_index`, `test_bulk_create_ports_empty_prefix`); `services/inventory/tests/test_port_service_unit.py` (`test_create_ports_bulk_naming`)
- **INV-PORT-6.** The longest generated name (the prefix plus the last index) must fit
  the 255-character column; otherwise the request answers 422 `generated port names
  would exceed 255 characters; use a shorter name_prefix or a smaller starting_index`
  and no port is created. \
  Enforced in: `services/inventory/app/schemas/port.py` (`BulkPortCreate`, `PORT_NAME_MAX_LENGTH`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_bulk_create_ports_name_over_column_width_is_422`, `test_bulk_create_ports_last_name_exactly_at_column_width_is_accepted`)
- **INV-PORT-7.** A port update changes only its name and `field_data`; `field_data` is
  validated against the port's template. A port deleted after the update read it (its
  device's delete cascades to it) answers 404 `Port not found`, whether the update
  then changes no row, or finds no row when it reads the port back after the commit
  (`db_refusal.read_committed`; the update sent what is stored, or the delete came
  after the commit) (issue #1829); a refusal at the commit answers INV-PORT-3's 409
  `Port violates a database constraint`. \
  Enforced in: `services/inventory/app/services/port_service.py` (`update_port`, `_commit_port_write`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_ports.py` (`test_update_port`, `test_update_port_field_data`, `test_update_port_invalid_field_data`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_port_update_whose_device_was_deleted_after_its_read_answers_404`, `test_a_port_update_refused_at_its_commit_answers_409`, `test_a_port_deleted_between_the_update_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_after_the_port_update_read_its_port_answers_404`, `test_a_port_update_committed_before_the_device_delete_goes_with_its_device`, `test_a_device_deleted_between_the_port_update_commit_and_its_read_back_answers_404`)
- **INV-PORT-8.** A port delete is refused while any cabling connection names the port
  (cabling stores ports by name, with no reference to the port id): inventory asks
  cabling's by-port lookup (TOPO-CONNINT-2) for (device, current name) and answers 409
  `{"error": "port_cabled", "connection_count", "connection_ids"}` (the true count and
  the sorted, capped id sample), or 503 `Could not verify port is not cabled` when
  cabling is unreachable, answers non-200, or answers a body that cannot be used:
  `read_json_body` refuses it (not JSON, nested past the decoder's recursion limit, or
  not an object), or it lacks or mistypes `connection_count` (a JSON integer at or above
  0, never a boolean) or `connection_ids` (a list of UUID strings). The log carries the
  fixed reason, never the body (issue #2032). The port is untouched on both refusals. An unknown port is 404 without asking
  cabling. There is no cascade and no force flag; the admin removes the cables first. \
  Enforced in: `services/inventory/app/services/port_service.py` (`delete_port`); `services/inventory/app/services/port_cabling_guard.py` (`assert_port_uncabled`, `find_connections_naming_port`) \
  Pinned by: `services/inventory/tests/test_port_cabling_guard.py` (`test_delete_cabled_port_is_409_and_port_survives`, `test_delete_when_cabling_down_is_503_and_port_survives`, `test_delete_uncabled_port_is_204`, `test_delete_unknown_port_is_404_without_asking_cabling`, `test_cabled_port_is_409_port_cabled_with_true_count_and_sorted_ids`, `test_transport_failure_is_503`, `test_non_200_is_503`, `test_unparseable_body_is_503_never_uncabled`, `test_non_json_body_is_503`); `services/inventory/tests/test_ports.py` (`test_delete_port`, `test_delete_port_not_found`); `tests/integration/test_port_cabling_guard.py` (`test_cabled_port_refuses_delete_and_rename_until_the_cable_is_removed`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_port_delete_and_a_rename_answer_503_on_an_unusable_cabling_body`)
- **INV-PORT-9.** Port names need not be unique on a device; nothing checks for a
  repeat. \
  Enforced in: `services/inventory/app/models/port.py` (`Port`) \
  Pinned by: none
- **INV-PORT-10.** A port update that changes the name is refused exactly as INV-PORT-8
  refuses a delete (409 `port_cabled` or 503, an unusable body included, asked about the CURRENT name, the one
  cables reference), and the name stays as it was. An update that repeats the current
  name or changes only `field_data` never asks cabling, so a cabled port stays editable.
  The guard runs after the `field_data` validation. \
  Enforced in: `services/inventory/app/services/port_service.py` (`update_port`); `services/inventory/app/services/port_cabling_guard.py` (`assert_port_uncabled`) \
  Pinned by: `services/inventory/tests/test_port_cabling_guard.py` (`test_rename_cabled_port_is_409_and_name_unchanged`, `test_rename_when_cabling_down_is_503_and_name_unchanged`, `test_rename_uncabled_port_succeeds`, `test_update_that_is_not_a_rename_never_asks_cabling`); `tests/integration/test_port_cabling_guard.py` (`test_cabled_port_refuses_delete_and_rename_until_the_cable_is_removed`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_port_delete_and_a_rename_answer_503_on_an_unusable_cabling_body`)
- **INV-PORT-11.** The ports section of the device page shows each port's
  `field_data` as `key: value` entries, and a value in clear only when the port's
  template defines that exact key as a field of a known type that is not `password`
  (`string`, `number`, `boolean`, `dropdown`, the list of INV-RED-4): a `password`
  field, a field whose type is missing or outside that list, a key defined twice
  where either definition counts as `password`, a key the template does not define,
  and every value of a port whose template is not among the loaded port templates
  (the read failed, is still pending, or the template is gone) show as `********`;
  an empty or null value shows as `-`, a stored boolean under a `boolean` field as
  `Yes` or `No`, and any other value as stored, whatever the field's type (`"false"`,
  `"0"`, and `0` under a `boolean` field show as `false`, `0`, and `0`), an object or
  a list as its JSON text. The rule holds for every role, whatever the read
  answered: an admin's port read answers every value in clear (INV-RED-3), so the
  page masks it, and a non-admin's masked answer shows the same text (issue #1828).
  It is the device's own fields' rule (INV-DEV-13): one function, `fieldValueText`,
  decides both, and its type list is inventory's `NON_PASSWORD_FIELD_TYPES`. It is
  INV-RED-4 without the dynamic-template exception, which no port template and no
  value the device page lists can reach (INV-DEV-17), so the page never shows in clear
  a value a non-admin read masks. \
  Enforced in: `frontend/src/components/devices/PortsSection.tsx` (`PortsSection`, `portFieldTypes`); `frontend/src/lib/untypedFieldKeys.ts` (`fieldValueText`, `definedFieldTypes`, `isPasswordType`, `NON_PASSWORD_FIELD_TYPES`, `MASKED_FIELD_VALUE`) \
  Pinned by: `frontend/src/test/lib/fieldValueText.test.ts` (`shows %s as the rule says`, `shows an empty value (%s) as -, under every kind of key`, `masks every non-empty value of a row whose template is not loaded`, `masks every non-empty value of a template that defines no field`, `keeps a key defined twice as a password if either definition is one, in either order`, `defines nothing from malformed sections and fields`, `is exactly the template schema's types other than password`, `is the same list as inventory's NON_PASSWORD_FIELD_TYPES (INV-RED-4)`, `reads %s as the frontend's list`, `differs from the frontend's list when the backend adds a type or drops one`, `refuses %s`); `frontend/src/test/pages/DevicePageFieldValues.test.tsx` (`a %s sees one rule on both sections, whatever the answer holds (%s)`, `masks every port value when the port templates cannot be read`); `frontend/src/test/components/PortsSection.test.tsx` (`renders a populated port table with name, template, and serialized fields`); `tests/e2e/test_device_untyped_field_values_playwright.py` (`test_a_ports_password_value_is_masked_for_an_admin_like_the_devices_own`)
- **INV-PORT-12.** A port whose stored `field_data` is nested deeper than 63 levels
  (`JSON_OBJECT_MAX_DEPTH`) is answered by INV-DEV-19's rule, through the same helper:
  without the top-level keys whose values make it too deep, every other key as stored
  and in the stored order, by every route that answers a stored port, each through
  `_port_to_response`: `GET /ports/{id}`, `GET /devices/{id}/ports` (for an admin and
  for a non-admin who can see the device, whose answer then masks the kept keys as
  INV-RED-1 says), `PUT /ports/{id}`, `POST /devices/{id}/ports`, and
  `POST /devices/{id}/ports/bulk` (the two creates answer only ports the request just
  stored within the bound, so their flag is false). Every port answer carries
  `field_data_withheld`: true when a key was left out (for a non-admin also by
  INV-RED-6), false for every other port, and every other port in a list is answered as
  stored. Each
  answer that leaves keys out logs one WARNING per such port, `Port <id> has a stored
  field_data nested deeper than 63 levels; answered without the keys that nest past
  it`, with `action` `port_field_data_withheld` and `port_id`, naming no key and no
  content. The stored value is not changed by a read. No request stores such a value
  (INV-COL-7 bounds the port create, the bulk create, and the update), so only a row
  stored before issue #1842 can be one; past 255 levels every port answer of it was a
  500 (issue #1861). An update that does not name `field_data` (a rename) keeps the
  stored value and answers it withheld, so an answered copy is never written back;
  one that names it replaces the whole object, as INV-DEV-9 does for a device. The
  device page's port table marks such a port `Values withheld` beside its fields,
  with the marker the device list uses (INV-DEV-20), and a device duplicate whose
  source port is answered withheld copies the answered values and ends its toast with
  INV-LIST-20's `Values nested too deeply to show were not copied.` \
  Enforced in: `services/inventory/app/routers/ports.py` (`_port_to_response`); `services/inventory/app/schemas/port.py` (`PortResponse`); `services/common/herd_common/json_depth.py` (`answer_stored_object`, `answerable_object`); `frontend/src/components/devices/PortsSection.tsx` (`PortsSection`); `frontend/src/components/devices/ValuesWithheldBadge.tsx` (`ValuesWithheldBadge`); `frontend/src/pages/InventoryPage.tsx` (`handleCopy`) \
  Pinned by: `services/inventory/tests/test_field_data_depth.py` (`test_every_port_read_answers_a_row_stored_past_the_bound_with_field_data_withheld`, `test_a_port_with_two_keys_past_the_bound_is_answered_with_one_warning`, `test_a_port_stored_at_the_bound_is_answered_whole_with_no_warning`, `test_a_port_update_keeps_a_withheld_value_unless_it_names_field_data`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_port_stored_2000_levels_deep_reads_withheld_beside_a_shallow_one`); `services/common/tests/test_json_depth.py` (`test_a_stored_object_within_the_bound_is_answered_whole_with_no_warning`, `test_a_stored_object_past_the_bound_is_answered_withheld_with_one_warning`); `frontend/src/test/components/PortsSection.test.tsx` (`marks exactly the port answered with field_data_withheld true as Values withheld (INV-PORT-12)`); `frontend/src/test/pages/InventoryPage.test.tsx` (`says the withheld values were not copied when the %s source port was answered withheld (INV-PORT-12)`)

**Out of scope.** Cabling connections between ports (`topology.md`).

### 8.9 Device groups

**What it does.** An admin sorts devices into named device groups and grants each group
to one or more user groups; that grant is what lets a non-admin see a device.

**Surfaces.** User interface `frontend/src/pages/admin/DeviceGroupsPage.tsx` and
`frontend/src/pages/admin/DeviceGroupDetailPage.tsx`; routes under `/device-groups`.

**Rules.**

- **INV-GRP-1.** The group list and the group detail are admin reads; the detail
  carries the member devices and the granted user groups. \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`list_device_groups_endpoint`, `get_device_group_endpoint`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_list_device_groups`, `test_get_device_group`, `test_user_cannot_list_device_groups`)
- **INV-GRP-2.** A group name is unique (409 `Device group '<name>' already exists`), and
  a description is at most 2000 characters. On an update the 409 names the name the
  body sent, or the group's current name when the body sends none (issue #1654: it
  read `'None'`). Only a unique violation (SQLSTATE 23505, through
  `db_refusal.sqlstate_of`) is that 409, on create and on update; any other refusal
  propagates, a 500 (issue #1829). A group another request deleted between the
  create's commit and its read-back (`db_refusal.read_committed`) answers 404 `Device
  group not found`. \
  Enforced in: `services/inventory/app/schemas/device_group.py` (`DeviceGroupCreate`); `services/inventory/app/services/device_group_service.py` (`create_device_group`, `update_device_group`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_create_device_group_duplicate_name`); `services/inventory/tests/test_device_group_service_unit.py` (`test_update_device_group_duplicate_name`, `test_update_device_group_refusal_without_a_name_names_the_current_group`); `services/inventory/tests/test_schema_bounds.py` (`test_device_group_description_over_cap_rejected`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_refusal_that_is_not_a_unique_violation_is_never_answered_as_one`, `test_a_unique_violation_keeps_its_documented_answer`, `test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`)
- **INV-GRP-3.** Deleting a group removes its memberships and grants. \
  Enforced in: `services/inventory/app/models/device_group.py` (`DeviceGroup`); `services/inventory/app/services/device_group_service.py` (`delete_device_group`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_delete_device_group_cascades`)
- **INV-GRP-4.** Bulk add takes at most 500 device ids, skips a device already in the
  group, and answers `{added, skipped}`. \
  Enforced in: `services/inventory/app/schemas/device_group.py` (`BulkDeviceIds`); `services/inventory/app/services/device_group_service.py` (`bulk_add_devices`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_bulk_add_devices`, `test_bulk_add_devices_skip_duplicates`); `services/inventory/tests/test_schema_bounds.py` (`test_bulk_device_ids_over_cap_rejected`); `services/inventory/tests/test_device_group_service_unit.py` (`test_bulk_add_skips_only_a_membership_of_this_group`)
- **INV-GRP-5.** Adding a device to any group other than `No Pool` removes it from
  `No Pool`. \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`bulk_add_devices`, `_remove_from_no_pool`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_bulk_add_devices_removes_from_no_pool`); `services/inventory/tests/test_device_group_service_unit.py` (`test_bulk_add_takes_only_the_added_devices_out_of_no_pool`, `test_bulk_add_into_no_pool_keeps_the_new_memberships`)
- **INV-GRP-6.** A concurrent add of the same membership, or of the same grant, is
  recounted after the unique-constraint conflict instead of answering 500: `added` is
  the number of requested ids this group then holds, and `skipped` the rest of the
  distinct requested ids. Only a unique violation (SQLSTATE 23505, through
  `db_refusal.sqlstate_of`) is recounted, for a device add and for a grant. For a
  device add a foreign-key refusal is INV-GRP-7's. A grant references only its group (a
  user group id is not checked, INV-GRP-9), so for a grant a foreign-key refusal means
  the group was deleted by another request after the route read it, refused at the
  flush the next grant check makes or at the commit: nothing is added and the answer
  is 404 `Device group not found`. Any other refusal propagates, a 500 (issue #1829). \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`bulk_add_devices`, `bulk_add_user_groups`) \
  Pinned by: `services/inventory/tests/test_device_group_service_unit.py` (`test_bulk_add_devices_concurrent_duplicate_skips_gracefully`, `test_bulk_add_devices_recount_reads_only_this_group_and_the_requested_ids`, `test_bulk_add_user_groups_concurrent_duplicate_skips_gracefully`, `test_bulk_add_user_groups_recount_reads_only_this_group_and_the_requested_ids`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_bulk_add_refused_for_another_reason_propagates`, `test_a_group_deleted_before_the_grant_add_writes_answers_404`, `test_a_refusal_that_is_not_a_unique_violation_is_never_answered_as_one`, `test_a_unique_violation_keeps_its_documented_answer`)
- **INV-GRP-7.** Every requested device id is resolved before anything is inserted. When
  any id names no device the request answers 422 `Devices not found: <ids>` (every
  unknown id, sorted, comma separated) and no device in that request is added: the
  `{added, skipped}` answer has no per-row slot, so the add is all or nothing. A device
  or the group deleted by another request after that resolution makes the foreign key
  refuse a membership row (SQLSTATE 23503), at the flush the next query makes (on
  PostgreSQL a flushed row holds its device and group until the commit) or at the
  commit: the add is rolled back, nothing is added, and the ids are resolved again,
  so a device gone answers the same 422 naming it and, every device still there, the
  group gone answers 404 `Device group not found` (issue #1829). \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`bulk_add_devices`, `_refuse_unknown_devices`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_bulk_add_devices_mixed_unknown_id_is_422_naming_it_and_adds_nothing`, `test_bulk_add_devices_all_unknown_ids_are_422_sorted_and_deduplicated`); `services/inventory/tests/test_storage_constraints.py` (`test_group_bulk_add_mixed_unknown_id_is_422_and_adds_nothing_with_fk_on`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_before_the_bulk_add_writes_answers_422_naming_it`, `test_a_group_deleted_before_the_bulk_add_commits_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_reference_deleted_before_the_bulk_add_writes_answers_its_refusal`)
- **INV-GRP-8.** Bulk remove answers `{removed, not_found}`. \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`bulk_remove_devices`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_bulk_remove_devices`, `test_bulk_remove_devices_not_found`); `services/inventory/tests/test_device_group_service_unit.py` (`test_bulk_remove_devices_deletes_only_this_groups_row_for_each_id`)
- **INV-GRP-9.** Grants take at most 500 user group ids, which are not checked against
  the auth service; add skips an existing grant. \
  Enforced in: `services/inventory/app/schemas/device_group.py` (`BulkUserGroupIds`); `services/inventory/app/services/device_group_service.py` (`bulk_add_user_groups`, `bulk_remove_user_groups`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_bulk_add_user_groups`, `test_bulk_add_user_groups_skip_duplicates`, `test_bulk_remove_user_groups`); `services/inventory/tests/test_schema_bounds.py` (`test_bulk_user_group_ids_over_cap_rejected`); `services/inventory/tests/test_device_group_service_unit.py` (`test_bulk_add_skips_only_a_membership_of_this_group`, `test_bulk_remove_user_groups_deletes_only_this_groups_grant_for_each_id`)
- **INV-GRP-10.** `GET /device-groups/device/{id}` answers 404
  `Device <id> not found` for an unknown device and 200 `[]` for a device in no group. \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`get_device_groups_for_device_endpoint`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_device_groups_for_device_nonexistent_device_returns_404`, `test_device_groups_for_device_ungrouped_device_returns_empty_list`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **INV-GRP-11.** It lists each group the device is in, by group name (group names are
  unique, so the order is total), with its granted user groups, whose names are read
  from auth's `GET /groups` with the caller's JWT; an auth failure answers 503. An auth
  failure is a transport error, a non-200, a walk past INV-GRP-12's deadline, or a 200
  page whose body is unusable (issue #1992): read through `read_json_body`, it must be an
  object holding an `items` list (or such a list itself) whose every item is an object
  with an `id` that is a UUID string, and a wanted group's item must have a string
  `name`; else the detail is `auth service answered an unusable body when fetching group
  names`. A log line names auth's status code or the body's fixed reason, never anything
  auth sent. \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`get_device_groups_for_device_endpoint`); `services/inventory/app/services/device_group_service.py` (`get_device_groups_for_device`); `services/inventory/app/services/auth_groups.py` (`fetch_user_group_names`, `_walk_group_names`, `_group_id`, `_unusable_body`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_device_groups_for_device_resolves_names`, `test_device_groups_for_device_returns_503_when_auth_service_down`, `test_fetch_user_group_names_success_maps_wanted_ids`, `test_fetch_user_group_names_unusable_200_is_503_logged_by_reason`, `test_fetch_user_group_names_unwanted_group_without_a_name_is_still_read`, `test_auth_group_reads_log_a_non_200_without_auths_body`, `test_device_groups_route_answers_503_when_auth_answers_an_unusable_200`); `services/inventory/tests/test_list_bounds.py` (`test_a_devices_groups_are_listed_by_name`); `services/inventory/tests/test_device_group_service_unit.py` (`test_groups_for_a_device_are_only_the_groups_holding_it`)
- **INV-GRP-12.** The name lookup pages through auth's group list at auth's maximum
  page size (500) until every wanted user group is named or the list ends, so a user
  group on any page gets its name; only a user group auth no longer lists has a null
  name. A failure on any page answers the 503 of INV-GRP-11. The list ends at a page
  shorter than 500, or once the distinct groups read reach auth's `total` when that is a
  non-negative JSON integer (not a boolean); any other `total` is ignored, so a
  boolean or a negative number never ends the walk early (issue #1977). A group id the
  walk has already read makes the page an unusable body (INV-GRP-11's 503, reason
  `list_repeated`; issue #2021), so an auth that ignores `skip` and answers its first
  page again never leaves a group of a later page unnamed. By decision a repeat fails
  here rather than being dropped: auth lists oldest first (`created_at`, then `id`), so a
  group whose create starts during the walk lands after the groups read and repeats
  none; the one honest repeat left, a group whose create began before, and committed
  after, creates already listed, costs that request its 503. It asks for at
  most 200 pages (100,000 groups; `LIST_WALK_MAX_PAGES`, issue #1991): when the 200th
  page leaves a wanted user group unnamed, is full, and does not bring the groups read
  to such a `total`, it answers 503 `auth service group list did not end within 200
  pages when fetching group names`, never a null name for the groups it did not read.
  The whole walk has one deadline, `GROUP_NAME_WALK_DEADLINE_SECONDS` (20; issue
  #2016), since each page's own 10 second timeout bounds that page only. It is sized
  from the page bound: the 200 pages fit in 20 seconds at up to 100 milliseconds a
  page (12 seconds at the 60 milliseconds a request AI-GEN-21 is sized at), and at t
  seconds a page the deadline holds 20 / t pages, so past 100 milliseconds a page the
  longest lists the bound accepts answer this 503. An honest walk is one page for a few
  groups and two for 1,000. A walk not finished by then is cancelled and answers 503
  `auth service did not answer the group list within 20 seconds when fetching group
  names`, never the names read so far. \
  Enforced in: `services/inventory/app/services/auth_groups.py` (`fetch_user_group_names`, `_walk_group_names`, `AUTH_GROUP_PAGE_SIZE`, `GROUP_NAME_WALK_DEADLINE_SECONDS`); `services/common/herd_common/upstream_body.py` (`is_page_total`, `list_walk_pages`, `LIST_WALK_MAX_PAGES`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_fetch_user_group_names_pages_until_every_wanted_id_is_named`, `test_fetch_user_group_names_stops_once_every_wanted_id_is_named`, `test_fetch_user_group_names_unknown_id_stops_at_end_of_list_with_no_name`, `test_fetch_user_group_names_second_page_failure_is_503`, `test_fetch_user_group_names_reads_past_a_total_that_is_not_a_count`, `test_fetch_user_group_names_stops_on_an_integer_total_it_has_reached`, `test_device_groups_route_names_a_late_group_past_a_total_that_is_not_a_count`, `test_fetch_user_group_names_list_not_ended_within_the_bound_is_503`, `test_fetch_user_group_names_list_that_ends_within_the_bound_is_answered`, `test_device_groups_route_answers_503_when_auth_group_list_never_ends`, `test_fetch_user_group_names_takes_its_bound_from_the_shared_constant`, `test_the_group_name_walk_deadline_is_twenty_seconds`, `test_fetch_user_group_names_slow_walk_stops_at_the_deadline_with_503`, `test_fetch_user_group_names_walk_under_the_deadline_is_unchanged`, `test_device_groups_route_answers_503_when_auth_group_walk_passes_the_deadline`, `test_an_auth_that_repeats_its_first_page_is_503_never_an_unnamed_group`, `test_one_group_repeated_on_the_last_page_is_503`, `test_an_honest_two_page_group_list_names_a_group_on_each_page`, `test_device_groups_route_answers_503_when_auth_repeats_its_first_page`); `tests/integration/test_device_group_visibility.py` (`test_device_groups_by_device_names_a_granted_user_group_from_auth`)
- **INV-GRP-13.** For a non-admin, a hidden device answers the same 404 as an unknown
  one (INV-VIS-6). \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`get_device_groups_for_device_endpoint`) \
  Pinned by: `services/inventory/tests/test_device_read_visibility_gate.py` (`test_hidden_device_404_matches_unknown_id_404`, `test_device_groups_for_device_non_admin_visible_returns_group_data`)
- **INV-GRP-14.** The service creates the `No Pool` group at startup when no group has
  that name. Only a unique violation at its commit (SQLSTATE 23505, through
  `db_refusal.sqlstate_of`: another replica's group committed first) is taken for the
  group being there; any other refusal propagates and fails the startup (issue
  #1829). \
  Enforced in: `services/inventory/app/main.py` (`_seed_no_pool`) \
  Pinned by: `tests/e2e/test_device_groups.py` (`test_device_groups_list_shows_no_pool`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_refusal_that_is_not_a_unique_violation_is_never_answered_as_one`, `test_a_unique_violation_keeps_its_documented_answer`)
- **INV-GRP-15.** A device left in no group, by a bulk remove or a group delete, is not
  put back into `No Pool`, and is then visible to admins only. \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`bulk_remove_devices`, `delete_device_group`) \
  Pinned by: none
- **INV-GRP-16.** Nothing stops an admin from renaming or deleting `No Pool`; the
  default group is found by name, so new devices then join no group (INV-DEV-4 says what
  a create under way at that moment does). \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`get_no_pool_group`, `add_device_to_no_pool`, `NO_POOL_GROUP_NAME`) \
  Pinned by: `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_a_group_changed_before_the_membership_never_fails_the_create`)
- **INV-GRP-17.** A group name is 1 to 100 characters, and not blank (INV-COL-8). \
  Enforced in: `services/inventory/app/schemas/device_group.py` (`DeviceGroupCreate`, `DeviceGroupUpdate`, `DEVICE_GROUP_NAME_MAX_LENGTH`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_a_string_at_its_bound_passes_and_one_past_is_refused`)
- **INV-GRP-18.** An update changes only the fields its body names: an omitted
  description is kept and an explicit null clears it (a null name is INV-COL-5). The
  group page sends its name and its description on every save, a blank or
  whitespace-only description as null (issue #1654: the null used to be ignored, so a
  description could not be cleared). A group another request deleted after the update
  read it answers 404 `Device group not found`: the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back after the commit (`db_refusal.read_committed`) finds none (issue #1829), as a port update answers (INV-PORT-7). \
  Enforced in: `services/inventory/app/services/device_group_service.py` (`update_device_group`); `services/inventory/app/services/db_refusal.py` (`read_committed`); `frontend/src/pages/admin/DeviceGroupDetailPage.tsx` (`DeviceGroupDetailPage`) \
  Pinned by: `services/inventory/tests/test_device_groups.py` (`test_update_device_group_blank_description_from_the_form_clears_it`); `services/inventory/tests/test_device_group_service_unit.py` (`test_update_device_group_partial`, `test_update_device_group_explicit_null_description_clears_it`); `frontend/src/test/pages/DeviceGroupDetailPage.test.tsx` (`sends null for a cleared description on edit, which the server stores as cleared (#1654)`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`)
- **INV-GRP-19.** Create records the caller's id as `created_by` and leaves
  `modified_by` null; an update records the caller's id as `modified_by`, and an update
  that changes a stored value advances `updated_at`; a grant records the granting
  caller's id as `assigned_by`, which the group detail and the by-device lookup answer. \
  Enforced in: `services/inventory/app/routers/device_groups.py` (`create_device_group_endpoint`, `update_device_group_endpoint`, `bulk_add_user_groups_endpoint`); `services/inventory/app/services/device_group_service.py` (`create_device_group`, `update_device_group`, `bulk_add_user_groups`); `services/inventory/app/models/device_group.py` (`DeviceGroup`, `DeviceGroupPermission`) \
  Pinned by: `services/inventory/tests/test_device_audit.py` (`test_group_create_update_and_grant_stamp_each_actor`)
- **INV-GRP-20.** The device group page names a member device by the name the detail
  answers, `Unknown device` when it answers none, and a user group from the list of all of
  them: `Loading name` while it is out, `Unknown group` when it failed, `Deleted group`
  when it does not hold the group. The device panel (the device page and the Inventory
  list's expanded row) names a device's user groups by the name inventory resolved, and
  `Deleted group` for one auth's whole list no longer holds (a list inventory could not
  read fails the lookup instead). No part of an id is the text; it is the words' tooltip,
  except in the two transfer lists, which show the words alone (issue #2152). \
  Enforced in: `frontend/src/pages/admin/DeviceGroupDetailPage.tsx` (`DeviceGroupDetailPage`); `frontend/src/components/inventory/DeviceInfoPanel.tsx` (`DeviceInfoPanel`); `frontend/src/lib/nameLabels.ts` (`groupLabel`, `resolvedGroupLabel`, `resolvedDeviceLabel`) \
  Pinned by: `frontend/src/test/pages/adminPagesNameThings.test.tsx` (`shows words %s, the id only in their tooltip`, `reads Unknown device in the table and in the transfer list`); `frontend/src/test/components/DeviceInfoPanel.test.tsx` (`says Deleted group, with the id in the tooltip only, for a group auth no longer lists (issue #2152)`)
- **INV-GRP-21.** The device panel (the device page and the Inventory list's expanded row)
  says `None` under Device Groups only when the last answer to its by-device lookup is an
  empty list. Before any answer it says `Loading...` while the lookup, or a Retry of it,
  is out. A lookup that failed with no earlier answer, or an answer that is not a list,
  shows `Could not load this device's groups.` and the reason with Retry in place of the
  groups. When a lookup fails after an answer that was a list, what that answer gave (the
  groups, or `None`) stays, under `Could not refresh this device's groups.` with the
  reason and Retry (issue #2192). \
  Enforced in: `frontend/src/components/inventory/DeviceInfoPanel.tsx` (`DeviceInfoPanel`); `frontend/src/lib/loadState.ts` (`loadState`, `noEntries`); `frontend/src/components/ui/LoadError.tsx` (`LoadError`, `LoadErrorNotice`) \
  Pinned by: `frontend/src/test/components/DeviceInfoPanel.test.tsx` (`shows Loading... and never None while the first read is out`, `shows the load error with Retry, and never None, when the read failed`, `reads again on Retry and shows the groups once the read succeeds`, `shows None, and no error, when the answer is an empty list`, `renders group memberships with nested user group names`, `shows the load error, never None, when the answer is %s`, `shows one error strip, and no refresh notice, when the Retry of an unreadable answer fails`, `keeps %s under a refresh notice when a later read fails`); `tests/e2e/test_device_panel_groups_load_error_playwright.py` (`test_a_failed_groups_read_shows_an_error_and_retry_shows_the_group`)
- **INV-GRP-22.** In the device group page's two transfer lists (devices, and user groups
  that may see the group) a move sends only the ids of items that are listed and ticked in
  that pane when its button is pressed, and the button says how many that is and is
  disabled when there are none (issue #2269). A search or a new read that takes a ticked
  item from its pane drops the tick for good, and a status line under that pane's search
  box says how many were dropped until the next tick, untick, or move in that pane:
  `1 ticked item left the list, so it was unticked.`, or, with their number,
  `2 ticked items left the list, so they were unticked.` It is the user group
  page's component and its rule (`identity-and-access.md`, IAM-GROUP-15). \
  Enforced in: `frontend/src/components/ui/TransferList.tsx` (`usePane`, `moveText`, `droppedText`) \
  Pinned by: `frontend/src/test/components/TransferList.test.tsx` (`a ticked item that a new read takes from the list is not moved, and comes back not ticked`, `the pane says how many ticks were dropped, until the next tick or move there`); `frontend/src/test/pages/transferListSearch.test.tsx` (`sends only the ticked item the search still lists`, `sends nothing when the search hides the only ticked item, and it is not ticked when it is back`)
- **INV-GRP-23.** After an add of devices or of user groups that failed, the device group
  page reads the group again, and the list of devices or of user groups it offers, so an
  item deleted meanwhile is no longer offered once those reads land; the message does not
  wait for them. In the refusal's sentence each id the available pane offered is written
  as the name shown there, isolated (`Devices not found: Switch 3`, INV-GRP-7), and the
  add's ticks stay on what is still listed, by the user group page's rule
  (`identity-and-access.md`, IAM-GROUP-16; issue #2333). A user group's id is not checked
  (INV-GRP-9), so a grant to a deleted user group is stored, not refused, and no refusal
  of that add names an id. With no usable answer the message says that the items may have
  been added, or assigned, until dismissed (issue #2489). \
  Enforced in: `frontend/src/api/deviceGroups.ts` (`useBulkAddDevices`, `useBulkAddUserGroups`); `frontend/src/pages/admin/DeviceGroupDetailPage.tsx` (`handleAddDevices`, `handleAddPermissions`); `frontend/src/lib/refusedAdd.ts` (`toastFailedAdd`); `frontend/src/components/ui/TransferList.tsx` (`moveOnceTaken`) \
  Pinned by: `frontend/src/test/pages/refusedAdd.test.tsx` (`%s says that the items may have been added, until dismissed, and shows what is stored`); `frontend/src/test/pages/refusedAdd.test.tsx` (`names the refused item, drops it from the list, and keeps the rest ticked for a second press`, `with a failure that names nothing, shows its fallback and still reads again and keeps the rest ticked`)

**Out of scope.** User groups and their membership are the auth service's
(`identity-and-access.md`). Cabling's device-group boundary check on connections calls
the by-device lookup (`topology.md`).

### 8.10 Driver packages

**What it does.** An admin uploads a driver package (a zip or gzipped tar archive) and
says what kind of equipment it drives; templates then point at it, and execution
downloads it to talk to devices.

**Surfaces.** User interface `frontend/src/pages/admin/DriversPage.tsx` (upload, list,
download, delete); routes under `/drivers`. The package format is in
[DRIVERS.md](../DRIVERS.md); loading and running a package is `device-configuration.md`'s.

**Rules.**

- **INV-DRV-1.** Any signed-in user may list and read driver packages. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`get_drivers`, `get_driver_by_id`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_user_can_list_drivers`, `test_user_can_get_driver`)
- **INV-DRV-2.** Download returns the stored archive bytes; execution downloads through
  the internal route. Both name the package's file name in `Content-Disposition` as
  Starlette's `FileResponse` does: `attachment; filename="<name>"` when URL quoting
  leaves the name as it is, else `attachment; filename*=utf-8''<percent-encoded UTF-8>`
  (RFC 6266), so a file name with a character outside latin-1, which an upload takes,
  downloads; before issue #1803 such a header could not be encoded and both routes
  answered 500. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`download_driver_file`, `download_driver_file_internal`, `_attachment`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_download_driver`, `test_internal_download_driver`, `test_internal_download_driver_bad_token`); `services/inventory/tests/test_driver_storage_consistency.py` (`test_both_download_routes_name_any_stored_file_name_in_their_header`)
- **INV-DRV-17.** Any signed-in user may download a package (recorded in
  [ROLES.md](../ROLES.md), Driver Management); the answer is an attachment named after
  the package's file name, with content type `application/zip` for a `.zip` name and
  `application/gzip` otherwise. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`download_driver_file`) \
  Pinned by: none
- **INV-DRV-18.** A file replacement re-reads both capability flags from the new
  archive and records the replacing admin as `uploaded_by`. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`replace_driver_file`) \
  Pinned by: none
- **INV-DRV-3.** The file name must end in `.zip` or `.tar.gz` (case-insensitive) and
  may not contain `/`, `\`, `..`, or start with `~`; otherwise 422. A file name holding
  a NUL character, on an upload or a file replacement, answers 422 `Invalid file name:
  a NUL character is not allowed` before anything is stored: the name is stored in
  `driver_packages.filename` and `storage_key` (text columns PostgreSQL refuses a NUL
  in) and used as a path, which the operating system refuses with one; before issue
  #1764 it answered 500. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`_validate_filename`, `ALLOWED_EXTENSIONS`, `FILENAME_NUL_DETAIL`) \
  Pinned by: `services/inventory/tests/test_driver_service_unit.py` (`test_validate_filename_zip`, `test_validate_filename_tar_gz`, `test_validate_filename_invalid`, `test_validate_filename_rejects_path_traversal`); `services/inventory/tests/test_drivers.py` (`test_create_driver_invalid_extension`); `services/inventory/tests/test_refusal_wording.py` (`test_a_driver_upload_with_a_traversal_file_name_answers_its_fixed_422`); `services/inventory/tests/test_request_text_nul.py` (`test_a_driver_file_name_holding_a_nul_is_a_422_and_stores_nothing`, `test_the_hand_built_upload_reaches_the_file_name_check_as_written`)
- **INV-DRV-4.** A file larger than `DRIVER_MAX_SIZE_BYTES` (default 10 MB) answers 422
  `File too large: max <N> bytes`. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`create_driver`, `replace_driver_file`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_create_driver_exceeds_size_limit`); `services/inventory/tests/test_driver_service_unit.py` (`test_replace_driver_file_too_large`)
- **INV-DRV-5.** The connection type must be one of `Management`, `Layer 1 Switch`,
  `Layer 2 Switch`, `Layer 3 Switch`, or `Hypervisor`; otherwise 422. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`_validate_connection_type`); `services/inventory/app/models/driver_package.py` (`ConnectionType`, `VALID_CONNECTION_TYPES`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_create_driver_each_connection_type`, `test_create_driver_invalid_connection_type`)
- **INV-DRV-6.** A package's identity for caching is the SHA256 of the uploaded bytes,
  stored with the size and the uploader's username. The archive content itself is not
  validated at upload. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`create_driver`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_create_driver`); `services/inventory/tests/test_driver_service_unit.py` (`test_create_driver_success`)
- **INV-DRV-7.** `supports_dry_run` and `supports_vrf` are read from a top-level
  `driver_metadata.json` in the archive and are false unless the file declares them;
  an unreadable archive, a missing or malformed file, or a non-object value reads as
  false. In a `.tar.gz` the entry read is the last one of that name, the one
  execution's extraction leaves on disk, and only a regular file is read: a last entry
  of that name that is not a regular file (a directory or a link) reads as no metadata;
  at load execution reads the extracted file, so it reads a link's target, and the two
  can disagree. The read is bounded
  (issue #1180): a `driver_metadata.json` larger than
  `MAX_DRIVER_METADATA_BYTES` (1 MiB), by its declared size (zip `file_size`, tar
  `size`) or by what a capped read of at most that many bytes plus one returns, is
  refused with 422 `driver_metadata.json is larger than 1048576 bytes; nothing was
  stored`, and a `.tar.gz` is opened through `herd_common.bounded_tar.open_bounded_tar`,
  so a pax extended header or GNU long name over `MAX_TAR_READ_BYTES` (1 MiB) is
  refused at its header block, before it is read into memory (issue #1279), with 422 `Driver package has a tar header
  record over 1048576 bytes (a pax extended header or GNU long name); nothing was
  stored` (the execution-side rule is CFG-LOAD-3). Since issue #1649 the tar is walked
  through `herd_common.bounded_tar.BoundedTarWalk` with `DRIVER_PACKAGE_CEILINGS`, the
  ceilings execution's extraction walks with, fixed constants with no setting; the
  walk holds one member at a time (the read opens only regular files, so tarfile never
  reads ahead here) and reads to the end of the archive, so the ceilings apply before
  and after the metadata entry. A package past one is refused with a fixed 422: more
  than 10,000 entries
  (`Driver package has more than 10000 entries; nothing was stored`); more than
  104,857,600 bytes of decompressed stream, header blocks, extended headers, member
  data, and padding all counted, and a backward seek counted as every byte from the
  start of the stream to its target
  (`Driver package has more than 104857600 bytes uncompressed, headers and padding included; nothing was stored`);
  more than 1,048,576 bytes of pax extended headers and GNU long names in front of one
  member
  (`Driver package has more than 1048576 bytes of pax extended headers and GNU long names in front of one member; nothing was stored`);
  more than 4,096 bytes of pax global headers in the archive
  (`Driver package has more than 4096 bytes of pax global headers; nothing was stored`);
  a member read while the pax global headers hold a `size` record, at that member's
  header block
  (`Driver package has a pax global header that sets a member size, which is not supported; nothing was stored`);
  or a sparse member of any GNU format
  (`Driver package has a sparse member, which is not supported; nothing was stored`).
  Both header ceilings count each header's declared size rounded up to the 512-byte
  block; a single extended header over `MAX_TAR_READ_BYTES` keeps the refusal above.
  Each refusal comes at the header, read, or seek that passes its ceiling, before the
  stream moves past it. All of these refusals happen before the file is stored, on
  create and on file replace, so a refused replace leaves the stored file and the row
  unchanged. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`_parse_driver_metadata`, `_read_tar_metadata`, `_read_tar_member`, `_read_metadata_bytes`, `tar_ceiling_detail`, `MAX_DRIVER_METADATA_BYTES`, `create_driver`, `replace_driver_file`); `services/common/herd_common/bounded_tar.py` (`BoundedTarWalk`, `DRIVER_PACKAGE_CEILINGS`, `TarCeilings`, `TarCeilingError`, `ceiling_text`) \
  Pinned by: `services/inventory/tests/test_driver_service_unit.py` (`test_create_driver_persists_the_declared_capability_flags`, `test_parse_driver_metadata_malformed_json_reads_as_empty`, `test_parse_driver_metadata_corrupt_zip_reads_as_empty`, `test_parse_driver_metadata_non_dict_metadata_reads_as_empty`, `test_the_two_capability_flags_are_read_independently`); `services/inventory/tests/test_driver_archive_ceilings.py` (`test_a_package_past_a_ceiling_is_refused_on_upload_and_nothing_is_stored`, `test_a_package_past_a_ceiling_on_file_replace_leaves_the_stored_file`, `test_a_refused_package_is_read_no_further_than_its_ceiling`, `test_a_global_size_record_is_refused_at_upload`, `test_the_stream_ceiling_stops_the_read_at_100_mib`, `test_a_member_declaring_a_terabyte_is_refused_before_the_read_passes_over_it`, `test_a_package_at_every_ceiling_uploads_with_its_flags`, `test_one_entry_past_the_ceiling_is_refused_even_after_the_metadata`, `test_the_read_holds_one_member_at_a_time`, `test_the_last_entry_of_the_name_is_the_one_read`, `test_a_last_entry_over_the_bound_is_refused_after_a_small_one`, `test_a_link_named_driver_metadata_reads_as_no_metadata`, `test_a_link_named_driver_metadata_is_passed_over_by_a_later_file`, `test_a_truncated_package_uploads_with_its_flags_closed`, `test_a_package_gzipped_twice_uploads_with_its_flags_closed`); `services/common/tests/test_bounded_tar_walk.py` (`test_the_driver_package_ceilings_are_the_documented_values`, `test_each_ceiling_has_a_fixed_text_naming_it_and_its_value`, `test_a_global_size_record_is_refused`, `test_a_backward_seek_is_charged_as_a_rewind`, `test_the_walk_holds_one_member_at_a_time`); `tests/integration/test_driver_archive_ceilings.py` (`test_packages_past_a_ceiling_are_refused_and_inventory_stays_up`); `services/inventory/tests/test_driver_metadata_bounds.py` (`test_metadata_bound_is_the_documented_constant_and_fits_the_tar_read_bound`, `test_oversized_metadata_is_refused_and_nothing_is_stored`, `test_metadata_exactly_at_the_bound_still_uploads`, `test_oversized_metadata_on_file_replace_leaves_the_stored_file`, `test_a_large_declared_size_is_refused_before_it_is_decompressed`, `test_an_entry_holding_more_than_it_declares_is_refused_by_the_read_cap`, `test_a_real_zip_understating_its_entry_decompresses_only_up_to_the_read_cap`, `test_a_tar_header_record_over_the_read_bound_is_refused_at_upload`, `test_a_tar_header_record_over_the_read_bound_is_never_read_into_memory`, `test_a_pax_header_under_the_read_bound_still_uploads`, `test_malformed_metadata_still_uploads_with_flags_closed`)
- **INV-DRV-8.** A package name is unique; a duplicate answers 409
  `Driver with name '<name>' already exists`. Only a unique violation (SQLSTATE 23505,
  through `db_refusal.sqlstate_of`) is that 409, on an upload and on a metadata update;
  any other refusal propagates, a 500 (issue #1829). A package another request deleted
  between the upload's commit and its read-back (`db_refusal.read_committed`) answers
  404 `Driver package not found`. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`create_driver`, `update_driver`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_create_driver_duplicate_name`); `services/inventory/tests/test_driver_service_unit.py` (`test_create_driver_duplicate_name`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_refusal_that_is_not_a_unique_violation_is_never_answered_as_one`, `test_a_unique_violation_keeps_its_documented_answer`, `test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`)
- **INV-DRV-9.** The archive is stored under `<driver id>/<file name>` before the row is
  committed, and a refusal at that commit, a duplicate name or any other, deletes it
  again (a failed delete is ignored). \
  Enforced in: `services/inventory/app/services/driver_service.py` (`create_driver`) \
  Pinned by: none
- **INV-DRV-10.** A metadata update may change the name, description, and connection
  type (validated as INV-DRV-5); a name clash answers 409. It changes only the fields
  its body names: an omitted field is kept, and an explicit null clears the
  description (a null name or connection type is INV-COL-5; issue #1654: the null
  used to be ignored, so a description could not be cleared). A package another
  request deleted after the update read it answers 404 `Driver package not found`:
  the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back after the commit (`db_refusal.read_committed`) finds none (issue #1829), as a port update answers (INV-PORT-7). \
  Enforced in: `services/inventory/app/services/driver_service.py` (`update_driver`); `services/inventory/app/routers/drivers.py` (`update_driver_metadata`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_update_driver_metadata`, `test_update_driver_connection_type`, `test_update_driver_duplicate_name`, `test_update_driver_explicit_null_description_clears_it`, `test_update_driver_omitted_description_is_kept`); `services/inventory/tests/test_driver_service_unit.py` (`test_update_driver_invalid_connection_type`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`)
- **INV-DRV-25.** A driver's `name` is at most 255 characters on an upload (a form
  field) and on a metadata update: it is written to `driver_packages.name`
  (`varchar(255)`), which PostgreSQL holds to its width (SQLSTATE 22001). A longer
  name answers 422 with one item `{"type": "string_too_long", "loc": ["body", "name"],
  "msg": "String should have at most 255 characters"}`; a name of exactly 255
  characters is taken, and a blank one is refused (INV-COL-8). An uploaded file name, on an upload and on a file replacement,
  has two judges, and the router checks each before the archive is read, so nothing is
  stored, written, or replaced on a refusal. The column: it is written to `filename`
  (`varchar(255)`), and a longer one answers 422 `Invalid file name: at most 255
  characters`. The store: it is the last component of the archive's storage key
  (`<driver id>/<file name>`, or `<driver id>/<32 hex>/<file name>` after a replace,
  INV-DRV-12), and local storage first writes it as `.<file name>.<16 hex>.tmp` in a
  directory whose names hold 255 bytes, so a file name of more than 233 bytes in UTF-8
  answers 422 `Invalid file name: at most 233 bytes in UTF-8, the most the driver
  store holds in a file name`; the 233 is `app.storage.FILE_NAME_MAX_BYTES`, the
  component limit less the temporary name's own 22 bytes. MinIO holds each
  `/`-separated segment of an object name to 255 bytes and the whole name to 1024
  (its documented thresholds), so every file name within the bound fits there too;
  the bound is the same whichever store is configured. A character is at least one
  byte, so the byte bound is the tighter: the character check answers only a name
  past both. A file name of exactly 233 bytes, ASCII or multi-byte, is stored,
  replaced, and downloads. The key fits `storage_key` (`varchar(512)`): it is at most
  70 characters longer than the file name. Before issue #1803 a name or file name
  longer than its column stored the archive, met the refusal at the commit, and
  answered 500 with the archive left in the store, and a file name of 234 to 255 bytes
  answered 500 from the local write. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`create_new_driver`, `replace_driver_file_endpoint`, `_bounded_filename`, `FILENAME_TOO_LONG_DETAIL`, `FILENAME_TOO_MANY_BYTES_DETAIL`); `services/inventory/app/storage.py` (`FILE_NAME_MAX_BYTES`, `PATH_COMPONENT_MAX_BYTES`, `_temporary_name`); `services/inventory/app/schemas/driver_package.py` (`DriverUpdate`); `services/inventory/app/models/driver_package.py` (`NAME_MAX_LENGTH`, `FILENAME_MAX_LENGTH`, `STORAGE_KEY_MAX_LENGTH`); `services/common/herd_common/column_text.py` (`column_text`, `written_to`, `classification_problems`) \
  Pinned by: `services/inventory/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_driver_update_name_at_its_column_length_passes_and_one_more_is_refused`, `test_a_driver_upload_whose_name_is_one_past_its_column_is_a_422_and_stores_nothing`, `test_a_driver_rename_one_past_its_column_is_a_422`, `test_a_driver_file_name_one_past_its_column_is_a_422_and_stores_nothing`, `test_a_driver_whose_name_is_at_its_column_length_is_stored_and_replaced`, `test_the_file_name_bound_leaves_room_for_the_storage_key`); `services/inventory/tests/test_driver_storage_consistency.py` (`test_the_file_name_bound_is_the_component_limit_less_the_temporary_name`, `test_a_file_name_at_the_bound_is_uploaded_and_replaced_and_downloads`, `test_a_file_name_one_byte_past_the_bound_is_refused_alike_by_upload_and_replace`); `services/inventory/tests/test_driver_bounds_live_pg.py` (`test_a_driver_name_or_file_name_one_past_its_column_is_a_422_with_no_statement`, `test_postgres_takes_a_package_at_the_column_length_and_refuses_one_more`)
- **INV-DRV-24.** An upload leaves the package's `modified_by` null; a metadata update
  records the caller's id as `modified_by`, and an update that changes a stored value
  advances `updated_at`. \
  Enforced in: `services/inventory/app/routers/drivers.py` (`update_driver_metadata`); `services/inventory/app/services/driver_service.py` (`create_driver`, `update_driver`); `services/inventory/app/models/driver_package.py` (`DriverPackage`) \
  Pinned by: `services/inventory/tests/test_device_audit.py` (`test_template_driver_and_hypervisor_updates_stamp_the_editor`)
- **INV-DRV-11.** Changing a package's connection type re-checks the templates that use
  it against INV-TPL-13: a change to `Hypervisor` while a device template uses the
  package answers 409 `Cannot change connection_type: device templates use this driver,
  and device templates cannot use a Hypervisor-type driver`, and a change away from
  `Hypervisor` while a dynamic template uses it answers 409 `Cannot change
  connection_type: dynamic templates use this driver, and dynamic templates require a
  Hypervisor-type driver`. Nothing is changed on a refusal. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`update_driver`, `_assert_templates_allow_connection_type`) \
  Pinned by: `services/inventory/tests/test_dynamic_templates.py` (`test_update_driver_used_by_device_template_to_hypervisor_is_409`, `test_update_recipe_used_by_dynamic_template_to_non_hypervisor_is_409`, `test_update_driver_connection_type_within_contract_still_succeeds`); `services/inventory/tests/test_driver_service_unit.py` (`test_driver_checks_read_only_the_templates_of_that_driver`)
- **INV-DRV-12.** Replacing the file stores the new archive under a key of its own,
  `<driver id>/<32 random hex digits>/<file name>` (issue #1811), so it never
  overwrites the archive the row names, even under the same file name or the same
  bytes; its last path component is the file name alone, as an upload's is, so a file
  name an upload can store a replace can store too, and one longer than the store
  holds is refused by both with the same 422 (INV-DRV-25). Then one UPDATE
  writes every column the replace owns (key, file name, size, SHA256, uploader, and
  both capability flags) only while the row still has the key this request read: a
  compare-and-swap, with no row lock held over the upload. When it matches no row,
  nothing is committed, the new archive is deleted again, and the replace answers 404
  `Driver package not found` when the driver is gone and 409 `Driver file was replaced
  by another request during this upload; this file was not applied, upload it again`
  when another replace committed first; so one row never mixes two uploads. After the
  commit the old archive is deleted. Until the commit the row names the old archive,
  which is still stored with the bytes its SHA256 describes. A failed UPDATE, and a
  commit the database refuses (a constraint, or a value it will not store), answer
  500 and delete the new archive again; a commit that fails any other way (a lost
  connection, whose outcome is unknown) answers 500 and keeps both archives, so
  whichever the row names is stored, and logs a warning with action
  `driver_archive_kept`. A delete that fails, of the old archive after the commit or
  of the new one after a refusal, leaves that archive as an orphan and logs a warning
  with action `driver_archive_orphaned`. Both warnings carry the driver id and the
  error's class name only, never a key, a file name, or the error's text. On local
  storage a deleted replacement archive's `<32 hex>` directory is removed with it
  when empty (it belongs to that one archive); a top-level `<driver id>` directory is
  kept. The row's key is read as stored, so a row from before #1811, on an upload's
  `<driver id>/<file name>` key, downloads, replaces, and deletes the same way, with no
  migration. A download reads the row before it reads the archive, so one that read
  the row just before a replacement committed can find the old archive already
  deleted and answer 500; a retry reads the new row. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`replace_driver_file`, `replacement_storage_key`, `DRIVER_FILE_CHANGED_DETAIL`, `_remove_archive`, `_log_kept_archives`); `services/inventory/app/storage.py` (`delete_object`, `_remove_own_directory`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_replace_driver_file`); `services/inventory/tests/test_driver_service_unit.py` (`test_replace_driver_file_success`, `test_replace_driver_file_swallows_delete_error_for_old_key`); `tests/integration/test_driver_flow.py` (`test_replace_driver_file_updates_sha256`); `services/inventory/tests/test_driver_storage_consistency.py` (`test_a_replace_moves_the_row_to_a_new_key_and_removes_the_old_archive`, `test_the_old_archive_is_still_stored_when_the_replace_commits`, `test_every_replace_stores_under_a_fresh_key_even_for_the_same_bytes`, `test_a_refused_replace_leaves_the_row_on_its_archive_and_removes_the_new_one`, `test_a_replace_commit_of_unknown_outcome_keeps_both_archives_and_logs`, `test_each_replace_removes_the_archive_the_previous_one_stored`, `test_an_old_archive_that_cannot_be_removed_after_a_replace_is_logged_by_class_only`, `test_a_new_archive_that_cannot_be_removed_after_a_refused_replace_is_logged`, `test_a_file_name_at_the_bound_is_uploaded_and_replaced_and_downloads`, `test_a_file_name_one_byte_past_the_bound_is_refused_alike_by_upload_and_replace`, `test_overlapping_replaces_never_mix_two_uploads_in_one_row`, `test_a_replace_overlapping_a_delete_answers_404_and_stores_nothing`); `services/inventory/tests/test_driver_archive_races_live_pg.py` (`test_overlapping_replaces_never_mix_two_uploads_in_one_row`, `test_a_replace_that_read_the_row_before_a_delete_answers_404_and_stores_nothing`); `services/inventory/tests/test_driver_storage_offload.py` (`test_file_replace_parses_stores_and_deletes_off_the_event_loop`)
- **INV-DRV-13.** A package any template references cannot be deleted (409
  `Cannot delete driver: templates still reference it`). Otherwise one DELETE removes
  the row and returns the key it held at that moment, the commit follows, and only
  after the commit is that archive deleted (issue #1811): the archive the row named
  when it was deleted, so a replace committed after this request read the row loses
  no archive to it. A template committed by another request after the reference count
  makes PostgreSQL's foreign key refuse the row delete (at the statement or the
  commit); that answers the same 409. Only a foreign-key refusal (SQLSTATE 23503,
  through `db_refusal.sqlstate_of`) is that 409 (issue #1829). A DELETE that matches no row (another delete
  committed first) answers 404 `Driver package not found`. Any other failure answers
  500; when the DELETE or the commit failed with nothing committed, the row and its
  archive stay and the driver still downloads, and a commit of unknown outcome keeps
  the archive and logs a warning with action `driver_archive_kept`. An archive delete
  that fails after the commit leaves the archive as an orphan and logs a warning with
  action `driver_archive_orphaned`; the delete still answers 204. Both warnings carry
  the driver id and the error's class name only. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`delete_driver`, `DRIVER_IN_USE_DETAIL`, `_remove_archive`, `_log_kept_archives`) \
  Pinned by: `services/inventory/tests/test_drivers.py` (`test_delete_driver_referenced_by_template`, `test_delete_driver`); `services/inventory/tests/test_driver_service_unit.py` (`test_delete_driver_swallows_storage_delete_error`, `test_driver_checks_read_only_the_templates_of_that_driver`); `services/inventory/tests/test_driver_storage_offload.py` (`test_a_driver_referenced_by_a_template_is_refused_before_any_storage_call`); `services/inventory/tests/test_driver_storage_consistency.py` (`test_a_delete_commits_the_row_delete_before_it_removes_the_archive`, `test_a_refused_row_delete_answers_the_in_use_409_and_keeps_row_and_archive`, `test_a_row_delete_refused_for_another_reason_answers_500_and_keeps_row_and_archive`, `test_a_failed_row_delete_answers_500_and_keeps_row_and_archive`, `test_a_delete_commit_of_unknown_outcome_keeps_the_archive_and_logs`, `test_an_archive_that_cannot_be_removed_after_a_delete_is_logged_by_class_only`, `test_each_replace_removes_the_archive_the_previous_one_stored`, `test_a_delete_overlapping_a_replace_removes_the_archive_the_row_named_last`); `services/inventory/tests/test_driver_archive_races_live_pg.py` (`test_a_template_committed_after_the_count_makes_the_delete_answer_409_and_keep_both`, `test_a_delete_that_read_the_row_before_a_replace_removes_the_replacement`)
- **INV-DRV-14.** Storage is MinIO when `MINIO_ENDPOINT` is set (the bucket is created
  at startup when missing) and the local directory `DRIVER_STORAGE_PATH` otherwise. \
  Enforced in: `services/inventory/app/storage.py` (`init_storage`) \
  Pinned by: `services/inventory/tests/test_storage.py` (`test_init_storage_local_backend`, `test_init_storage_minio_backend`, `test_init_storage_minio_bucket_exists`)
- **INV-DRV-15.** On local storage every read, write, and delete refuses a key that
  resolves outside the storage root. \
  Enforced in: `services/inventory/app/storage.py` (`_resolve_local`) \
  Pinned by: `services/inventory/tests/test_storage.py` (`test_upload_local_rejects_traversal_key`, `test_download_local_rejects_traversal_key`, `test_delete_local_rejects_traversal_key`)
- **INV-DRV-19.** A driver upload, file replacement, download, or delete does its
  blocking work off the event loop (issue #1327): the upload's SHA256, the
  `driver_metadata.json` read, and every storage write, read, and delete (a MinIO round
  trip or a local file operation) run in a worker thread, one of the storage threads of
  INV-DRV-22, so the service answers other requests, `GET /health` among them, while
  one is in flight. A 422 refusal raised by the metadata read in the worker reaches the
  caller unchanged, and nothing is stored. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`_inspect_package`, `create_driver`, `replace_driver_file`, `download_driver`, `delete_driver`); `services/inventory/app/storage.py` (`run_on_storage_thread`) \
  Pinned by: `services/inventory/tests/test_driver_storage_offload.py` (`test_driver_upload_hashes_parses_and_stores_off_the_event_loop`, `test_a_refused_oversized_metadata_upload_still_parses_off_the_event_loop`, `test_duplicate_name_cleanup_delete_runs_off_the_event_loop`, `test_file_replace_parses_stores_and_deletes_off_the_event_loop`, `test_both_download_routes_read_storage_off_the_event_loop`, `test_driver_delete_removes_the_object_off_the_event_loop`, `test_health_answers_while_a_driver_upload_is_blocked_in_storage`)
- **INV-DRV-22.** The work of INV-DRV-19 runs on inventory's own pool of
  `DRIVER_STORAGE_THREADS` (4) storage threads, never on asyncio's default executor,
  where `loop.getaddrinfo` resolves the names of new database and NATS connections
  (issue #1416). A call sees its caller's context variables. At most four such calls
  run at once; another waits for a thread, with no bound on the wait, and one
  cancelled while it waits never runs. A stalled
  object store can hold those four threads, and the up to `MINIO_PART_THREADS` (3)
  threads the MinIO client starts for each multipart upload in addition to them, and
  so delay other driver uploads, replacements, downloads, and deletes, but not name
  resolution, the event loop, or any other worker thread. A replacement keeps its
  pooled database connection while it stores the new archive; create and download
  hold none (a download gives its connection back before it waits for a storage
  thread), and neither does an archive delete after a commit (a replacement's or a
  delete's), since the commit gives the connection back. When the app stops, the pool is shut down: a call still waiting
  for a thread is cancelled and never runs, and the shutdown does not wait for a
  running call. \
  Enforced in: `services/inventory/app/storage.py` (`DRIVER_STORAGE_THREADS`, `storage_executor`, `run_on_storage_thread`, `shutdown_storage_executor`, `MINIO_PART_THREADS`); `services/inventory/app/services/driver_service.py` (`create_driver`, `replace_driver_file`, `download_driver`, `delete_driver`); `services/inventory/app/main.py` (`lifespan`) \
  Pinned by: `services/inventory/tests/test_driver_storage_threads.py` (`test_the_storage_pool_is_its_own_and_sized_by_the_named_constant`, `test_storage_calls_run_at_most_the_bound_at_once_and_leave_name_resolution_free`, `test_an_error_raised_on_a_storage_thread_reaches_the_caller_unchanged`, `test_the_callers_context_variables_reach_the_storage_call`, `test_a_call_cancelled_while_it_waits_for_a_thread_never_runs`, `test_downloads_waiting_on_storage_hold_no_database_connection_and_respect_the_bound`, `test_a_create_waiting_on_storage_holds_no_database_connection`, `test_app_shutdown_cancels_queued_storage_calls_and_does_not_wait_for_running_ones`)
- **INV-DRV-23.** On MinIO, a connect gives up after `MINIO_CONNECT_TIMEOUT_SECONDS`
  (15), and a request is sent under the same timeout: over plain HTTP
  (`MINIO_USE_SSL=false`, the default) a whole request body (one part, at most 5 MiB)
  must be sent within it, about 341 KiB/s for a 5 MiB part however steadily the store
  takes it, and over TLS it applies to each send. A wait for the next bytes of an
  answer gives up after `MINIO_READ_TIMEOUT_SECONDS` (30). A GET, HEAD, PUT, or
  DELETE that fails that way or is answered 500, 502, 503, or 504 is tried again at
  most `MINIO_RETRIES` (2) times, 0 s and then 0.4 s apart, with no wait a Retry-After
  header names; a POST (the start or the completion of a multipart upload) is tried
  again only when its connection fails (issue #1416). Those are the bounds of one
  request. A storage call is one request, except an upload over 5 MiB, which the
  MinIO client sends as a multipart upload: a POST to start it, its parts of 5 MiB, the last one smaller, as
  parallel PUTs, a POST to complete it, and, after a failure once it has started, a
  DELETE to abort it. Against a store that accepts connections and never answers, a
  download or a delete ends within 90.4 s (three 30 s attempts and the 0.4 s backoff);
  an upload of at most 5 MiB ends within 135.4 s over plain HTTP (three attempts of a
  body send of at most 15 s and a 30 s wait, and the 0.4 s backoff); a download whose answer stops after its headers
  ends 30 s after its last bytes (a body read is not tried again); and a multipart
  upload ends within 30 s when its start goes unanswered, within about 226 s when the
  start is answered and its parts are not (the parts' 135.4 s, then the abort's
  90.4 s) at the default `DRIVER_MAX_SIZE_BYTES` (two parts; with more than three, the
  parts go in rounds), and about 120 s after its parts are stored when its completion goes
  unanswered (30 s, then the abort's 90.4 s). Apart from a body send over plain HTTP,
  the bounds are on each wait for progress, not on a whole transfer. Execution's
  internal download client (`download_driver_package`) gives up after 30 s without
  an answer, before inventory's retries end; inventory's call still runs to its own
  bound on its storage thread. The pool keeps up to `MINIO_POOL_CONNECTIONS` (16)
  connections, every storage thread's own request plus its upload's three part
  threads, so concurrent multipart uploads never discard a connection. These are
  named constants, not settings. The failure answers as
  INV-DRV-20 and section 10 say. \
  Enforced in: `services/inventory/app/storage.py` (`_minio_http_client`, `init_storage`, `upload_object`, `MINIO_CONNECT_TIMEOUT_SECONDS`, `MINIO_READ_TIMEOUT_SECONDS`, `MINIO_RETRIES`, `MINIO_RETRY_STATUSES`, `MINIO_PART_THREADS`, `MINIO_POOL_CONNECTIONS`); `services/execution/app/services/driver_loader.py` (`download_driver_package`) \
  Pinned by: `services/inventory/tests/test_driver_storage_threads.py` (`test_the_minio_client_sends_through_a_pool_with_the_named_bounds`, `test_a_store_that_never_answers_is_given_up_after_the_retries`, `test_a_long_retry_after_is_not_waited_out`, `test_over_plain_http_a_whole_body_send_must_end_within_the_connect_timeout`, `test_each_request_of_a_storage_call_is_tried_as_its_method_allows`, `test_concurrent_multipart_uploads_never_overflow_the_connection_pool`)
- **INV-DRV-20.** A committed driver row always names an archive that is stored and
  holds the bytes its SHA256 describes, with that archive's size, file name, and
  capability flags (issue #1811); a failure or a race at any step may leave an orphan
  archive, never a row without its archive or a row describing other bytes. So the
  archive is stored before the row changes, a replace writes the row only by the
  compare-and-swap of INV-DRV-12, and an archive is deleted only once no committed row
  names it: a storage failure on create answers 500 and commits no row; a
  duplicate-name refusal of the create's commit deletes the archive it stored
  (INV-DRV-9); a storage failure on file replace answers 500 and leaves the row naming
  the old archive, which is still stored and still downloads; the replace's commit and
  the old archive's delete are ordered as INV-DRV-12 says, and the delete's as
  INV-DRV-13 says. \
  Enforced in: `services/inventory/app/services/driver_service.py` (`create_driver`, `replace_driver_file`, `delete_driver`) \
  Pinned by: `services/inventory/tests/test_driver_storage_consistency.py` (`test_a_storage_failure_on_create_commits_no_row`, `test_a_storage_failure_on_replace_leaves_the_row_on_the_old_archive`, `test_a_refused_replace_leaves_the_row_on_its_archive_and_removes_the_new_one`, `test_a_replace_commit_of_unknown_outcome_keeps_both_archives_and_logs`, `test_a_refused_row_delete_answers_the_in_use_409_and_keeps_row_and_archive`, `test_a_failed_row_delete_answers_500_and_keeps_row_and_archive`, `test_overlapping_replaces_never_mix_two_uploads_in_one_row`, `test_a_delete_overlapping_a_replace_removes_the_archive_the_row_named_last`); `services/inventory/tests/test_driver_archive_races_live_pg.py` (`test_a_template_committed_after_the_count_makes_the_delete_answer_409_and_keep_both`, `test_overlapping_replaces_never_mix_two_uploads_in_one_row`, `test_a_delete_that_read_the_row_before_a_replace_removes_the_replacement`)
- **INV-DRV-21.** On local storage a write replaces the object atomically (issue
  #1327 review): the bytes go to a dot-prefixed `.tmp` file in the same directory,
  which is renamed onto the key, so a read concurrent with any number of writes of the
  same key returns exactly one complete version, never a truncated or mixed one, and a
  failed write leaves the previous object and no temporary file. The temporary name
  ends in `.tmp`, so it can never be a package file name (INV-DRV-3). \
  Enforced in: `services/inventory/app/storage.py` (`upload_object`, `_write_local_atomically`) \
  Pinned by: `services/inventory/tests/test_storage_atomic_write.py` (`test_concurrent_readers_of_one_key_always_get_one_complete_version`, `test_a_reader_holding_the_file_open_keeps_the_version_it_opened`, `test_a_failed_write_leaves_the_old_object_and_no_temporary_file`, `test_a_failed_first_write_leaves_nothing_behind`, `test_the_temporary_name_can_never_be_a_driver_storage_key`)
- **INV-DRV-16.** The drivers page requires a name, a connection type (Hypervisor
  included), and a file before it uploads, and shows the
  server's detail on a refusal. \
  Enforced in: `frontend/src/pages/admin/DriversPage.tsx` (`DriversPage`, `CONNECTION_TYPES`) \
  Pinned by: `frontend/src/test/pages/DriversPage.test.tsx` (`upload validates name required`, `upload validates connection type required`, `upload validates file required`, `upload select offers the Hypervisor connection type`, `surfaces the server detail message when upload fails`)

**Out of scope.** The Draft with AI panel (`ai-features.md`); extracting a published
config schema and the config-schema route (`device-configuration.md`).

### 8.11 Hypervisor registry

**What it does.** An admin registers each virtualization host that dynamic templates
can create instances on, with a reference to a stored credential rather than the
credential itself.

**Surfaces.** User interface `frontend/src/pages/admin/HypervisorsPage.tsx`; routes
under `/hypervisors`.

**Rules.**

- **INV-HYP-1.** Every user-facing hypervisor route, reads included, is admin-only. \
  Enforced in: `services/inventory/app/routers/hypervisors.py` (`get_hypervisors`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_user_cannot_list_hypervisors`, `test_user_cannot_create_hypervisor`)
- **INV-HYP-13.** The hypervisor list is ordered newest first by `created_at`, and
  hypervisors created at the same instant by id ascending, so `skip` and `limit` pages
  never overlap or skip (issue #1589). \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`list_hypervisors`) \
  Pinned by: `services/inventory/tests/test_list_order_tiebreak.py` (`test_hypervisors_list_breaks_created_at_ties_by_id`); `services/inventory/tests/test_list_bounds.py` (`test_a_skip_and_limit_walk_returns_every_row_once_in_order`, `test_a_call_without_skip_or_limit_answers_the_first_fifty_rows`)
- **INV-HYP-2.** A hypervisor name is unique (409
  `Hypervisor with name '<name>' already exists`); the type is free text. A
  hypervisor another request deleted between the create's commit and its read-back
  (`db_refusal.read_committed`) answers 404 `Hypervisor not found`, never a 500 (issue
  #1829). \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`create_hypervisor`, `update_hypervisor`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_create_hypervisor_duplicate_name_409`, `test_create_hypervisor`); `services/inventory/tests/test_refusal_wording.py` (`test_a_taken_name_answers_409_naming_it`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_between_its_create_commit_and_its_read_back_answers_404`)
- **INV-HYP-3.** Registration asks the secrets service whether `secret_id` exists: a 404
  answers 422 `Secret does not exist`. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`validate_secret_exists`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_create_hypervisor_missing_secret_422`)
- **INV-HYP-4.** A transport error or any other non-200 answer from the secrets service
  fails closed with 503, except a 409: the secret exists but its stored data cannot be
  read until an admin replaces it (OPS-SECRET-19 in `operations-and-observability.md`),
  which answers 422 `Secret data cannot be read; an admin must replace it in the secrets
  service`, a fix for the caller rather than an outage. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`validate_secret_exists`, `SECRET_UNREADABLE_DETAIL`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_create_hypervisor_secrets_transport_error_503`, `test_create_hypervisor_secrets_5xx_503`, `test_create_hypervisor_with_an_unreadable_secret_is_422_not_503`)
- **INV-HYP-5.** An update changes only the fields it names (an omitted field is kept,
  and an explicit null clears the description, the device group, or the switch device
  (INV-HYP-19); a null on a NOT NULL field is INV-COL-5) and does not consult the secrets service when `secret_id`,
  `endpoint`, and `hypervisor_type` are each absent or equal to the stored value (a
  field sent with its stored value is not a change). An unknown hypervisor, or one
  another request deleted after the update read it, answers 404 `Hypervisor not
  found`: the UPDATE then changes no row (SQLAlchemy's `StaleDataError`), or the read-back after the commit (`db_refusal.read_committed`) finds none (issue #1829), as a port update answers (INV-PORT-7). \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`update_hypervisor`, `CREDENTIAL_DESTINATION_FIELDS`); `services/inventory/app/services/db_refusal.py` (`read_committed`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_update_hypervisor_without_secret_change_skips_validation`, `test_update_hypervisor_can_clear_description`, `test_an_update_sending_every_field_as_stored_asks_the_secrets_service_nothing`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_row_deleted_before_or_after_its_update_commits_answers_404`)
- **INV-HYP-16.** A hypervisor has no creator field. Create records the caller's id as
  `modified_by`, so a new hypervisor names its creator there, where a new device,
  template, driver package, or device group leaves `modified_by` null (INV-DEV-5,
  INV-TPL-30, INV-DRV-24, INV-GRP-19). An update records the caller's id as
  `modified_by`, and an update that changes a stored value advances `updated_at`. \
  Enforced in: `services/inventory/app/routers/hypervisors.py` (`create_new_hypervisor`, `update_hypervisor_by_id`); `services/inventory/app/services/hypervisor_service.py` (`create_hypervisor`, `update_hypervisor`); `services/inventory/app/models/hypervisor.py` (`Hypervisor`) \
  Pinned by: `services/inventory/tests/test_device_audit.py` (`test_template_driver_and_hypervisor_updates_stamp_the_editor`)
- **INV-HYP-6.** An update that changes `secret_id`, or a field that decides where the
  credential is sent (`endpoint` or `hypervisor_type`), validates the resulting secret
  (the new one, or the stored one when `secret_id` does not change) as INV-HYP-3,
  INV-HYP-4, and INV-HYP-17, with one request to the secrets service; a refusal changes
  nothing. So a hypervisor whose stored secret was deleted, or became unreadable or
  managed, keeps its endpoint and type until another secret is chosen in the same
  update. Issue #1650. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`update_hypervisor`, `CREDENTIAL_DESTINATION_FIELDS`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_update_hypervisor_changed_secret_revalidates`, `test_update_pointing_a_hypervisor_at_a_managed_secret_is_422_and_changes_nothing`, `test_update_to_a_new_secret_fails_closed_on_an_answer_without_managed_by`, `test_moving_a_hypervisor_validates_its_unmanaged_secret_and_passes`, `test_moving_a_hypervisor_and_choosing_another_secret_validates_the_new_one`, `test_moving_a_hypervisor_that_points_at_a_managed_secret_is_422_and_changes_nothing`, `test_moving_a_hypervisor_fails_closed_on_an_answer_without_managed_by`)
- **INV-HYP-17.** A secret a service manages on a subscription's behalf (a webhook
  signing key, OPS-SECRET-20 in `operations-and-observability.md`) is never a hypervisor
  credential. On the secrets service's 200, only its `managed_by` is read: any value but
  null, a manager the secrets service does not list included, answers 422 `Secret is
  managed by a service and cannot be used as a hypervisor credential` and nothing is
  stored or changed; an answer that is not a JSON object holding `managed_by` cannot say
  whether the secret is managed and fails closed with 503 `secrets service returned an
  unreadable answer while validating secret`, logged with a fixed reason code only. These
  answers apply to a registration and to every update that validates the secret
  (INV-HYP-6). A hypervisor pointed at a secret before the secret was marked managed
  keeps it while its credential goes where it went: an update that changes none of
  `secret_id`, `endpoint`, and `hypervisor_type` asks nothing (INV-HYP-5), and execution
  keeps reading the credential through the internal reveal; an update that changes the
  endpoint or the type without choosing another secret is refused with the 422 above and
  changes nothing. The hypervisors page says so on the edit form of such a hypervisor and
  shows the 422 as it shows every refused save. Issue #1650. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`validate_secret_exists`, `update_hypervisor`, `SECRET_MANAGED_DETAIL`, `SECRETS_ANSWER_UNREADABLE_DETAIL`); `frontend/src/pages/admin/HypervisorsPage.tsx` (`HypervisorsPage`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_create_hypervisor_with_a_managed_secret_is_422_and_stores_nothing`, `test_update_pointing_a_hypervisor_at_a_managed_secret_is_422_and_changes_nothing`, `test_a_hypervisor_already_pointing_at_a_managed_secret_can_still_be_edited`, `test_create_hypervisor_fails_closed_on_an_answer_without_managed_by`, `test_update_to_a_new_secret_fails_closed_on_an_answer_without_managed_by`, `test_moving_a_hypervisor_that_points_at_a_managed_secret_is_422_and_changes_nothing`, `test_moving_a_hypervisor_fails_closed_on_an_answer_without_managed_by`); `frontend/src/test/pages/HypervisorsPage.test.tsx` (`the note on a managed secret says the endpoint and the type cannot change with it`, `moving a hypervisor that keeps a managed secret toasts inventory's 422`); `tests/integration/test_webhooks_flow.py` (`test_a_webhook_signing_key_is_managed_by_the_integration_service`)
- **INV-HYP-18.** A hypervisor may name one device that stands for it in the wiring, its
  virtual bridge seen as a Layer 2 switch, as `switch_device_id` (issue #2653, ADR 0021,
  D3); null, the default and the value of every hypervisor registered before migration 0031,
  names none. On create and on update a device that does not exist answers 422 `Switch
  device does not exist`; one whose driver is not a `Layer 2 Switch` package, a dynamic
  instance always among them (INV-TPL-13), 422 `The switch device of a hypervisor must use a
  driver of type 'Layer 2 Switch'`; and one another hypervisor names 409 `Hypervisor
  '<name>' already names this device as its switch`. Of two hypervisors that name one device
  at the same moment one gets it. The field is in every hypervisor answer, so administrators
  and execution read it (INV-HYP-1, INV-HYP-8), and nobody else. A named device is an
  ordinary device of its type in every other answer, and no device under test
  (INV-LIST-3). \
  Enforced in: `services/inventory/app/services/hypervisor_switch.py` (`validate_switch_device`); `services/inventory/app/services/hypervisor_service.py` (`create_hypervisor`, `_hold_for_switch_change`); `services/inventory/app/models/hypervisor.py` (`Hypervisor`) \
  Pinned by: `services/inventory/tests/test_hypervisor_switch.py` (`test_a_hypervisor_names_its_switch_device_on_every_read`, `test_only_a_layer_2_switch_can_be_named`, `test_a_device_stands_for_one_hypervisor`, `test_a_named_device_is_no_device_under_test`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_of_two_hypervisors_that_name_one_device_one_gets_it`)
- **INV-HYP-19.** A named switch device is given up, for another one or with an explicit null,
  only while execution counts no live ledger row on the hypervisor, asked as by a hypervisor
  delete (INV-HYP-7, DYN-HOLD-2): 409 `The switch device of a hypervisor cannot be changed or
  cleared while execution still tracks an instance on it (one being created, or one whose
  teardown has not finished); wait for it to be torn down, then edit the hypervisor`, and 503
  when execution cannot say; the update changes nothing. Naming one where none was named
  asks nothing, and neither does a body that holds the stored value or leaves the field out.
  A body that holds the field reads the hypervisor's row `FOR NO KEY UPDATE` until it
  commits, each lock wait bounded to 1 s as in INV-TPL-33 (409 `Another change to this
  template or hypervisor is in progress; nothing was changed. Try again`). A hypervisor that
  is deleted lets its device go. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`update_hypervisor`, `_hold_for_switch_change`, `_lock_hypervisor_row`); `services/inventory/app/services/live_ledger.py` (`HYPERVISOR_SWITCH_LIVE_ROWS_DETAIL`) \
  Pinned by: `services/inventory/tests/test_hypervisor_switch.py` (`test_an_update_names_changes_and_clears_the_switch_device`, `test_a_named_device_is_given_up_only_while_no_instance_lives`, `test_a_hypervisor_deleted_while_its_row_is_waited_for_is_unknown`, `test_a_deleted_hypervisor_lets_its_device_go`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_a_change_of_the_switch_device_waits_for_an_open_create`); `tests/integration/test_machine_ports.py` (`test_a_live_instance_keeps_its_hypervisors_switch_device`)
- **INV-HYP-20.** While a hypervisor names a device, the device stays and stays a `Layer 2
  Switch`. Its delete answers 409 `Cannot delete device: hypervisor '<name>' names it as its
  switch`, after the unknown device's 404 and before reservations and cabling are asked
  (INV-DEL-2); a naming that commits after that question makes the foreign key refuse the
  delete with the same answer. An update that gives its template a driver of another type
  answers 409 `Cannot change the driver: a hypervisor names a device of this template as its
  switch, and that takes a driver of type 'Layer 2 Switch'`, and one that gives its driver
  another type 409 `Cannot change connection_type: a hypervisor names a device with this
  driver as its switch, and that takes a driver of type 'Layer 2 Switch'`. A change to a
  `Hypervisor` driver keeps the refusals of INV-TPL-13 and INV-DRV-11, which come first.
  Nothing is changed on a refusal. A naming beside one of these three at the same moment
  ends with one of the two stored, never with both. \
  Enforced in: `services/inventory/app/services/hypervisor_switch.py` (`refuse_delete_of_a_switch`, `refuse_ending_a_switch`); `services/inventory/app/routers/devices.py` (`delete_device_by_id`); `services/inventory/app/services/inventory_service.py` (`delete_device`); `services/inventory/app/services/template_service.py` (`_judge_merged_references`); `services/inventory/app/services/driver_service.py` (`update_driver`) \
  Pinned by: `services/inventory/tests/test_hypervisor_switch.py` (`test_a_named_device_is_not_deleted_until_it_is_taken_off`, `test_a_named_device_stays_a_layer_2_switch`, `test_a_device_nobody_names_may_change_its_type_beside_a_named_one`, `test_other_edits_of_a_named_device_its_template_and_its_driver_go_on`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_a_naming_beside_a_change_of_the_device`, `test_a_naming_after_the_deletes_question_is_still_an_answer_in_words`); `tests/integration/test_machine_ports.py` (`test_a_named_switch_device_is_held`)
- **INV-HYP-7.** A hypervisor any template references cannot be deleted (409
  `Cannot delete hypervisor: templates still reference it`). Otherwise one DELETE
  statement removes the row and the commit follows (issue #1829). A template committed
  by another request after the count makes the foreign key refuse the delete, at the
  statement or at the commit; the delete is rolled back and answers the same 409. Only
  a foreign-key refusal (SQLSTATE 23503, through `db_refusal.sqlstate_of`) answers the
  409; any other refusal answers 500. A DELETE that matches no row (another delete
  committed first) answers 404 `Hypervisor not found`. The other order, a template
  create or update naming a hypervisor already deleted, is INV-TPL-14's 422. A live
  ledger row of execution keeps the hypervisor it was created on whatever its template
  names now (`dynamic-resources.md`, DYN-LEDGER-9), so after the template count, which
  answers first with no call, the delete asks execution for the live rows that name the
  hypervisor (DYN-HOLD-2; issue #2004): one or more answers 409 `Cannot delete
  hypervisor: execution still tracks an instance on it (one being created, or one whose
  teardown has not finished)`, and an answer it cannot use, or none, 503 `The execution
  service could not say whether a dynamic instance still depends on this; nothing was
  changed. Try again once the execution service answers`; nothing is deleted. The
  delete reads the row `FOR NO KEY UPDATE` before the count and holds it until the
  DELETE commits, with every lock wait bounded to 1 s as in INV-TPL-33 (409 `Another
  change to this template or hypervisor is in progress; nothing was changed. Try
  again`); a template write naming the hypervisor is not blocked by that lock, and is
  the 409 above when it commits first. A create whose row the ask did not count reads
  the hypervisor again `FOR SHARE` after its row is committed (INV-DYN-12) and finds it
  gone before any recipe step. With INV-TPL-33 holding the template's hypervisor while
  an instance device or a live row of it exists, a hypervisor a live row names stays
  undeletable until that row is retired. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`delete_hypervisor`, `_lock_hypervisor_row`, `HYPERVISOR_IN_USE_DETAIL`); `services/inventory/app/services/live_ledger.py` (`refuse_while_live_rows`, `HYPERVISOR_DELETE_LIVE_ROWS_DETAIL`); `services/inventory/app/services/template_service.py` (`_refuse_recipe_change_with_instances`); `services/inventory/app/services/db_refusal.py` (`sqlstate_of`, `FOREIGN_KEY_VIOLATION`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_delete_hypervisor_blocked_by_template`, `test_delete_hypervisor`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_template_committed_after_the_count_makes_the_hypervisor_delete_answer_409`, `test_a_hypervisor_delete_refused_at_its_commit_answers_the_count_checks_409`, `test_a_hypervisor_delete_refused_for_another_reason_is_not_the_reference_409`, `test_a_hypervisor_deleted_by_another_request_after_the_read_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_template_committed_after_the_count_makes_the_hypervisor_delete_answer_409`); `services/inventory/tests/test_dynamic_template_recipe_held_by_instances.py` (`test_the_hypervisor_of_a_template_with_an_instance_cannot_be_deleted`); `services/inventory/tests/test_live_ledger_rows.py` (`test_a_hypervisor_delete_asks_execution`, `test_the_template_count_of_a_hypervisor_delete_answers_first`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it`, `test_an_open_hold_read_makes_the_write_wait_then_count_the_row`)
- **INV-HYP-8.** The internal read answers exactly `id`, `name`, `endpoint`,
  `hypervisor_type`, `secret_id`, `enabled`, and `switch_device_id` (INV-HYP-18); an unknown id answers 404
  `Hypervisor not found`. \
  Enforced in: `services/inventory/app/schemas/hypervisor.py` (`HypervisorInternalResponse`); `services/inventory/app/routers/hypervisors.py` (`get_hypervisor_internal`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_internal_get_hypervisor`, `test_internal_get_hypervisor_not_found`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **INV-HYP-9.** The by-secret lookup lists `{id, name}` of every hypervisor whose
  `secret_id` is the given id, sorted by name, without paging; an unknown secret id is
  an empty list. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`list_hypervisors_by_secret`); `services/inventory/app/schemas/hypervisor.py` (`HypervisorSecretRefResponse`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_by_secret_internal_lists_referencing_hypervisors`, `test_by_secret_internal_unknown_secret_returns_empty`); `tests/integration/test_dynamic_resources.py` (`test_secret_delete_refused_while_hypervisor_references_it`)
- **INV-HYP-10.** The hypervisors page labels a secret reference that no longer exists as
  `Deleted secret <first 8>`, in amber, once the secrets list has loaded (`Loading name` before, and
  `Unknown secret` when the list failed; issue #2152), and the edit form keeps it selected
  with a warning. A device group reads, in the table and as the form's current choice,
  `Loading name`, `Unknown group` when the list failed, or `Deleted group` when the list
  does not hold it, and `Admins only` when there is none; the id is only the table words'
  tooltip. The form's secret picker names each
  secret, and the disabled current choice a service manages, through `isolated` in its
  option's label (`<name> (<type>)`, `<name> (managed by <service>)`), and the option's
  value stays the secret's id (issue #1854). \
  Enforced in: `frontend/src/pages/admin/HypervisorsPage.tsx` (`HypervisorsPage`); `frontend/src/lib/nameLabels.ts` (`secretLabel`, `deletedSecretText`, `groupLabel`); `frontend/src/lib/operatorText.ts` (`isolated`) \
  Pinned by: `frontend/src/test/pages/HypervisorsPage.test.tsx` (`list labels an orphaned secret reference explicitly, in amber on the words themselves`, `list says Loading name while secrets are still loading, and Unknown secret when they failed`, `says %s for a device group it cannot name, in the list and in the form (issue #2152)`, `edit form selects the orphaned option and warns`, `each secret option names the secret through its isolate, the value its id (issue #1854)`)
- **INV-HYP-11.** Name, endpoint, and type must not be blank or whitespace, on create
  and on update (INV-COL-8). \
  Enforced in: `services/inventory/app/schemas/hypervisor.py` (`HypervisorName`, `HypervisorEndpoint`, `HypervisorType`) \
  Pinned by: `services/inventory/tests/test_not_blank.py` (`test_a_blank_value_is_refused_by_name_on_create_and_update`, `test_each_route_answers_the_one_422`)
- **INV-HYP-12.** A hypervisor's optional `device_group_id` names the device group whose
  user groups may see and book its dynamic templates (INV-TPL-25); null (the default, and
  the value of every hypervisor registered before migration 0022) means admins only. A
  device group that does not exist answers 422 `Device group does not exist` on create and
  update, an update may clear it with null, and deleting the device group sets it back to
  null (foreign key `ON DELETE SET NULL`). The hypervisors page offers it as "Bookable by
  device group" and lists it as "Bookable by" (issue #1053). \
  Enforced in: `services/inventory/app/models/hypervisor.py` (`Hypervisor`); `services/inventory/app/services/hypervisor_service.py` (`validate_device_group_exists`, `create_hypervisor`, `update_hypervisor`); `frontend/src/pages/admin/HypervisorsPage.tsx` (`HypervisorsPage`) \
  Pinned by: `services/inventory/tests/test_dynamic_visibility.py` (`test_hypervisor_device_group_is_stored_validated_and_cleared`, `test_hypervisor_create_refuses_an_unknown_device_group`); `frontend/src/test/pages/HypervisorsPage.test.tsx` (`list shows the device group that may book, or Admins only`, `create sends no device group by default (admins only)`, `create sends the chosen device group`, `edit pre-selects the stored device group and can clear it`); `services/inventory/tests/test_hypervisors.py` (`test_create_hypervisor_stores_every_field_it_is_given`)
- **INV-HYP-14.** On create and on update, only a unique violation at commit answers
  409 `Hypervisor with name '<name>' already exists`; any other integrity error (a
  device group deleted after the check, say) answers 409 `Hypervisor violates a
  database constraint`, naming no constraint and no statement (issue #1654: every
  refusal used to be reported as a name clash). The refusal is classified by its
  SQLSTATE, or SQLite's extended error code, never by its text, and the log line names
  the SQLSTATE only. \
  Enforced in: `services/inventory/app/services/hypervisor_service.py` (`_hypervisor_write_refused`, `HYPERVISOR_CONSTRAINT_DETAIL`, `create_hypervisor`, `update_hypervisor`) \
  Pinned by: `services/inventory/tests/test_hypervisors.py` (`test_hypervisor_write_other_integrity_error_is_not_a_name_clash`, `test_update_hypervisor_refusal_without_a_name_reads_no_row_and_logs_the_sqlstate_only`, `test_hypervisor_write_unique_violation_is_a_taken_name`, `test_update_hypervisor_duplicate_name_409`, `test_create_hypervisor_duplicate_name_409`)
- **INV-HYP-15.** On an update, the hypervisors page sends a blank or whitespace-only
  description as null, which clears it (INV-HYP-5), and an untouched one as stored;
  every other key of the body is the same either way, and the next Edit opens with the
  description empty. On a create a blank description is left out of the body (issue
  #1654). \
  Enforced in: `frontend/src/pages/admin/HypervisorsPage.tsx` (`HypervisorsPage`) \
  Pinned by: `frontend/src/test/pages/HypervisorsPage.test.tsx` (`edit sends an untouched description as stored, with every other key as stored (#1654)`, `edit sends null for a cleared description, and the next Edit opens it empty (#1654)`)

**Out of scope.** Using the hypervisor and its credential to create instances
(`dynamic-resources.md`); the secrets service's own delete guard (`identity-and-access.md`
or the secrets area).

### 8.12 Bulk import and export

**What it does.** An admin downloads every device or every template as a CSV or JSON
file, and uploads such a file to create or update many at once, optionally as a dry run
that only reports what would happen row by row.

**Surfaces.** User interface `frontend/src/components/ui/BulkImportExport.tsx` on the
inventory and templates pages; routes `GET /devices/export`, `POST /devices/import`,
`GET /templates/export`, `POST /templates/import`, `POST /import/rehearsal`. Formats are in
[BULK_IMPORT_EXPORT.md](../BULK_IMPORT_EXPORT.md).

**Rules.**

- **INV-BULK-1.** Export and import are admin-only. \
  Enforced in: `services/inventory/app/routers/bulk.py` (`export_devices`, `import_devices_endpoint`, `export_templates`, `import_templates_endpoint`, `rehearse_import_endpoint`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_export_requires_admin`, `test_import_requires_admin`); `services/inventory/tests/test_bulk_rehearsal.py` (`test_a_user_who_is_no_admin_is_refused`)
- **INV-BULK-2.** A device record carries `template_name` instead of the template id,
  and a template record carries `driver_name` instead of the driver id and
  `hypervisor_name` instead of the hypervisor id, and `port_template_name` instead of
  `port_template_id` (INV-BULK-35), each null when the template has none; JSON export is
  `{resource, version: 1, items}`. Both exports, CSV or JSON, list their records by
  name (device and template names are unique, so the order is total). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`device_to_record`, `template_to_record`, `records_to_json`); `services/inventory/app/routers/bulk.py` (`export_devices`, `export_templates`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_export_devices_json_carries_template_name_not_uuid`, `test_export_templates_json_carries_driver_name`, `test_export_templates_carries_hypervisor_name`, `test_the_json_device_export_is_exactly_the_versioned_document`, `test_the_csv_device_export_writes_enumeration_values`); `services/inventory/tests/test_list_bounds.py` (`test_the_device_export_is_in_name_order`, `test_the_template_export_is_in_name_order`)
- **INV-BULK-3.** A device export includes `field_data` with password values in clear,
  as stored (a device stored past the depth bound is left out, INV-BULK-29). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`device_to_record`) \
  Pinned by: none
- **INV-BULK-4.** Import accepts a JSON list or an object with an `items` list; invalid
  JSON, any other shape, or a non-list `items` answers 422 for the whole file, and
  nothing is written, dry run included. A syntax error answers `Invalid JSON: ` followed
  by the decoder's message, which names a line, column, and character offset and no
  content. A document the parser refuses for its shape answers the fixed `Invalid JSON:
  the document is nested too deeply or holds a number too long to read`, which names no
  part of the file or the exception: one nested deeper than the parser's C recursion
  budget (the interpreter's bound, not a HERD setting; just under 10,000 levels on
  the service image's Python 3.12), or one holding an integer literal longer than
  Python's integer string conversion limit (4,300 digits, sign not counted). Both were
  500s before issue #1511. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_parse_json`, `IMPORT_JSON_UNREADABLE_DETAIL`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_json_invalid_document_raises_422`, `test_parse_json_accepts_bare_list`, `test_parse_json_accepts_items_wrapper`, `test_parse_json_scalar_document_rejected`, `test_parse_json_items_not_a_list_rejected`); `services/inventory/tests/test_bulk.py` (`test_the_bounds_these_tests_rest_on`, `test_parse_import_refuses_an_unreadable_document_with_the_fixed_detail`, `test_parse_import_reads_a_document_just_under_the_depth_bound`, `test_parse_import_reads_an_integer_at_the_digit_limit`, `test_parse_import_keeps_the_decoder_position_for_a_syntax_error`, `test_an_unreadable_json_import_is_a_fixed_422_and_writes_nothing`, `test_a_json_import_just_under_the_parser_bounds_imports`)
- **INV-BULK-5.** The file is decoded as UTF-8, and a leading byte order mark is
  dropped. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`parse_import`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_import_strips_utf8_bom_for_csv`)
- **INV-BULK-6.** A CSV import keeps only the known columns of its resource. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_parse_csv`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_csv_keeps_only_known_columns`)
- **INV-BULK-7.** Each row is processed and committed on its own: a rejected row is
  rolled back with a `reason` and the rest still run; the report counts created,
  updated, skipped, and rejected rows and lists one result per row. A row that would
  create a device and is rejected has stored none, not even without its group, but for the
  one open case INV-DEV-4 names (issue #2599). A statement of the row that the database
  refuses gives the same report in a dry run. A lost connection does not: a dry run is one
  transaction on one connection, so every row after the loss that needs the database is
  rejected too, `the database was unavailable or busy; run the import again`, while a
  committing import goes on with a new connection. A refusal that comes at the commit
  itself is met by no dry run. A rejected update row, or template row, can have been
  stored all the same. Known gap, see #2606. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `_tally`); `services/inventory/app/services/inventory_service.py` (`_store_new_device`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_one_bad_row_does_not_abort_batch`, `test_a_device_import_report_is_exact_and_each_row_names_its_device`, `test_a_template_import_report_is_exact_and_each_cell_lands`, `test_a_refused_update_row_leaves_no_trace_once_a_later_row_commits`); `services/inventory/tests/test_bulk_service_unit.py` (`test_import_devices_failing_row_before_valid_row_still_creates`, `test_import_templates_failing_row_before_valid_row_still_creates`, `test_a_row_refused_after_a_write_leaves_nothing_once_the_next_row_commits`); `services/inventory/tests/test_device_stored_with_its_group.py` (`test_a_rejected_rows_device_is_not_stored_by_the_rows_after_it`); `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_a_membership_that_cannot_be_written_leaves_no_device`, `test_a_row_whose_membership_is_refused_leaves_the_rows_around_it`, `test_the_rows_after_a_failed_read_back_are_imported`, `test_a_connection_lost_in_a_file_ends_a_dry_run_and_not_an_import`, `test_a_file_beside_single_creates_of_its_names_stores_each_name_once`)
- **INV-BULK-8.** A row matches the stored device or template whose name is the row's
  name exactly as the file writes it, spaces at its ends and upper and lower case
  included, and updates it in place (in a create-only import it is refused instead,
  INV-BULK-31); no other stored row is ever written (issue #2377).
  A CSV cell is read by INV-CSV-3 first. A row whose name no stored row has as written,
  while one has it with the blanks at its ends removed (spaces, tabs, line breaks,
  no-break spaces, and every other character Python's `str.strip` removes), is rejected,
  dry run included, with the reason `no device is named '<the row's>', but one is named
  '<the stored>', and the names differ only by a space at the start or end; correct the
  name to update '<the stored>', or give a new device another name` (`template` for a
  template row); a row the same file created earlier is a stored row here. Any other row
  creates a device or template named as the file writes it. A name of nothing but blanks
  matches a row stored with exactly that name (one stored before INV-COL-8) and is otherwise
  a missing name (INV-BULK-26). An update writes no name, the stored one being the row's, so
  such a row can still be updated by an import. No importer ever reports `skip`. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `_name_refusal`, `NAME_DIFFERS_BY_OUTER_SPACE_REASON`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_import_existing_device_is_update`, `test_template_reexport_reimport_is_noop_update`, `test_a_device_import_report_is_exact_and_each_row_names_its_device`, `test_a_template_import_report_is_exact_and_each_cell_lands`, `test_a_row_finds_the_stored_row_whose_name_it_carries_and_no_other`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`); `services/inventory/tests/test_bulk_round_trip_live_pg.py` (`test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`); `tests/integration/test_bulk_import_export.py` (`test_devices_whose_names_differ_by_an_outer_space_keep_their_values`)
- **INV-BULK-9.** A device row without a name, without a template name, or naming a
  template that does not exist is rejected with that reason, and so is a new device row
  without a topology type (`missing required field: topology_type`). The template name is
  looked up as written, in its own case, and, when no template has it so, trimmed: the
  API stores a name's outer spaces, and stored a name of nothing but spaces before
  INV-COL-8, and the export writes them. A new device's
  status is `AVAILABLE` when the row's is absent, null, or empty; any other value that
  is not a status is a schema error, 0 and false included. A schema error
  rejects the row with each failing field and its message (`<field>: <message>`), never
  the row's input values. No reason is the text of an exception (INV-BULK-28). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `_reference_cell`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_missing_name_is_rejected`, `test_one_bad_row_does_not_abort_batch`, `test_device_import_create_without_topology_type_names_the_field`, `test_device_import_schema_error_reason_names_field_and_omits_input`, `test_a_device_import_report_is_exact_and_each_row_names_its_device`, `test_a_new_device_whose_status_is_not_a_status_is_rejected`, `test_an_export_names_the_template_a_device_is_on_whatever_its_outer_spaces`, `test_a_row_names_the_template_with_its_name_as_written_then_trimmed`); `services/inventory/tests/test_bulk_service_unit.py` (`test_import_devices_missing_template_name_rejected`)
- **INV-BULK-10.** A device row goes through the same create or update functions as the
  interactive routes, so their rules (INV-DEV-1 to INV-DEV-3, INV-FIELD-1 to
  INV-FIELD-7, INV-POLL-1) reject it on a committed import. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_import_devices_unknown_field_rolls_back_via_http_exception`, `test_import_devices_bad_enum_rolls_back_via_validation_error`)
- **INV-BULK-11.** A dry run writes nothing and returns the same report shape with
  `dry_run: true`: it runs on a session joined to the request's connection whose
  commits are savepoint releases inside one outer transaction, and that transaction is
  rolled back when the import ends. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`); `services/common/herd_common/rehearsal.py` (`rehearsal_session`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_dry_run_writes_nothing`, `test_device_dry_run_report_matches_commit_row_for_row_and_writes_nothing`); `tests/integration/test_bulk_import_export.py` (`test_device_import_dry_run_writes_nothing`)
- **INV-BULK-12.** A device row, which only an import without `create_only` can report
  `update` (INV-BULK-31), is reported so only when the device then holds
  every value the row carries in the import's columns (issue #2336), its `name` and
  `template_name` read by INV-BULK-8 and INV-BULK-9, a `field_data` key
  sent null or empty excepted when its field has a default, which it then takes
  (INV-FIELD-2). A row whose
  `template_name` resolves to another template than the device's is rejected, dry run
  included, and none of its values are written, with the reason `the device is on
  template '<its template>' and the row names '<the row's>'; an import cannot move a
  device to another template`. A row whose device another request deletes while the
  row is written is rejected `Device not found`, unless the template refuses its
  `field_data`, which is judged first. A key of a JSON item that is none of
  the columns is not read, as a CSV column is not (INV-BULK-6), and the row does not
  say so. An update row leaves out every column it does not carry or
  leaves empty, so an omitted `field_data`, poll interval, status, or topology type
  keeps its stored value (the template importer's rule, INV-BULK-14). A row that
  carries `field_data` replaces the whole object (INV-DEV-9). An import cannot clear a
  device's poll interval; the device update route can. HERD's own export, imported back
  unchanged, therefore writes to each device its own values, whatever characters the
  names hold; a field that was given a default after the device was stored is the one
  value that can move, from absent, null, or empty to that default. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_device_json_reimport_omitting_columns_keeps_stored_values`, `test_device_csv_export_drop_columns_reimport_keeps_omitted_values`, `test_device_csv_name_and_template_only_is_a_no_op_update`, `test_import_existing_device_is_update`, `test_a_device_row_that_names_another_template_is_rejected`, `test_a_two_column_csv_that_names_another_template_is_rejected`, `test_every_device_column_an_update_row_carries_is_what_the_device_then_holds`, `test_a_json_key_that_is_no_device_column_is_not_read`, `test_an_update_rows_null_or_empty_key_takes_its_fields_default`, `test_an_export_imported_back_unchanged_changes_nothing_stored`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`); `services/inventory/tests/test_bulk_round_trip_live_pg.py` (`test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_deleted_around_its_import_update_is_a_rejected_row`, `test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_between_an_updates_two_reads_is_the_unknown_device`); `tests/integration/test_bulk_import_export.py` (`test_device_import_row_that_names_another_template_is_rejected`)
- **INV-BULK-31.** The device import (issue #2591) and the template import (issue #2609)
  each take a query parameter `create_only`, a boolean, false when it is not sent. With
  `create_only=true` a row whose name a stored device, or in a template import a stored
  template, has, by INV-BULK-8's reading of the name, changes nothing: no column of the
  device or template, `modified_by` and `updated_at` included, no group membership, and no
  other row. It is rejected with the create route's own detail, `Device with name '<name>'
  already exists` (INV-DEV-1) or `Template with name '<name>' already exists` (INV-TPL-3),
  and its name as the `identity`. The name is judged after the item's shape (INV-BULK-26),
  a NUL in the name (INV-BULK-28), and INV-BULK-8's refusals, and before every other
  column, a device row's template and a template row's driver and hypervisor included, so a
  stored name gets this one reason whatever else its row gets wrong. A device or template
  created by an earlier row of the file counts as stored. A name that no device has as
  written, while one has it without the blanks at its ends, is rejected as INV-BULK-8 says
  with a sentence that speaks of no update: `no device is named '<the row's>', but one is
  named '<the stored>', and the names differ only by a space at the start or end; give a
  new device another name` (`template` for a template row). Every other row has the outcome
  it has without the mode. One function judges the name for both imports. The mode never
  looks for a row to update, so a device or template that another request creates under
  the name, or renames into it, after the judgment is met by the insert, which refuses the
  row with the same reason; of two requests for one name exactly one gets it. An import
  without the mode that comes after the create finds the row and updates it
  (INV-BULK-8). In the mode `updated` is therefore 0 in every report, and a dry run
  equals the commit as INV-BULK-18 says. A template that was created can be reported as
  rejected (INV-BULK-7, #2606), and an answer can be lost. The stored template then names
  the account that created it and the time (`created_by`, INV-TPL-30, and `created_at`): one
  of another account, or from before the request, is not this import's, and one of the
  caller's account from after it is this import's or another request's of that account.
  Without the parameter, and with `create_only=false`, every answer and every write is the
  one of an import without the mode, and the report has no key for it. A value that is not
  a boolean, an empty one included, answers 422 naming `create_only`, and nothing is
  written; of a parameter sent twice the last value counts, as for `dry_run`. No other
  route reads it: the topology import and the exports ignore it like any query parameter
  they do not know. The import dialog does not send it. \
  Enforced in: `services/inventory/app/routers/bulk.py` (`import_devices_endpoint`, `import_templates_endpoint`); `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `_refused_for_its_name`, `_create_only_refusal`, `_import_device_row`, `_import_template_row`, `CREATE_ONLY_NAME_DIFFERS_REASON`); `services/inventory/app/services/inventory_service.py` (`device_name_taken_detail`); `services/inventory/app/services/template_service.py` (`template_name_taken_detail`) \
  Pinned by: `services/inventory/tests/test_bulk_create_only.py` (`test_each_kind_of_row_has_its_exact_answer_and_leaves_exactly_its_writes`, `test_the_mode_leaves_every_column_of_a_template_that_an_import_writes`, `test_the_judgment_of_a_name_and_its_insert_agree`, `test_a_create_only_dry_run_reports_what_the_commit_then_does`, `test_a_file_that_is_no_list_of_rows_gets_the_answer_it_always_had`, `test_items_that_are_not_rows_keep_their_reasons_in_the_mode`, `test_a_value_that_is_no_boolean_is_a_422_that_names_the_parameter`, `test_of_two_values_the_last_one_counts`, `test_the_parameter_on_the_export_changes_nothing`, `test_the_mode_is_read_from_the_query_under_its_exact_name_only`, `test_a_name_taken_after_the_judgment_is_never_updated`, `test_the_mode_asks_the_database_no_more_than_an_import_without_it`); `services/inventory/tests/test_bulk_service_unit.py` (`test_create_only_refuses_exactly_a_stored_name`, `test_a_name_of_the_other_kind_is_not_taken`, `test_a_row_is_judged_by_its_name_before_the_rest_of_it`, `test_a_nul_in_a_name_is_refused_before_the_database_is_asked`, `test_the_sentence_for_an_outer_space_is_the_callers`, `test_create_only_is_asked_for_and_never_the_default`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_name_taken_after_a_create_only_judgment_leaves_its_row_as_it_was`, `test_a_create_only_import_refuses_a_nul_before_it_asks_the_database`, `test_a_create_only_judgment_takes_the_names_the_unique_index_refuses`, `test_of_two_requests_for_one_name_exactly_one_gets_it`, `test_beside_an_update_of_the_stored_row_only_the_update_is_stored`); `tests/integration/test_bulk_import_export.py` (`test_a_create_only_import_leaves_a_stored_device_as_it_was`, `test_a_create_only_import_leaves_a_stored_template_as_it_was`)
- **INV-BULK-34.** The device import takes two optional query parameters that name the template the
  file was made from, as its sender read it: `template_id`, and `template_updated_at`, the
  `updated_at` that `GET /templates/{id}` answered with it. With them a row, one that would update
  a device too, is written only on that template and only while it has not changed since. Every
  other row is rejected with one of three reasons, each with the row's `template_name`: `the row
  names template '<name>', and the template that was read for it was changed since; plan the row
  again on the template as it is now`, whatever was changed, its name included; `the row names
  template '<name>', and the template that was read for it does not exist any more; plan the row
  again on another template`, also when another template has the name by now; and, for a name that
  is not the one of that template, `the row names template '<name>', which is not the template that
  was read for it; plan the row again on the template it names`. The id is judged first, then the
  version, then the name, so the first two say nothing of the named template where it is another
  one; before them come the refusals of the row's own name (INV-BULK-8, INV-BULK-31) and a missing
  `template_name`, and after them every other column. \
  The judgment is made in the transaction that writes the row, on the template's row read `FOR
  SHARE`. So a change or a delete that is under way when a row is judged makes the row wait, and it
  is judged on what was committed; one that arrives after the judgment waits until the row is
  stored or refused, and counts for the next row. Two imports on one template do not wait for each
  other; a change beside several of them waits for a moment when none has a row in hand, at the
  latest until they end. A refused row lets go of the template at once. In a dry run, which judges the same way, a
  change of the template waits until the dry run ends, since it is one transaction (INV-BULK-11).
  Each row stands on its own as INV-BULK-7 says: the rows before the change stay stored. \
  Every write of a template moves its `updated_at`, whichever field it sends (`onupdate` of the
  column; the routes and the template import are the only writers), and nothing that is done to a
  device on it does. The value is the start of the writing transaction in microseconds, and is
  compared as an instant: send it as it was answered, not rounded. \
  Without the two parameters every answer and every write is the one of an import that does not
  know them, and no row costs a read more. One of them without the other answers 422
  (`template_id and template_updated_at name one state of a template: give both, or neither`), as
  does a value that is no id, or a date or a time without a zone, naming the parameter; nothing is
  written. A bare number is read as a time since 1970 in UTC. Only the address is read for
  them: as form fields beside the file they are not seen, and the file is not judged. The
  template import, the rehearsal, and the import dialog do not know them, and no column of a file
  is read for them. \
  Enforced in: `services/inventory/app/routers/bulk.py` (`import_devices_endpoint`, `_template_read`); `services/inventory/app/services/bulk_service.py` (`TemplateRead`, `_hold_template_as_read`, `_import_device_row`, `TEMPLATE_CHANGED_REASON`, `TEMPLATE_GONE_REASON`, `ANOTHER_TEMPLATE_READ_REASON`); `services/inventory/app/models/template.py` (`DeviceTemplate`) \
  Pinned by: `services/inventory/tests/test_bulk_template_read.py` (`test_a_file_made_from_the_template_as_it_is_gets_the_report_it_always_got`, `test_a_row_whose_template_changed_since_is_refused`, `test_a_version_that_is_almost_the_stored_one_is_another`, `test_the_version_is_an_instant_in_any_zone`, `test_the_version_is_what_the_template_s_own_answer_says`, `test_a_row_whose_template_is_gone_is_refused`, `test_a_row_that_names_another_template_is_refused_and_the_others_are_not`, `test_a_reason_never_says_that_the_template_a_row_names_is_the_one_read`, `test_the_other_refusals_of_a_row_stay_what_they_were`, `test_a_change_between_two_rows_refuses_every_row_after_it`, `test_values_that_name_no_state_of_a_template_refuse_the_request`, `test_the_first_and_the_last_instant_are_only_other_versions`, `test_the_judgment_costs_one_read_for_each_row_and_nothing_without_the_values`); `services/inventory/tests/test_bulk_template_read_live_pg.py` (`test_a_change_waits_for_the_row_that_was_judged`, `test_a_row_waits_for_a_change_that_is_under_way`, `test_two_imports_hold_one_template_together`, `test_a_refused_row_lets_go_of_the_template_at_once`, `test_every_write_of_a_template_moves_its_version`, `test_a_device_on_the_template_does_not_move_its_version`, `test_imports_beside_changes_at_the_same_moment`); `tests/integration/test_bulk_import_export.py` (`test_a_file_that_names_its_template_is_written_only_while_that_has_not_changed`)
- **INV-BULK-35.** The port template a dynamic template names (INV-TPL-36) travels in the
  template files as `port_template_name`, beside `hypervisor_name` (issue #2653). An import
  resolves it against the stored templates of type `port`, as written first, then trimmed,
  and rejects the row `port template not found by name: '<name>'` when none has the name, a
  template of another type included; on a row of another type than `dynamic` it is rejected
  as on the interactive routes. A row that gives the cell names that port template; an
  absent, null, or empty cell keeps the stored one, so an import cannot clear it, and a file
  exported before the column existed imports as it did. The file may hold the port template
  itself, in any place: the rows whose name another row's `port_template_name` gives are
  written before the others, rows of one name keep their order, and the report lists every
  row in the file's order. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`template_to_record`, `_template_references`, `_import_order`, `_import_template_rows`); `services/inventory/app/routers/bulk.py` (`export_templates`) \
  Pinned by: `services/inventory/tests/test_bulk_port_template.py` (`test_an_export_imported_elsewhere_names_the_same_port_template`, `test_a_row_that_names_no_port_template_is_refused_by_the_name`, `test_a_row_of_another_type_names_no_port_template`, `test_a_cell_left_out_or_empty_keeps_what_is_stored`, `test_a_port_template_that_is_refused_is_not_found`, `test_a_rehearsal_of_templates_finds_a_port_template_of_the_file`, `test_only_a_port_template_another_row_names_is_moved`)
- **INV-BULK-32.** `POST /import/rehearsal` (issue #2610) rehearses templates and the devices
  that use them in one request, so that devices can be judged on templates that are not
  stored yet. It is admin-only and takes one multipart `file`, a JSON document
  `{"templates": [...], "devices": [...]}`; each item is one the JSON import of its kind
  takes. The document is read as an import file is, by the same functions, with the same
  refusals (INV-BULK-4, INV-BULK-20, INV-BULK-22) and the same bound (INV-BULK-23); a
  document that can be read but is not an object with both lists answers 422 `Rehearsal must
  be an object with a 'templates' list and a 'devices' list`. Any other key of it is
  ignored. A refusal of the document is one for both lists. The answer holds two import
  reports (INV-BULK-7), `templates` and `devices`, each with `dry_run: true`.
  It writes nothing (INV-BULK-11), and there is no form of it that writes: it takes no
  query parameter and no form field but `file`, and ignores any that is sent.
  The rows of both lists run in one rehearsal transaction, the templates first, through the
  row functions of the two imports in the create-only mode (INV-BULK-31). The report
  therefore says of each row what a create-only import of the templates, and after it one of
  the devices, would say on the same starting data (INV-BULK-18), with one exception. A
  device row that names a template whose own row was rejected is rejected with `its template
  '<name>' was refused in the same file`, also when a stored template has the name: the
  device import, which knows nothing of the template file, would create the device on that
  stored template, whose fields can be others. The device row's `template_name` is read as
  INV-BULK-9 reads it, with the rejected names beside the stored ones: as written when one
  of them is exactly that, else without its outer blanks, compared with case. A name counts
  as rejected only when no template row of the document created it, so one that is created
  and then repeated does not. A device row is judged by its own name first (INV-BULK-31), so
  a taken device name keeps its own reason; and since a row rejected for its template
  creates nothing, a later row may still take its device name. The device import, where it
  creates the refused row on a stored template, refuses such a later row for its name
  instead (the same name, or one that only outer blanks keep apart, INV-BULK-8). These are
  the only other rows on which the two can differ.
  Until it ends, the rehearsal holds what a dry run holds: the new template and device
  names, and a share lock on each stored row its rows refer to. Another request for one of
  the names waits for it to end and then gets the answer it would have got alone. So does a
  delete or a rename of one of those stored rows, as far as its own lock wait allows; a
  read, or an edit that keeps the name, does not wait. One request can meet it both ways: a
  rename of a stored template that a later device row uses to a new template name of the
  document. Each then waits for the other until PostgreSQL's deadlock timeout (one second by
  default) refuses one of them: the rename, which answers 409 (INV-ERR-1) and changes
  nothing, or, when the rename had already waited that long, each such device row in turn,
  as `the database was unavailable or busy`. Two dry runs do not meet this, as neither holds
  both. When it ends, however it ends, the locks are gone with its transaction and it has
  stored no row. It takes turns with every other rehearsal, and ends when its client leaves
  (INV-BULK-33). \
  Enforced in: `services/inventory/app/routers/bulk.py` (`rehearse_import_endpoint`); `services/inventory/app/services/bulk_service.py` (`rehearse_import`, `_read_rehearsal`, `_refused_names`, `_no_template_reason`, `_import_template_rows`, `_import_device_rows`, `TEMPLATE_REFUSED_REASON`, `REHEARSAL_SHAPE_DETAIL`); `services/inventory/app/schemas/bulk.py` (`BulkRehearsalReport`); `services/common/herd_common/rehearsal.py` (`rehearsal_session`) \
  Pinned by: `services/inventory/tests/test_bulk_rehearsal.py` (`test_a_device_row_follows_the_end_of_its_templates_row`, `test_the_answer_is_two_import_reports`, `test_a_device_row_is_judged_by_its_name_before_its_template`, `test_a_row_refused_for_its_template_leaves_its_name_free`, `test_the_imports_give_the_name_to_the_row_the_rehearsal_refused`, `test_the_device_import_still_takes_the_stored_template`, `test_a_rehearsal_says_of_each_row_what_the_two_imports_say`, `test_nothing_a_caller_can_send_makes_it_write`, `test_the_route_declares_its_file_and_nothing_else`, `test_a_request_that_fails_half_way_leaves_nothing`, `test_a_document_of_another_shape_is_refused`, `test_a_file_the_imports_cannot_read_is_refused_with_their_words`, `test_a_file_one_byte_over_the_bound_is_refused`, `test_a_user_who_is_no_admin_is_refused`, `test_the_document_and_its_cells_are_read_off_the_loop`, `test_no_connection_is_held_while_the_document_is_read`, `test_no_log_line_holds_a_value_of_the_document`, `test_it_asks_the_database_what_the_two_dry_runs_ask`, `test_the_refused_names_are_those_no_row_created`); `services/inventory/tests/test_bulk_rehearsal_live_pg.py` (`test_a_rehearsal_says_of_each_row_what_the_two_imports_say`, `test_a_row_the_database_refuses_ends_alone_in_either_list`, `test_beside_another_request_on_its_names`, `test_a_rename_that_crosses_a_rehearsal`, `test_a_canceled_rehearsal_leaves_nothing`, `test_a_rehearsal_whose_connection_is_lost_leaves_nothing`); `tests/integration/test_bulk_import_export.py` (`test_a_rehearsal_says_what_the_two_imports_then_say`)
- **INV-BULK-13.** A template row resolves its driver by name (rejected when the name is
  unknown) and goes through the template create or update functions. The driver's name is
  looked up as INV-BULK-9 looks up a template's: as written first, and trimmed only when
  no driver has it so (issue #2377). A cell of nothing but white space that no driver has
  as its name is therefore an empty one: it names no driver, and is not an unknown name. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_templates`, `_reference_cell`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_template_import_resolves_driver_by_name`, `test_template_import_rejects_unknown_driver`, `test_a_template_import_report_is_exact_and_each_cell_lands`, `test_a_template_row_names_its_driver_and_hypervisor_as_written_then_trimmed`); `services/inventory/tests/test_bulk_service_unit.py` (`test_import_templates_hypervisor_driver_on_device_rejects_via_http_exception`)
- **INV-BULK-14.** A template update row, which only an import without `create_only` has
  (INV-BULK-31), leaves out every column it does not carry or
  leaves empty, so
  an omitted driver, vendor, model, exclusive flag, or other field keeps its stored
  value; an empty `sections` list is left out too (INV-BULK-30). HERD's own export, imported back unchanged, therefore writes to each template
  its own values, whatever characters the names hold. A template stored before a rule that
  would refuse it now may be rejected instead (INV-COL-8): one with a part number of nothing
  but white space is, with the field in the reason, and one with an empty name is, as a row
  without a name. One with an empty part number, which is an empty cell, and one with a name
  of white space are updated. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_templates`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_template_reimport_omitting_vendor_model_preserves_them`, `test_an_export_imported_back_unchanged_changes_nothing_stored`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`, `test_an_export_of_every_kind_of_template_imported_back_changes_nothing_stored`, `test_a_template_import_report_is_exact_and_each_cell_lands`); `services/inventory/tests/test_bulk_service_unit.py` (`test_import_templates_omitting_exclusive_preserves_existing`, `test_import_templates_omitting_driver_preserves_existing`); `services/inventory/tests/test_not_blank.py` (`test_what_an_export_of_rows_stored_blank_does_when_it_is_imported_back`)
- **INV-BULK-30.** A template row, which only an import without `create_only` can report
  `update` (INV-BULK-31), is reported so only when the template then holds
  every value the row carries in the import's columns (issue #2397), as INV-BULK-12 says
  of a device row. The value is the cell's as the import reads it, which is not always the
  cell's own characters: `name`, `driver_name`, `hypervisor_name`, and `port_template_name`
  are read by INV-BULK-8, INV-BULK-13, INV-BULK-15, and INV-BULK-35, a text cell of a CSV file by INV-CSV-3 (a
  `description` of `'=1` is stored `=1`), `exclusive` by INV-BULK-16, the poll interval by
  INV-BULK-28 (`+90` is stored 90), and `sections` as the template routes read them: a key
  that is no part of a section or a field is not kept, a field's `required` of `"yes"` or
  1 is stored `true`, and a number as its `default` is stored as a double, so
  9007199254740993 is stored 9007199254740992. A row whose `template_type`
  is another type than the template's, which cannot change after the create, is rejected,
  dry run included, and none of its values are written, with the reason `the template is
  of type '<its type>' and the row says '<the row's>'; an import cannot change a
  template's type`; a value that is no type is rejected as on a new template. A row whose
  template another request deletes while the row is written is rejected `Template not
  found`. A cell that cannot be read as its column's type rejects the row, on a new
  template and on an update alike (INV-BULK-16, INV-BULK-28). Only an absent, null, or
  empty cell is not given; in a JSON import `0`, `false`, `[]`, and `{}` are values, which
  each column judges. There are two exceptions. A `driver_name`, `hypervisor_name`, or
  `port_template_name` of nothing but white space, that nothing of its kind has as its name,
  is not given either (INV-BULK-13, INV-BULK-15, INV-BULK-35). Nor is an empty `sections` list, in a JSON import, in
  JSON text, and in a CSV cell alike: it keeps the stored sections on an
  update row and rejects a new template, which needs a section. An export writes an empty
  list for a template that has none, and so its file imports back. As for a device row, a
  JSON key that is none of the columns is not read, and the row does not say so. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_import_template_row`, `_template_update`, `_given_cell`, `_RowTemplateType`, `TEMPLATE_OF_ANOTHER_TYPE_REASON`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_a_template_row_and_the_template_then_stored_agree_for_every_column`, `test_a_template_row_that_carries_another_type_is_rejected`, `test_a_template_cell_that_is_not_of_its_columns_type_rejects_the_row`, `test_an_empty_sections_list_is_not_given`, `test_an_export_of_every_kind_of_template_imported_back_changes_nothing_stored`); `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_template_deleted_around_its_import_update_is_a_rejected_row`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_template_deleted_around_its_import_update_is_a_rejected_row`); `tests/integration/test_bulk_import_export.py` (`test_template_rows_update_only_what_they_then_hold`)
- **INV-BULK-15.** A template row resolves its hypervisor by `hypervisor_name` the way it
  resolves its driver (as written first, then trimmed, and rejected `hypervisor not found
  by name: '<name>'` when the name is unknown), so a dynamic template exported from one instance is created on another that
  has a hypervisor and a recipe driver of the same names. The template rules then apply
  as on the interactive routes: a hypervisor on a non-dynamic template, or a dynamic row
  with none, is rejected. An update row that names a hypervisor moves the template to
  it; one that omits the column keeps the stored hypervisor. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_templates`, `template_to_record`); `services/inventory/app/routers/bulk.py` (`export_templates`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_dynamic_template_round_trips_into_an_instance_without_it`, `test_template_import_rejects_unknown_hypervisor_name`, `test_template_import_hypervisor_on_device_template_is_rejected`, `test_template_reimport_moves_dynamic_template_to_named_hypervisor`, `test_a_template_row_names_its_driver_and_hypervisor_as_written_then_trimmed`)
- **INV-BULK-16.** The `exclusive` cell reads true for `1`, `true`, `yes`, or `y` and
  false for `0`, `false`, `no`, or `n`, in any case and with or without white space around it (what
  Python's `str.strip` removes: a tab, a line break, and a no-break space too);
  a JSON import's `true`, `false`, `1`, and `0` read the same. Any other value that is not
  empty rejects the row, on a new template and on an update alike, with `exclusive: must
  be true, yes, y, or 1, or else false, no, n, or 0`; before issue #2397 it read as false,
  so a mistyped cell shared the template. An empty cell reads true on a
  new template and keeps the stored flag on an update row. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_coerce_bool`, `EXCLUSIVE_NOT_A_BOOLEAN_REASON`, `import_templates`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_coerce_bool_string_truthiness`, `test_coerce_bool_empty_returns_default`, `test_an_exclusive_cell_that_is_no_boolean_raises_the_fixed_reason`); `services/inventory/tests/test_bulk.py` (`test_the_csv_exclusive_cell_reads_its_truthy_words_and_an_empty_cell_as_the_default`, `test_a_template_cell_that_is_not_of_its_columns_type_rejects_the_row`)
- **INV-CSV-1.** CSV export passes each free-text cell (device `name` and
  `template_name`; template `name`, `driver_name`, `hypervisor_name`, `port_template_name`, `icon`,
  `description`, `vendor`,
  `model`, `part_number`) through `csv_safe_cell`, which prefixes one quote when the
  first non-space character is `=`, `+`, `-`, `@`, a tab, or a carriage return, or when
  the text is one or more apostrophes followed by such a text: `=x` is written `'=x` and
  `'=x` is written `''=x`, so no two values share a cell (issue #2377). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`records_to_csv`, `DEVICE_CSV_TEXT_COLUMNS`, `TEMPLATE_CSV_TEXT_COLUMNS`); `services/common/herd_common/csv_safety.py` (`csv_safe_cell`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_export_devices_csv_neutralizes_formula_trigger_cells`, `test_export_templates_csv_neutralizes_formula_trigger_cells`); `services/common/tests/test_csv_safety.py` (`test_leading_trigger_is_neutralized`, `test_leading_space_then_trigger_is_neutralized`, `test_apostrophes_before_a_trigger_get_one_more`, `test_no_two_values_share_a_cell_and_every_value_comes_back`)
- **INV-CSV-2.** Enumerations, numbers, booleans, and the `field_data` and `sections`
  JSON cells are never quoted. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`records_to_csv`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_records_to_csv_neutralizes_only_the_named_text_columns`, `test_records_to_csv_json_blob_column_never_quoted_even_if_named_a_text_column`)
- **INV-CSV-3.** CSV import strips one leading quote from a text cell only when what
  follows it is a text the export quotes (INV-CSV-1), so every exported value comes back
  as it was and an apostrophe-led name is kept; JSON import strips nothing. A file
  exported before issue #2377 holds one cell, `'=x`, for both `=x` and `'=x`, and it is
  read as `=x`; its cell for a text with more apostrophes before the trigger is that
  text as it is, and is read with one fewer. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_parse_csv`, `parse_import`); `services/common/herd_common/csv_safety.py` (`csv_unsafe_cell`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_csv_strips_neutralizing_quote_from_named_text_columns`, `test_parse_csv_leaves_apostrophe_led_value_alone`); `services/inventory/tests/test_bulk.py` (`test_device_csv_roundtrip_with_formula_trigger_name`, `test_template_csv_roundtrip_with_formula_trigger_name`, `test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`); `services/common/tests/test_csv_safety.py` (`test_no_two_values_share_a_cell_and_every_value_comes_back`)
- **INV-BULK-17.** The import dialog can run a dry run and lists each rejected row with
  its reason, and it infers the format from the file extension. A refused import shows
  its reason inside the dialog, under the file input as an alert, never in a toast: a
  413, a 422, or a 409 shows the server's detail through `errorDetail` (a body with no
  usable detail shows `Failed to import <label>`). Two refusals of a whole import are a 409:
  a dry run whose turn did not come (INV-BULK-33, TOPO-BULK-27) and, in inventory, a
  deadlock outside the rows, before any of them is stored (INV-ERR-1). A name that is taken
  is never one: it is the reason of its row. A 5xx or no answer, the page's own limit of 5
  minutes included, shows after a dry run `No usable answer came back. Nothing was imported:
  a dry run only checks the file.` and after an import that some or all rows may have been
  imported; a 503 that gives a reason, a 403, and any other refusal show `Failed to import
  <label>` whatever the body says (issue #1575).
  The detail is rendered as text. Choosing another file, starting another run, or
  closing the dialog clears it. The dialog is shared with the devices, templates, and
  topologies pages.
  Known gap, see #2643. \
  Enforced in: `frontend/src/components/ui/BulkImportExport.tsx` (`BulkImportExport`); `frontend/src/lib/errors.ts` (`importErrorText`) \
  Pinned by: `frontend/src/test/components/BulkImportExport.test.tsx` (`runs a dry-run and shows the per-row reject report`, `infers csv format from the file extension`, `BulkImportExport refused import (issue #1575)`, `an import the database refused to end a deadlock says so`, `an import with no usable answer says what may have been imported`, `renders markup in a detail as text, never as HTML`, `clears the reason when another file is chosen`, `clears the reason when a later run succeeds`, `clears the reason when the dialog is closed`)
- **INV-BULK-18.** A dry run is a full rehearsal: every row goes through the same create
  and update functions as a committed import (INV-BULK-10, INV-BULK-13), a later row
  sees an earlier row's create (a name repeated in one file reports `create` then
  `update`, and in a create-only import `create` then `reject`, INV-BULK-31), and a
  rejected row is rolled back to its savepoint, so the dry-run report
  equals the committed report row for row on the same starting data. Another dry run or
  rehearsal at the same time changes nothing in it (INV-BULK-33). A dry run of
  a device file knows only the stored templates; `POST /import/rehearsal` judges devices
  together with the templates they are to be created on (INV-BULK-32). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `_import_device_rows`, `_import_template_rows`); `services/common/herd_common/rehearsal.py` (`rehearsal_session`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_dry_run_rejects_unknown_field_data_key_like_the_commit`, `test_dry_run_rejects_hypervisor_driver_on_device_template_like_the_commit`, `test_device_dry_run_report_matches_commit_row_for_row_and_writes_nothing`, `test_template_dry_run_duplicate_name_in_file_matches_commit`)
- **INV-BULK-33.** Rehearsals of this service take turns (issue #2600): the dry run of a
  device import, the dry run of a template import, and `POST /import/rehearsal` run one at a
  time, whichever route each came by, so no row of one is ever refused or judged otherwise
  for what another one holds. A rehearsal's turn begins before its first statement and ends
  with its transaction. Its file is read before it waits. Within one process the rehearsals
  run in the order in which their files were read, and one that waits holds no database
  connection. Between two
  processes of the service the turn is a PostgreSQL advisory lock of the rehearsal's own
  transaction: the first of each process's queue waits for it on one connection, and which
  process is next is PostgreSQL's to say. The lock is released with the transaction, so none
  is left when a rehearsal fails, is canceled, or loses its connection or its process. SQLite
  has no such lock and is asked for none; there the queue of the process is the whole turn.
  A turn that has not come after `REHEARSAL_TURN_SECONDS` (60 seconds, both waits together)
  answers 409 `Other dry runs are still running, so this one was not started and nothing was
  stored. Send it again in a minute.`, and no row was judged. The bound is on the wait for the
  turn alone: the run has none, and its rows keep the lock timeout they had.
  So a rehearsal also waits for one with which it has no name in common, and a long one
  refuses work that is in order: a dry run took about 4.7 ms for each device on the stack
  where it was measured, so beside one of more than about 12,500 devices every other
  rehearsal can wait its 60 seconds and answer the 409 (at other
  times a device took about two to three times as long, and fewer are enough then). One of
  about 97,000 devices (about 10 MiB) had not ended after 15 minutes. The import page leaves after 5 minutes
  (`LONG_WRITE_LIMIT_MS`), which ends its dry run, but not when its dialog is closed.
  A rehearsal whose client leaves ends at once, waiting or at work, and gives back its turn
  or its place; its answer, 499, reaches nobody and is in the request log. An import that
  commits is not ended so.
  An import that commits takes no turn and waits for none. Where a rehearsal under way holds
  a name or a row that one of its rows needs, that row waits until the rehearsal ends, like
  every write beside an open transaction, and then ends as it would have alone; a later row
  can meet the next rehearsal. One kind of row has a shorter limit of its own, which holds
  here too: an update of a dynamic template that waits more than one second for the
  template's row is refused with INV-TPL-33's answer. In the other direction each row of a
  rehearsal says what is stored at the moment it is judged: beside a commit of the same names
  some read as free and others as taken. A row still reads `the database was unavailable or
  busy; run the import again` where that is so (INV-BULK-28), and where a request that is no
  rehearsal crosses it (INV-BULK-32). \
  Enforced in: `services/common/herd_common/rehearsal.py` (`rehearsal_session`, `while_client_waits`, `turn_key`, `REHEARSAL_TURN_SECONDS`, `TURN_NOT_REACHED_DETAIL`, `CLIENT_LEFT_STATUS`); `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `rehearse_import`, `REHEARSAL_TURN`); `services/inventory/app/routers/bulk.py` (`import_devices_endpoint`, `import_templates_endpoint`, `rehearse_import_endpoint`) \
  Pinned by: `services/inventory/tests/test_rehearsals_take_turns_live_pg.py` (`test_two_at_once_each_say_what_they_say_alone`, `test_twelve_at_once_each_say_what_they_say_alone`, `test_a_commit_beside_a_rehearsal_gets_what_it_gets_alone`, `test_the_one_second_of_a_dynamic_templates_write_is_kept`, `test_waiting_rehearsals_hold_one_connection_of_the_pool`, `test_a_turn_that_does_not_come_in_time_is_refused_in_words`, `test_a_client_that_leaves_while_it_waits_gives_up_its_place`, `test_a_client_that_leaves_ends_its_rehearsal_and_gives_the_turn_back`, `test_a_client_that_leaves_a_commit_does_not_end_it`); `services/common/tests/test_rehearsal_turns_live_pg.py` (`test_rehearsals_of_several_processes_never_overlap`, `test_a_rehearsal_that_fails_or_is_canceled_leaves_no_lock`, `test_a_lost_connection_and_a_refused_row_keep_or_free_the_turn`, `test_a_process_killed_with_the_turn_gives_it_back`, `test_the_bound_is_for_the_turn_and_not_for_the_rows`, `test_a_connection_lost_while_it_waits_is_no_turn_not_reached`, `test_the_wait_in_the_queue_counts_for_the_bound`, `test_another_service_does_not_wait`); `services/common/tests/test_rehearsal.py` (`test_rehearsals_run_one_after_the_other_in_the_order_they_came`, `test_rehearsals_of_different_turns_do_not_wait`, `test_a_failed_and_a_canceled_rehearsal_give_the_turn_to_the_next`, `test_a_turn_that_does_not_come_is_a_409_and_holds_no_connection`, `test_sqlite_is_asked_for_no_lock`, `test_a_queue_belongs_to_its_event_loop`, `test_work_whose_client_waits_ends_as_it_would_alone`, `test_work_ends_with_its_client_and_is_cleaned_up_first`, `test_a_canceled_request_ends_its_work_first`); `tests/unit/test_rehearsal_turns.py` (`test_each_service_has_one_turn_of_its_own`, `test_the_wait_for_a_turn_leaves_half_of_an_imports_time_for_its_rows`)
- **INV-BULK-19.** `format` is `csv` or `json` (default `json`); any other value answers
  422. \
  Enforced in: `services/inventory/app/routers/bulk.py` (`export_devices`, `import_devices_endpoint`); `services/inventory/app/services/bulk_service.py` (`parse_import`) \
  Pinned by: `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_import_unknown_format_rejected`); `services/inventory/tests/test_bulk.py` (`test_a_format_other_than_csv_or_json_is_refused_naming_the_parameter`)
- **INV-BULK-20.** A file that is not valid UTF-8 answers 422 `Import file must be UTF-8
  encoded; re-save it as UTF-8 and retry` for the whole file, and nothing is written. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`parse_import`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_non_utf8_import_file_is_422_naming_the_encoding`)
- **INV-BULK-22.** A JSON import file whose parsed document holds a lone surrogate (an
  escape such as `\ud800` with no pair) anywhere, a value, a key, or nested, answers 422
  `Import file holds a lone surrogate escape, which is not valid text; fix it and retry`
  for the whole file, and nothing is written. A CSV row whose JSON cell (`field_data`,
  `sections`) holds one is rejected with the reason `a JSON cell holds a lone surrogate
  escape, which is not valid text`, and the other rows are judged on their own. The
  file is a multipart upload, which the shared body check (OPS-VALID-6) passes through,
  so the importer checks the JSON it parses itself. Before issue #1456's sweep a device or
  template name holding one made the report unencodable (a 500), and one in
  `field_data` was stored, so every later read of the device could not encode it. A
  character outside the BMP written as an escaped pair is imported. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_parse_json`, `_coerce_json_cell`, `IMPORT_NOT_TEXT_DETAIL`, `JSON_CELL_NOT_TEXT_REASON`); `services/common/herd_common/validation_errors.py` (`holds_lone_surrogate`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_a_json_import_holding_a_lone_surrogate_is_a_fixed_422`, `test_a_csv_json_cell_holding_a_lone_surrogate_rejects_that_row_only`)
- **INV-BULK-24.** A row whose `field_data` (device) or `sections` (template) is JSON
  text, a CSV cell or a JSON string in a JSON import, that the parser refuses for its
  shape, nested deeper than its C recursion budget or holding an integer literal longer
  than 4,300 digits (the bounds of INV-BULK-4), is rejected with the fixed reason `a
  JSON cell is nested too deeply or holds a number too long to read`, and the other rows
  are judged on their own. Such text with a syntax error is still rejected with the
  decoder's message, which names a position and no content. Before issue #1511 the row
  was rejected with Python's own exception text. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_coerce_json_cell`, `JSON_CELL_UNREADABLE_REASON`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_a_json_cell_the_parser_refuses_raises_the_fixed_reason`, `test_a_json_cell_just_under_the_bounds_still_parses`, `test_a_json_cell_syntax_error_keeps_the_decoder_error`, `test_a_csv_json_cell_the_parser_refuses_rejects_that_row_only`, `test_a_json_string_cell_the_parser_refuses_rejects_that_row_only`)
- **INV-BULK-25.** A CSV import is read through the shared reader `read_csv_rows`:
  `\n`, `\r\n`, and bare `\r` line endings are all read as line ends (a file saved with
  classic Mac line endings imports), a bare `\r` in an unquoted cell ends the line and
  the rest of the cell starts the next row, a line break inside a quoted cell is kept,
  and a cell may be as long as the file, since the csv module's process-wide field
  limit (131,072 characters by default) is raised to the length of the text, when that
  is longer, for the read and put back after it. Two reads at once (two imports, each
  on its worker thread, INV-BULK-27) take turns: the raise, the read, and the restore
  run under one lock, so a read never puts the limit back under another read still in
  progress. Anything the csv module still refuses answers 422
  `Invalid CSV: line <n> could not be read; fix it and retry` for the whole file, where
  `<n>` is the number of physical lines the reader had read (the header is line 1), and
  nothing is written, dry run included; the detail carries no cell and none of the
  module's own text. With the line endings and the field limit handled, no input tried
  on Python 3.12 or 3.14 reaches that answer; it covers any refusal the module still
  has or adds later. A NUL character, an unterminated quote, or a quote inside an
  unquoted cell is read, not refused, and the row is judged by the row rules. Known
  gap, see #2611. Before issue #1574 a cell over 131,072 characters or a bare `\r`
  outside quotes answered 500, so a template whose icon is a data URL over that length
  exported to CSV and could not be imported back. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_parse_csv`); `services/common/herd_common/csv_import.py` (`read_csv_rows`, `CSV_UNREADABLE_DETAIL`, `_field_limit_for`, `_FIELD_LIMIT_LOCK`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_a_device_name_past_the_field_limit_is_judged_not_a_500`, `test_a_field_data_cell_past_the_field_limit_is_read`, `test_a_template_description_past_the_field_limit_is_read`, `test_a_template_with_a_large_icon_round_trips_through_csv`, `test_every_line_ending_imports_the_same_devices`, `test_a_bare_cr_in_an_unquoted_cell_ends_the_line`, `test_csv_the_module_reads_leniently_is_judged_not_a_500`, `test_a_csv_the_module_refuses_is_a_fixed_422_and_writes_nothing`); `services/inventory/tests/test_bulk_service_unit.py` (`test_parse_csv_reads_every_line_ending`, `test_parse_csv_reads_a_cell_past_the_default_field_limit`, `test_parse_import_answers_the_fixed_422_for_a_csv_error`); `services/common/tests/test_csv_import.py` (`test_every_line_ending_reads_the_same_rows`, `test_a_bare_cr_in_an_unquoted_cell_ends_the_line`, `test_a_line_break_inside_a_quoted_cell_is_kept`, `test_a_cell_past_the_default_field_limit_reads`, `test_the_limit_is_raised_only_during_the_read`, `test_a_csv_error_answers_the_fixed_422_naming_the_line`, `test_a_csv_error_puts_the_previous_limit_back`, `test_input_the_csv_module_reads_leniently`, `test_two_overlapping_reads_never_put_the_limit_back_under_each_other`)
- **INV-BULK-26.** A JSON import item that is not an object (a list, string, number,
  boolean, or null) is rejected with the reason `row is not an object`, and an object
  whose `name` is present, not null, and not a string is rejected with `name: must be a
  string`; both rows carry no identity, and every other row is judged on its own
  (INV-BULK-7). An absent or null name, an empty string name, or a blank one that no
  stored row has as written (INV-BULK-8), keeps the reason `missing required field:
  name` (INV-BULK-9). The check runs before
  anything reads the item. Before issue #1573 an item that is not an object, or a
  `name` that is a nonzero number, `true`, or a non-empty list or object, answered 500,
  and on a committing import the rows before it had already been written; a `name` of
  `0`, `false`, `[]`, or `{}` was rejected `missing required field: name` and is now
  rejected `name: must be a string`. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`_row_shape_reason`, `_import_device_rows`, `_import_template_rows`, `ROW_NOT_AN_OBJECT_REASON`, `NAME_NOT_A_STRING_REASON`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_an_item_that_is_not_an_object_is_a_rejected_row`, `test_an_item_whose_name_is_not_a_string_is_a_rejected_row`, `test_a_null_or_empty_name_is_still_the_missing_name_reason`, `test_the_items_wrapper_rejects_a_non_object_item_the_same_way`, `test_a_committing_import_reports_the_rows_before_a_bad_item`); `services/inventory/tests/test_bulk_service_unit.py` (`test_row_shape_reason`); `tests/integration/test_bulk_import_export.py` (`test_device_import_item_that_is_not_an_object_is_a_rejected_row`)
- **INV-BULK-23.** An import upload larger than `IMPORT_UPLOAD_BYTES` (10 MiB) answers
  413 with the body limit's one item, `{"type": "body_too_large", "loc": ["body"], "msg":
  "Request body is larger than <limit> bytes"}`, and nothing is parsed or written. The
  route's own `extends_body_limit` bound covers the whole multipart envelope; this is the
  exact per-file bound, applied to the bytes read. The read asks for one byte past the
  bound, so the check is exact and a file one byte over it is refused, and the cap does
  not grow when an operator raises `MAX_REQUEST_BODY_BYTES` the way the envelope does.
  The same holds for a file sent chunked with no `Content-Length`. Before the route
  runs, the body limit (OPS-VALID-9 in `operations-and-observability.md`) has already
  refused a body over the envelope, the default limit plus `IMPORT_UPLOAD_BYTES`, with
  the same 413 naming that larger limit, however the body was sent: one that declares
  more is refused before any of it is read, and one sent chunked, or declaring less
  than it sends, once the app has read past the limit, so at most the limit plus the
  one chunk that crossed it is read. An urlencoded body is read as a form through
  that limit; any other body that is not a form (JSON included) is not read at all,
  and the route's admin gate answers. Starlette spools an upload within the envelope
  to a temporary file before the route reads it, so this per-file bound bounds what is
  copied out of the spool into memory. The same bound and answer apply to cabling's
  topology import (`TOPO-BULK-20`). \
  Enforced in: `services/inventory/app/routers/bulk.py` (`IMPORT_UPLOAD_BYTES`, `_read_capped`); `services/cabling/app/routes/bulk.py` (`_read_capped`); `services/common/herd_common/validation_errors.py` (`LimitRequestBody`, `extends_body_limit`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_a_bulk_upload_over_the_bound_is_refused_before_any_parse`, `test_an_upload_at_the_bound_is_accepted`, `test_the_bound_is_exact_one_byte_over_is_refused`, `test_the_templates_import_is_held_to_the_same_bound`, `test_the_read_asks_for_exactly_one_byte_past_the_bound`, `test_a_streamed_upload_with_no_length_is_held_to_the_exact_file_bound`); `services/inventory/tests/test_request_body_limit.py` (`test_an_upload_route_takes_its_own_limit`, `test_an_import_body_over_its_limit_is_413_however_it_is_sent`, `test_a_raw_form_body_over_an_import_limit_is_413_and_read_no_further`, `test_a_raw_body_that_is_not_a_form_is_never_read`); `services/cabling/tests/test_bulk.py` (`test_a_topology_upload_over_the_bound_is_a_413`, `test_the_bound_is_exact_one_byte_over_is_refused`, `test_the_read_asks_for_exactly_one_byte_past_the_bound`)
- **INV-BULK-27.** An import's file work and an export's rendering run off the event
  loop, so the service answers other requests between their steps; a single C call within that work still holds the loop for its own length: each
  whole-file JSON decode and the lone surrogate scan's serialization of the parsed
  document (from about 20 ms to about 130 ms and from about 35 ms to about 75 ms for a 10 MiB file on one core, more the smaller and more numerous its items; on Python 3.13 and later a JSON export's render is one such call as well). The decode, the CSV or
  JSON parse, the lone surrogate scan, and the decode of each row's JSON text cell
  (`field_data` for a device, `sections` for a template) run on a worker thread before
  the import's first query; an export renders its records into one body the same way,
  and the device export chooses its records (INV-BULK-29) on that thread, in the same
  call, before the render.
  The threads are the shared `run_bulk_work`'s: anyio worker threads, never asyncio's
  default executor (the one `loop.getaddrinfo` resolves names on, see issue #1416),
  and at most `BULK_WORK_THREADS` (2) of them run bulk work at once in the process, for
  every import and export route together; more work waits for a slot, with no bound
  on the wait. A request cancelled while its work runs gives its slot back only when
  the thread ends; one cancelled while it waits takes none and runs nothing. The row
  loop, each row's schema checks and create or update, and every database call stay on
  the event loop in the request's session. A cell's decode, its value or the reason
  chosen for its error (INV-BULK-28; for a syntax error, the decoder's message), is
  applied where the row loop reads the cell; only the reason is kept, never the
  exception, which would keep the whole upload alive in a reference cycle. So every
  row's outcome and reason are the ones an on-loop decode gave (INV-BULK-9,
  INV-BULK-24).
  Before issue #1417 all of this ran on the event loop: measured on one core, a 10 MiB
  JSON file held it about 120 ms, and a 10 MiB CSV file from about 0.3 s to about 1.4 s,
  more the shorter and more numerous its rows. An export closes its database session
  before it waits for a slot, so it holds no pooled connection while it waits or
  renders. \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`import_devices`, `import_templates`, `_read_device_import`, `_read_template_import`, `_decode_json_cells`, `_DecodedCell`, `_CellDecodeError`, `_coerce_json_cell`); `services/inventory/app/routers/bulk.py` (`_export_response`); `services/common/herd_common/bulk_work.py` (`run_bulk_work`, `bulk_work_limiter`, `BULK_WORK_THREADS`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_another_request_is_served_while_an_import_parse_is_held`, `test_a_csv_json_cell_is_decoded_off_the_loop`, `test_a_cell_decoded_with_the_file_keeps_the_outcome_the_row_loop_gave`, `test_a_template_sections_cell_is_decoded_with_the_file`, `test_the_import_never_takes_the_default_executor`, `test_an_export_is_rendered_off_the_loop`, `test_the_device_export_chooses_its_records_off_the_loop`, `test_an_export_holds_no_connection_while_it_renders`, `test_two_concurrent_csv_import_reads_with_long_cells_both_read`); `services/inventory/tests/test_bulk_service_unit.py` (`test_decode_json_cells_wraps_text_cells_and_leaves_the_rest`, `test_a_decoded_cell_raises_what_the_decode_raised_where_the_row_reads_it`, `test_a_failed_cell_decode_leaves_no_reference_cycle`, `test_identical_failed_cells_share_one_reason_and_hold_no_exception`, `test_a_decoded_cell_is_not_an_empty_cell`); `services/common/tests/test_bulk_work.py` (`test_two_threads_at_most`, `test_anyio_is_handed_the_modules_own_worker_limiter`, `test_work_that_fails_after_its_caller_left_logs_nothing`, `test_the_work_runs_on_a_worker_thread_and_returns_its_result`, `test_an_exception_comes_back_unchanged`, `test_the_work_never_takes_the_default_executor`, `test_at_most_the_bound_runs_at_once_and_a_third_waits`, `test_a_cancelled_caller_keeps_its_slot_until_its_thread_ends`, `test_a_caller_cancelled_while_it_waits_takes_no_slot_and_runs_nothing`)
- **INV-BULK-28.** A rejected row's reason, device or template, CSV or JSON, committed
  or dry run, is wording the importer chooses by the failure's class, never the text
  of an exception, and so are its log lines. A refusal raised by the create or update
  functions keeps its detail (section 9; one whose detail is not a string is `the row
  could not be imported`): a duplicate name or a missing reference the database finds
  at the write or the commit is answered by those functions' own details (INV-DEV-1, INV-DEV-11,
  INV-TPL-3, INV-TPL-14). A schema error keeps INV-BULK-9's `<field>: <message>`, a
  value past its column's bound among them (INV-COL-1 to INV-COL-3, INV-POLL-5), and a
  row name holding a NUL character is that schema error, `name: Value holds a NUL
  character, which no database column takes` (INV-COL-2), checked before the importer
  looks the name up and before the name's length bound, so a name past 255 characters
  holding a NUL is rejected with this reason, not the length one. The JSON cell reasons of INV-BULK-22 and INV-BULK-24 are unchanged. A refusal the database raises
  outside those functions is named by its SQLSTATE, read from the error asyncpg gives
  or mapped from SQLite's extended error code, never from the message. A connection
  the driver reports lost, or an SQLSTATE of class 08 (connection), 40 (transaction
  rollback: a serialization failure or a deadlock), 53 (insufficient resources), or
  57 (operator intervention: a cancelled statement or a statement timeout), is
  rejected `the database was unavailable or busy; run the import again`. Otherwise
  the reason is `the database refused the row: ` followed by the refusal's class: `a
  value that must be unique is already in use` (23505), `a record the row refers to
  does not exist` (23503), `a required value is missing` (23502), `a value is outside
  what the database allows` (23514), `a value breaks a database constraint` (any other
  code of class 23), `a value is longer than its column allows` (22001), `a number is
  out of range for its column` (22003), `a value holds a character the database
  cannot store, such as a NUL` (22021, 22P05), and `a value does not fit the type of
  its column` (any other code of class 22). No reason names a constraint. Any other
  SQLSTATE, or none, is `the database refused the row`, and so is a SQLAlchemy error
  that is not a driver error (`InvalidRequestError`, for example), except a
  `PendingRollbackError`, which reads the unavailable reason: the row loop rolls back
  after every failed row, so it arises only for a row tried after the session's
  connection was lost; any other failure is `the row could not be imported`. The service logs a
  warning naming the SQLSTATE for a driver error, and only the exception's class name
  for any other failure. In a JSON import, a `template_name`, `driver_name`, or
  `hypervisor_name` that is present, not null, and not a string (0 and false
  included, which were read as absent) is rejected `<column>: must be a string`; a
  `field_data` or `sections` value that is a number or a boolean, `a JSON cell must
  be an object, a list, or JSON text`; and in either format a poll interval that
  `int` cannot read (text that is not an integer, a list, an object, infinity, or
  NaN), or a JSON number with a fraction (a template row's was cut to the whole number
  before issue #2397), `poll_interval_seconds: must be a whole number`. The text of a poll
  interval is what Python's `int` reads: decimal digits, those of other scripts too, with
  or without a sign, white space around them, and single underscores between them, so
  `+90`, ` 90 `, and `9_0` are each 90; a JSON number with no fraction, `90.0`, is 90 too.
  A refused row is rolled back and the rows after it are judged on
  their own (INV-BULK-7). \
  Enforced in: `services/inventory/app/services/db_refusal.py` (`sqlstate_of`, `SQLITE_SQLSTATES`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`, `SQLITE_SQLSTATES`); `services/inventory/app/services/bulk_service.py` (`_row_failure_reason`, `_database_reason`, `_http_reason`, `_text_cell`, `_coerce_int`, `_coerce_json_cell`, `_decode_json_cells`, `_RowReasonError`, `_RowName`, `DATABASE_REFUSED_REASON`, `DATABASE_UNAVAILABLE_REASON`, `_TRANSIENT_SQLSTATE_CLASSES`, `ROW_UNEXPECTED_REASON`, `CELL_NOT_A_STRING_REASON`, `POLL_NOT_A_WHOLE_NUMBER_REASON`, `JSON_CELL_NOT_JSON_REASON`) \
  Pinned by: `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_device_rows_past_a_column_bound_name_the_field`, `test_template_rows_past_a_column_bound_name_the_field`, `test_a_refusal_raised_outside_the_service_functions_gets_its_fixed_reason`, `test_a_template_whose_driver_goes_before_its_insert_gets_the_fixed_reason`, `test_a_device_name_taken_before_its_insert_gets_the_fixed_reason`); `services/inventory/tests/test_bulk_service_unit.py` (`test_a_refused_row_is_named_by_its_sqlstate`, `test_a_row_whose_connection_was_lost_is_named_unavailable`, `test_a_row_sqlite_refuses_is_named_by_its_error_code`, `test_a_row_that_fails_otherwise_keeps_no_text`, `test_a_poll_cell_that_is_not_a_whole_number_raises_the_fixed_reason`, `test_a_json_cell_that_is_not_json_raises_the_fixed_reason`, `test_a_cell_decode_that_fails_otherwise_keeps_the_chosen_reason`); `services/inventory/tests/test_bulk.py` (`test_a_template_poll_interval_with_a_fraction_is_rejected_never_cut`, `test_a_row_the_database_refuses_is_reported_by_its_class_through_the_route`, `test_a_cell_of_the_wrong_kind_is_rejected_with_a_fixed_reason`, `test_a_csv_poll_cell_that_is_not_a_number_is_rejected_with_a_fixed_reason`, `test_a_device_poll_interval_with_a_fraction_is_rejected_never_cut`, `test_an_unexpected_row_failure_is_reported_without_its_text`); `services/inventory/tests/test_column_bounds.py` (`test_the_device_importers_name_the_field_a_row_breaks`, `test_the_template_importers_name_the_field_a_row_breaks`, `test_an_import_row_name_is_checked_for_a_nul_before_its_length`); `tests/integration/test_bulk_import_export.py` (`test_template_import_rows_past_a_column_bound_name_the_field`)
- **INV-BULK-21.** A device export, CSV or JSON, leaves out every dynamic-instance device
  (a device carrying a `request_id`); every other device is exported, except a device
  whose stored `field_data` nests past the depth bound (INV-BULK-29). An instance device
  lives only as long as its reservation, and its dynamic template cannot hold a device,
  so its row would be rejected on another instance (`Template is not a device
  template`) and would update the live instance device on its own. \
  Enforced in: `services/inventory/app/routers/bulk.py` (`export_devices`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_device_export_leaves_out_instance_devices`, `test_device_export_with_instance_device_imports_clean_on_a_fresh_stack`, `test_device_export_reimported_on_its_own_stack_leaves_instance_device_alone`)
- **INV-BULK-29.** A device export, CSV or JSON, leaves out every device whose stored
  `field_data` nests deeper than 63 levels (`JSON_OBJECT_MAX_DEPTH`, INV-DEV-19), its
  whole record, and exports every other device as stored, a `field_data` at exactly
  63 levels included, with 200. Each export logs one WARNING per device it leaves out,
  with `action` `device_left_out_of_export` and `device_id`, naming no key and no
  content, and its response carries `X-Export-Skipped: <n>`, the number of devices it
  left out for depth (`0` when none is), for JSON and CSV alike; the header has the
  name cabling's topology export uses (TOPO-BULK-24), and the template export does not
  carry it. Only a row stored before issue #1842 can be one (INV-COL-7). The row is left
  out rather than refused or trimmed: a refusal naming the device would fail every
  other device's export for one row, and a record with keys left out (INV-DEV-19's
  read rule) would, imported back, replace the stored value with the partial one
  (INV-BULK-12); left out, an import of the file does not touch the row, which the
  importer would reject anyway (INV-COL-7). The test is the bound, not whether the
  value renders, so the file does not depend on the interpreter: before issue #1857 a
  JSON export holding a `field_data` nested past the interpreter's recursion limit
  (about 990 levels on Python 3.12) answered 500 for the whole file, and a CSV export
  wrote one that deep whole (to about 9,997 levels). The admin finds the device by the id the warning names and
  deletes it or replaces its `field_data` (INV-DEV-19). \
  Enforced in: `services/inventory/app/services/bulk_service.py` (`exportable_device_records`); `services/inventory/app/routers/bulk.py` (`export_devices`, `_export_response`, `_choose_and_render`, `EXPORT_SKIPPED_HEADER`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`, `JSON_OBJECT_MAX_DEPTH`) \
  Pinned by: `services/inventory/tests/test_field_data_depth.py` (`test_the_export_leaves_out_a_row_stored_past_the_bound_with_one_warning`, `test_the_export_carries_a_row_stored_at_the_bound_whole_with_no_warning`, `test_the_export_counts_the_devices_it_leaves_out_in_x_export_skipped`, `test_the_export_keeps_a_record_exactly_when_its_field_data_is_within_the_bound`); `services/inventory/tests/test_bulk.py` (`test_device_export_reimported_leaves_a_device_left_out_for_depth_untouched`, `test_the_device_export_chooses_its_records_off_the_loop`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_row_stored_2000_levels_deep_is_left_out_of_the_export_and_refused_by_the_diff`); `tests/unit/test_export_skipped_header.py` (`test_both_exports_name_the_skipped_count_x_export_skipped`)

**Out of scope.** Topology import and export (`topology.md`). Ports and device groups
are not exported or imported.

### 8.13 Device delete guard

**What it does.** An admin cannot delete a device while a live reservation still
depends on it or while a cable still names it; the refusal says which, so the admin
can cancel the booking or remove the cables first.

**Surfaces.** Route `DELETE /devices/{id}`; the device page and the inventory page's
bulk delete show the refusal (INV-DEV-13, INV-LIST-15).

**Rules.**

- **INV-DEL-1.** An unknown device id answers 404 before any upstream is asked. \
  Enforced in: `services/inventory/app/routers/devices.py` (`delete_device_by_id`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_delete_device_not_found`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`, `test_an_unknown_device_delete_answers_404_before_the_guard_asks_anyone`)
- **INV-DEL-2.** The guard asks reservations' `GET /internal/by-device/{id}` for the
  reservations booking the device and counts those in `PENDING`, `PENDING_PROVISION`,
  or `ACTIVE`, and asks cabling's `GET /internal/forks/by-device/{id}` for the
  reservations whose non-archived fork wiring names the device. \
  Enforced in: `services/inventory/app/services/reservation_guard.py` (`find_blocking_reservations_for_device`, `_BLOCKING_STATUSES`); `services/inventory/app/services/device_delete_guard.py` (`find_cabling_dependents_for_device`) \
  Pinned by: `services/inventory/tests/test_device_config_restore_reservation_guard.py` (`test_find_blocking_reservations_filters_non_blocking_statuses`); `services/inventory/tests/test_device_delete_guard.py` (`test_cabling_call_shape`, `test_matrix`)
- **INV-DEL-3.** When either answer names a reservation, the delete answers 409
  `{"error": "device_in_use", "reservation_ids", "transit_reservation_ids",
  "transit_reservations"}`:
  `reservation_ids` is the sorted union of both sources and `transit_reservation_ids`
  the sorted ids that hold the device only as a fork hop. `transit_reservations` lists
  those last ones in the same order as `{id, purpose, owner_name}` (issue #2153), read
  through reservations' `POST /internal/names` (`reservations.md` RES-INTERNAL-9), the
  purpose one line of at most 120 characters or null; the route is an admin's, who may
  see every reservation. An entry whose name could not be read is its `id` alone, and
  the delete is refused all the same. \
  Enforced in: `services/inventory/app/services/device_delete_guard.py` (`assert_device_deletable`) \
  Pinned by: `services/inventory/tests/test_device_delete_guard.py` (`test_matrix`, `test_member_whose_fork_also_touches_device_is_not_transit_only`, `test_a_transit_holder_that_cannot_be_named_is_its_id_and_the_refusal_stands`, `test_no_name_is_read_for_a_member_alone`); `services/inventory/tests/test_devices.py` (`test_delete_device_blocked_by_active_reservation`, `test_delete_device_blocked_as_transit_hop_only`); `tests/integration/test_device_delete_guard.py` (`test_delete_blocked_by_active_reservation_then_succeeds_after_cancel`, `test_transit_switch_on_live_fork_blocks_delete_until_cancel`)
- **INV-DEL-4.** Otherwise, when cabling reports any connection naming the device, the
  delete answers 409 `{"error": "device_cabled", "connection_count",
  "connection_ids"}` with the true count and cabling's sorted, capped id sample;
  `device_in_use` wins when both apply. \
  Enforced in: `services/inventory/app/services/device_delete_guard.py` (`assert_device_deletable`) \
  Pinned by: `services/inventory/tests/test_device_delete_guard.py` (`test_cabled_detail_ids_are_sorted_and_count_is_the_true_total`, `test_matrix`); `services/inventory/tests/test_devices.py` (`test_delete_device_blocked_while_cabled`); `tests/integration/test_device_delete_guard.py` (`test_cabled_unreserved_device_blocks_delete_until_cables_removed`)
- **INV-DEL-5.** The guard fails closed with 503 `Could not verify device is not in use`
  when reservations or cabling is unreachable or answers non-200, when no internal
  token is configured, or when cabling's body cannot be used: `read_json_body` refuses it
  (not JSON, nested past the decoder's recursion limit, or not an object), or it lacks or
  mistypes `reservation_ids` or `connection_ids` (each a list of UUID strings) or
  `connection_count` (a JSON integer at or above 0, never a boolean). The log carries the
  fixed reason, never the body or an exception's text (issue #2032). \
  Enforced in: `services/inventory/app/services/device_delete_guard.py` (`assert_device_deletable`, `find_cabling_dependents_for_device`, `UNVERIFIABLE_DETAIL`) \
  Pinned by: `services/inventory/tests/test_device_delete_guard.py` (`test_cabling_non_200_is_503`, `test_cabling_unparseable_body_is_503`, `test_missing_internal_token_is_503`, `test_old_cabling_build_without_new_keys_blocks_delete_with_503`); `services/inventory/tests/test_devices.py` (`test_delete_device_blocked_by_reservation_upstream_unreachable_503`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_device_delete_answers_503_on_an_unusable_cabling_body`, `test_usable_empty_answers_let_the_writes_through`)
- **INV-DEL-6.** A 200 from reservations whose body is not a JSON list of objects, each
  with a UUID `id` and a string `status` (an entry whose status cannot be read is not
  "not blocking", issue #2032), is unverifiable like a non-200 answer: the delete answers the 503 of INV-DEL-5 and the
  device is not deleted. The config-version restore, which asks the same lookup, answers
  503 `reservations service returned an unparseable body while checking active
  reservations`. \
  Enforced in: `services/inventory/app/services/reservation_guard.py` (`find_blocking_reservations_for_device`) \
  Pinned by: `services/inventory/tests/test_device_delete_guard.py` (`test_reservations_unparseable_body_blocks_delete_with_503`); `services/inventory/tests/test_device_config_restore_reservation_guard.py` (`test_find_blocking_reservations_unparseable_body_raises_503`); `services/inventory/tests/test_peer_body_reads.py` (`test_a_device_delete_and_a_restore_answer_503_on_an_unusable_reservations_body`)
- **INV-DEL-7.** With both answers empty the device is deleted (204). There is no force
  flag. A device already gone when the delete runs, after the guard passed, answers 404
  `Device not found`. \
  Enforced in: `services/inventory/app/routers/devices.py` (`delete_device_by_id`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_delete_device_proceeds_when_no_blocking_reservations`); `tests/integration/test_device_delete_guard.py` (`test_delete_succeeds_for_unreserved_device`); `services/inventory/tests/test_refusal_wording.py` (`test_a_device_deleted_after_the_guard_answers_404`)
- **INV-DEL-8.** The guard and the delete are not atomic: a reservation or cable created
  between the check and the commit is not seen. A fork is archived when its reservation
  ends, before execution's asynchronous teardown, so a delete just after a cancel can
  precede the release of the device's wiring (recorded in the
  `device_delete_guard.py` module docstring). \
  Enforced in: `services/inventory/app/routers/devices.py` (`delete_device_by_id`) \
  Pinned by: none
- **INV-DEL-9.** The internal dynamic-instance delete is exempt from this guard by
  decision: its caller is the owning reservation's own teardown (recorded in the
  `delete_dynamic_device_internal` docstring). So it asks cabling nothing: a cable of the
  instance has to be removed before it is called. \
  Enforced in: `services/inventory/app/routers/devices.py` (`delete_dynamic_device_internal`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_delete_204`)

**Out of scope.** Integration tests delete a device's cables before the device through
`delete_device_checked` in `tests/integration/_device_teardown.py`; that is a test
convention, not a service rule.

- **INV-DEL-10.** A removal on an inventory page shows its outcome and then what is
  stored (issue #1782). Every route behind them answers its 4xx and its 503 before it
  removes anything and removes in one commit (the removal route table,
  `frontend/src/test/removal/removalRoutes.ts`, gives each route's reason), so a refusal
  (a 4xx, a 503) shows the server's text in a toast, or the page's fallback when it has
  none; a removal with no usable answer (no answer, an unreadable one, a 500, a gateway
  502, 503, or 504) says it may have happened, in a toast that stays until dismissed: the
  device page's delete (refusals worded by `deleteDeviceErrorMessage`, `No usable answer came back, so the device may have been deleted. Check the list before trying again.`),
  the ports section's delete (refusals worded by `deletePortErrorText`, `No usable answer came back, so the port may have been deleted. Check the list before trying again.`),
  and the deletes on the Templates, Drivers, Hypervisors, and Device Groups pages and the
  device group page (`Failed to delete template`, `driver`, `hypervisor`, `device group`,
  with the matching lost text), and the device group page's removal of devices and of
  user groups (`Failed to remove devices`, `Failed to remove user groups`;
  `No usable answer came back, so the devices may have been removed from the group. Check the list before trying again.`,
  `No usable answer came back, so the user groups may have been removed from the device group. Check the list before trying again.`). The Inventory page's
  Delete Selected sends one delete per device and folds each by the same rule: `Deleted
  N device(s)`; `Deleted N, failed M` for refusals, with `K still cabled: remove their
  cables first` when any was refused as cabled; and, for rows with no usable answer,
  `No usable answer came back for K device(s), so it (they) may have been deleted. Check
  the list before trying again.`, in a toast that stays until dismissed; Delete Selected
  is disabled while its deletes are out. Whatever the outcome the page's list (and, for
  the device page, the device) is read again, and no message waits for that read. After
  a removal the server took (on the Hypervisors page, an edit too), nothing on the page
  acts again on the old view, and before a success, or after the read after it, no read
  holds anything (`useReadAfterAction`, issue #1799): every row's Delete on the
  Templates, Drivers, and Device Groups pages and in the ports section, every row's Edit
  and Delete on the Hypervisors page, and the Inventory page's Delete Selected after a
  delete that took at least one device, are held (`aria-disabled`, their click ignored,
  focus kept, so the Edit an edit dialog gives focus back to keeps it) from that success
  until the list read after it (the one it started, or the next one when the page was
  left before the answer) has landed or failed, whenever the rows shown were stored
  before that success, the page left and opened again meanwhile included; when that read
  fails they are free again and the page shows its load error, and a later read holds
  nothing. After its own move the server took, either way, each of the device group
  page's transfer lists shows `Loading...` in place of its items and arrows until the
  group read after it has landed or failed, by the same rule. The device page and the
  device group page leave for their list. The Inventory page's summary is built by
  `summarizeBulk`, and a refused row and a row with no usable answer stay selected while
  a deleted row leaves the selection with the list read (INV-LIST-12), as on the
  Topologies and Reservations pages. The delete confirmations on the device page, in the
  ports section, and on the Templates and Hypervisors pages name the item in a `<bdi>`
  holding `containedText` of it and broken anywhere (`BREAK_ANYWHERE_CLASS`; CONVENTIONS,
  Toasts), so no character of the name reorders the sentence around it (issue #1854). \
  Enforced in: `frontend/src/pages/DevicePage.tsx` (`handleDelete`, `DELETE_ANSWER_LOST_TEXT`); `frontend/src/components/devices/PortsSection.tsx` (`handleDelete`); `frontend/src/pages/TemplatesPage.tsx` (`handleDelete`); `frontend/src/pages/admin/DriversPage.tsx` (`handleDelete`); `frontend/src/pages/admin/HypervisorsPage.tsx` (`handleDelete`); `frontend/src/pages/admin/DeviceGroupsPage.tsx` (`handleDelete`); `frontend/src/pages/admin/DeviceGroupDetailPage.tsx` (`handleDelete`, `handleRemoveDevices`, `handleRemovePermissions`); `frontend/src/pages/InventoryPage.tsx` (`handleBulkDelete`, `bulkDeletingRef`); `frontend/src/api/inventory.ts` (`useDeleteDevice`, `useBulkDeleteDevices`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`, `bulkAnswerLostSentence`, `toastBulkOutcome`); `frontend/src/pages/InventoryPage.tsx` (`listRead`); `frontend/src/lib/reservationBulk.ts` (`summarizeBulk`); `frontend/src/components/ui/TransferList.tsx` (`TransferList`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`, `the Inventory page's Delete Selected is disabled while its deletes are out, and a repeat sends nothing`); `frontend/src/test/removal/removalScan.test.ts` (`every call of a removal hook outside src/api has a row, and every row is such a call`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/transferLists.test.tsx` (`shows Loading while the group is read again, sends the moved item nowhere, then shows it moved`); `frontend/src/test/pages/InventoryPage.test.tsx` (`keeps a refused row and a listed row with no usable answer selected, and drops the deleted ones once the list is read`, `says they may have been deleted, in the plural, when two rows get no usable answer`); `frontend/src/test/removal/refetchWait.test.tsx` (`a failure reaches the caller while the read it starts is still held`); `frontend/src/test/removal/readAfterAction.test.tsx` (`a window-focus refetch leaves the row actions free, and focus stays on the one the user is on`, `an invalidation by another component leaves the row actions free`, `a page change leaves the shown rows' actions free while the next page is read`, `after a delete the server took, the rows' Edit and Delete are held until its read lands, and a click or Enter does nothing`, `after an edit the server took, the Edit that opened the dialog keeps focus when it gets it back, and ignores Enter until the read lands`, `when the read after a success fails, the row actions come back and the page shows its load error`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`%s`, `holds data stored in the same millisecond as the success (it counts as before), and nothing stored after`, `from a success until the read it started lands, and not after: a later refetch holds nothing`, `held: aria-disabled, never disabled, and a click reaches neither the handler, nor an ancestor, nor a default action`); `frontend/src/test/removal/transferLists.test.tsx` (`a window-focus refetch of the group leaves the panes as they are: the typed search and the checked item survive`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`); `frontend/src/test/removal/readAfterAction.test.tsx` (`leaving the page and coming back before the delete's read lands shows the old rows held: the second DELETE is never sent`, `leaving the page while the DELETE is out: when it is taken, the page shown again holds the old rows until its read lands`, `after the read a delete started has landed, a page change holds nothing while the next page is read`, `after the failed read, a later read holds nothing while it is out and replaces the rows when it lands`); `frontend/src/test/pages/DevicePage.test.tsx` (`the delete confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`); `frontend/src/test/components/PortsSection.test.tsx` (`the delete confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`); `frontend/src/test/pages/TemplatesPage.states.test.tsx` (`clicking Delete opens a confirm dialog with the template name in the description`, `the confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`); `frontend/src/test/pages/HypervisorsPage.test.tsx` (`delete button shows confirm dialog`, `the delete confirmation holds a name with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)`)

### 8.14 Dynamic-instance devices

**What it does.** When a booking asks for a virtual instance, execution creates it on a
hypervisor and then asks inventory to record it as a device; when the booking ends,
execution asks inventory to delete that device.

**Surfaces.** Routes `POST /devices/internal` and `DELETE /devices/{id}/internal`. The
instance lifecycle is `dynamic-resources.md`'s.

**Rules.**

- **INV-DYN-1.** The internal create accepts only a template of type `dynamic`; an
  unknown template answers 422 `Template not found` and any other type 422
  `Template is not a dynamic template`. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_rejects_non_dynamic_template_422`)
- **INV-DYN-2.** Without a name, the device is named `<template name>-<first 8
  characters of reservation_id>-<n>`, with `n` counting up from 1 past every name
  already taken. A generated device name always fits its column: when the whole name
  would pass 255 characters, the template name is cut from its end, by characters,
  so the name is exactly 255 with the `-<reservation>-<n>` suffix whole; the name
  depends only on the template name, the reservation, and `n`. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `generated_device_name`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_generates_name`, `test_internal_create_name_collision_disambiguates`, `test_a_generated_device_name_always_fits_its_column`, `test_internal_create_generated_names_fit_the_column_at_the_boundary_lengths`)
- **INV-DYN-3.** `field_data` is validated against the template with unknown keys
  allowed, so instance attributes the recipe returns are kept; defaults and required
  fields still apply. An unknown key's value is bounded only by the request's own
  rules: no number that is not finite (INV-COL-3) and at most 63 levels of nesting
  (INV-COL-7), which is what keeps every answer for the device serializable. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`validate_field_data`, `create_dynamic_instance_device`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_allows_unknown_field_data`)
- **INV-DYN-4.** A create carrying a `request_id` that already has a device answers 201
  with that same device and creates nothing, also when a concurrent create with that
  `request_id` commits first: after a unique violation the create looks the
  `request_id` up and answers its device. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `_insert_dynamic_device`, `_holder_of_request_id`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_same_request_id_returns_same_device`, `test_internal_create_explicit_name_same_request_id_returns_existing`, `test_internal_create_that_loses_a_request_id_race_returns_the_winner`)
- **INV-DYN-5.** Without a `request_id` every create makes a new device; an explicit
  name that is taken answers 409 `Device with name '<name>' already exists`. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_omitted_request_id_always_creates`, `test_internal_create_explicit_name_collision_new_request_id_409`)
- **INV-DYN-6.** A new dynamic-instance device joins `No Pool` like any device: it is
  stored with its membership or not at all, and read back, as INV-DEV-4 says, so a device
  another request deleted since its commit answers 404 `Device not found`, never a 500
  (issue #1829). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`_insert_dynamic_device`, `_store_new_device`, `_read_back_created_device`) \
  Pinned by: `services/inventory/tests/test_reference_overlap_refusals.py` (`test_a_device_create_joins_no_pool_and_answers_the_stored_row`, `test_a_device_deleted_once_it_is_stored_in_its_group_answers_404`); `services/inventory/tests/test_reference_overlap_races_live_pg.py` (`test_a_device_deleted_before_its_create_commits_or_after_it`); `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_a_membership_that_cannot_be_written_leaves_no_device`, `test_an_instance_create_sent_again_under_its_request_id_joins_the_group`)
- **INV-DYN-7.** The internal delete answers 204 for a dynamic-instance device, 404 for
  an unknown id, and 409 `Device is not a dynamic instance` for any other device. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`delete_dynamic_instance_device`); `services/inventory/app/routers/devices.py` (`delete_dynamic_device_internal`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_delete_204`, `test_internal_delete_absent_404`, `test_internal_delete_non_dynamic_409`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **INV-DYN-8.** The admin `POST /devices` refuses a dynamic template (INV-DEV-2), so a
  dynamic-instance device exists only through the internal create. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_device`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_admin_create_device_rejects_dynamic_template_422`)
- **INV-DYN-9.** The generated-name search stops after 10000 tries and answers 409
  `Could not generate a unique device name for prefix '<prefix>'`. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `_MAX_NAME_ATTEMPTS`) \
  Pinned by: none
- **INV-DYN-10.** A refused insert moves the generated name on to the next `n` only
  for a unique violation that no device holding the `request_id` explains, and an
  explicit name answers 409 `Device with name '<name>' already exists` only then. Any
  other integrity error (a foreign key, a CHECK, or one a trigger raises) answers 409
  `Device violates a database constraint` after that one insert, with a log line
  naming the SQLSTATE only (INV-DEV-11). The refusal is classified by its SQLSTATE,
  or SQLite's extended error code, never by its text. \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`_store_new_device`, `_insert_dynamic_device`, `_holder_of_request_id`, `_device_write_refused`); `services/inventory/app/services/db_refusal.py` (`sqlstate_of`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_internal_create_a_refusal_that_is_not_a_unique_violation_answers_at_once`, `test_internal_create_name_collision_retry_with_request_id_set`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_dynamic_instance_refused_for_anything_but_a_unique_violation_answers_at_once`, `test_a_dynamic_instance_whose_generated_name_is_taken_tries_the_next`)

- **INV-DYN-11.** Every device answer carries `request_id`: for a dynamic-instance device
  the dynamic-request id it was created with, and null for every other device (one
  created without a `request_id`, and every device made through `POST /devices` or an
  import). It is answered by the one device answer builder, so the list, the batch,
  the single read, its internal form, and the internal create all carry it.
  Reservations reads it to judge an instance device held by the booking that requested
  it from the moment the device exists (`reservations.md`, RES-CONFLICT-9, issue
  #1964). It never reaches a driver's context (INV-TPL-5). \
  Enforced in: `services/inventory/app/routers/devices.py` (`_device_to_response`); `services/inventory/app/schemas/device.py` (`DeviceResponse`) \
  Pinned by: `services/inventory/tests/test_devices_internal.py` (`test_every_device_answer_carries_the_instance_devices_request_id`)
- **INV-DYN-12.** `GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal`,
  execution's hold read of a create (`dynamic-resources.md`, DYN-HOLD-3; issues #2004,
  #2005), reads the template row and then the hypervisor row `FOR SHARE`, each lock wait
  bounded by a `lock_timeout` of 8 s (`RECIPE_HOLD_LOCK_TIMEOUT_MS`), held for the
  request's transaction, and answers 200 `{template_found, driver_id, hypervisor_id,
  hypervisor_found}`: whether the template exists, its `driver_id` and `hypervisor_id`
  (both null when it does not), and whether that hypervisor exists. A template that is
  gone, deleted or never there, is `template_found` false, never a 404, so execution
  reads "gone" only from this answer and any 404 (an inventory without this route
  answers FastAPI's `{"detail": "Not Found"}`) as a failure to retry
  (`dynamic-resources.md`, DYN-HOLD-3). A lock wait past its bound answers 503 `The
  template or the hypervisor is held by a change in progress; try again`. The locks
  wait for a dynamic template update or delete, or a hypervisor delete, that holds the
  row across its ask of execution (INV-TPL-33, INV-TPL-19, INV-HYP-7), at most about
  5 s, so the read answers what such a write committed, or comes first and is counted
  by its ask. The arithmetic: a write holds its row at most its 3 s ask plus two lock
  waits of 1 s plus its statements, under one 8 s lock wait here; the two lock waits
  here take at most 16 s, under execution's 18 s per-phase timeout of the read, which
  is under its 20 s deadline for the whole read. \
  Enforced in: `services/inventory/app/routers/templates.py` (`get_template_recipe_hold_internal`); `services/inventory/app/services/live_ledger.py` (`hold_recipe`, `set_lock_timeout`, `RECIPE_HOLD_LOCK_TIMEOUT_MS`, `RECIPE_HOLD_BUSY_DETAIL`); `services/inventory/app/schemas/template.py` (`TemplateRecipeHoldResponse`) \
  Pinned by: `services/inventory/tests/test_live_ledger_rows.py` (`test_the_hold_read_answers_the_recipe_and_whether_the_hypervisor_exists`, `test_the_hold_read_of_a_gone_template_says_so_in_a_200`, `test_a_hold_read_past_its_lock_wait_is_503`); `services/inventory/tests/test_live_ledger_hold_live_pg.py` (`test_a_write_holding_its_row_makes_the_hold_read_wait_and_see_it`, `test_an_open_hold_read_makes_the_write_wait_then_count_the_row`, `test_a_hold_read_past_its_lock_wait_raises_the_lock_timeout`); `services/inventory/tests/test_refusal_wording.py` (`test_a_wrong_internal_token_answers_403_invalid_internal_token`, `test_the_routes_that_do_not_refuse_an_unknown_id_answer_200`); `tests/unit/test_recipe_hold_timeouts.py` (`test_a_write_holds_its_row_for_less_than_the_hold_read_waits_for_one_lock`, `test_the_hold_routes_worst_case_is_below_the_clients_timeout`, `test_the_clients_timeout_is_below_its_read_deadline`)
- **INV-DYN-13.** The internal create takes `ports`, the network cards the recipe reported
  for the instance (issue #2653, ADR 0021): a list of at most 16 objects with a `name`, each
  name a port name (INV-PORT-4, INV-COL-2, INV-COL-8) and no name twice, compared exactly.
  Anything else is a 422 and stores no device. The instance is stored with one port for each
  entry, or is not stored: device, ports, and "No Pool" membership are one transaction
  (INV-DEV-4). Absent, null, and an empty list all store an instance with no ports. The
  ports are made from the template's port template (INV-TPL-36) with that one's defaults
  filled in; a field it requires and has no default for is left out and is no refusal, since
  the machine exists by then and its recipe reports a name alone. A key of an entry other
  than `name` is not read. A create that finds the device of its `request_id` (INV-DYN-4)
  adds no port to it and changes none, whatever list it carries; of creates at the same
  moment one device with the whole list of one of them is stored. Such a port is an ordinary
  port for every reader: it has every key another port has, the port routes answer, page,
  and mask it as any other, and who sees the instance (INV-VIS-9) sees its ports. \
  Enforced in: `services/inventory/app/schemas/device.py` (`InternalDeviceCreate`, `InternalDevicePort`, `MAX_REPORTED_PORTS`); `services/inventory/app/services/inventory_service.py` (`create_dynamic_instance_device`, `_read_instance`, `_insert_dynamic_device`, `_store_new_device`) \
  Pinned by: `services/inventory/tests/test_machine_ports.py` (`test_an_instance_has_exactly_the_ports_its_create_carried`, `test_a_list_that_cannot_be_stored_stores_no_device`, `test_a_name_that_is_not_valid_text_stores_no_device`, `test_a_create_sent_again_answers_the_device_as_it_is`, `test_a_taken_device_name_leaves_no_port_behind`, `test_a_create_that_fails_after_its_ports_stores_neither`, `test_the_ports_are_made_from_the_port_template_the_template_names`, `test_a_card_is_seen_and_masked_like_any_port`, `test_a_card_has_every_key_any_other_port_has`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_creates_of_one_instance_at_one_moment_store_one_list`, `test_instances_of_one_reservation_at_one_moment_keep_their_own_cards`); `tests/integration/test_machine_ports.py` (`test_an_instances_cards_are_cabled_like_any_port`)
- **INV-DYN-14.** An instance stored with ports keeps exactly those for as long as it lives:
  a port create, a bulk create, a port delete, and a rename answer 409 `The ports of this
  device are the network cards its recipe reported; they cannot be added, renamed, or
  deleted`, before cabling is asked (INV-PORT-8, INV-PORT-10). A port update that keeps the
  name still changes `field_data`. `devices.ports_reported` holds which instances those are;
  only the create writes it, and it is false for every device stored before migration 0031.
  An instance whose create carried no ports is as any device here: an admin may add, rename,
  and delete ports on it. The ports go with the device, in the delete's own transaction, and
  no port is left for a device that is gone. \
  Enforced in: `services/inventory/app/services/port_service.py` (`_validate_new_port`, `update_port`, `delete_port`, `REPORTED_PORTS_DETAIL`); `services/inventory/app/models/device.py` (`Device`); `services/inventory/app/models/port.py` (`Port`) \
  Pinned by: `services/inventory/tests/test_machine_ports.py` (`test_reported_cards_stay_as_reported`, `test_a_deleted_instance_takes_its_ports_along`); `services/inventory/tests/test_machine_ports_live_pg.py` (`test_a_deleted_instance_leaves_no_port`, `test_the_migration_changes_no_row_there_is`); `tests/integration/test_machine_ports.py` (`test_an_instances_cards_are_cabled_like_any_port`)
- **INV-DYN-15.** Every device answer carries `port_count`: for a device with a `request_id`
  (INV-DYN-11) how many ports it has, those an admin added included, and null for every
  other device, whose ports are not counted. It is read in the statement that reads the
  device, so every route that answers a device has it, and that statement looks at no port
  for a device that is no instance. \
  Enforced in: `services/inventory/app/models/device.py` (`Device`); `services/inventory/app/routers/devices.py` (`_device_to_response`); `services/inventory/app/schemas/device.py` (`DeviceResponse`) \
  Pinned by: `services/inventory/tests/test_machine_ports.py` (`test_every_answer_of_a_device_counts_an_instances_ports`, `test_a_read_of_other_devices_looks_at_no_port`)

**Out of scope.** The execution ledger, retries, and teardown order
(`dynamic-resources.md`).

### 8.15 Answers to other services

**What it does.** Other HERD services read inventory with a shared service token when no
user is acting.

**Surfaces.** Section 7.

**Rules.**

- **INV-INT-1.** Every internal route answers 403 `Invalid internal token` to a wrong
  token (and when the server has none configured) and 422 when the header is missing. \
  Enforced in: `services/inventory/app/routers/devices.py` (`update_device_status_internal`, `get_device_by_id_internal`); `services/common/herd_common/internal_auth.py` (`internal_token_matches`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_internal_status_update_bad_token`, `test_internal_status_update_missing_token`, `test_internal_get_device_bad_token`); `services/common/tests/test_internal_auth.py` (`test_empty_configured_token_refuses_even_with_empty_header`, `test_none_configured_token_refuses_any_provided_value`); `services/inventory/tests/test_hypervisors.py` (`test_by_secret_internal_bad_token_403`); `services/inventory/tests/test_templates.py` (`test_internal_get_template_bad_token`); `services/inventory/tests/test_refusal_wording.py` (`test_the_internal_route_table_names_every_route_that_takes_the_token`, `test_a_wrong_internal_token_answers_403_invalid_internal_token`)
- **INV-INT-2.** The internal device read answers the full device for any id, with no
  visibility filter; an unknown id answers 404. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_device_by_id_internal`) \
  Pinned by: `services/inventory/tests/test_devices.py` (`test_internal_get_device`, `test_internal_get_device_not_found`, `test_every_device_read_answers_the_stored_template_and_driver_fields`); `services/inventory/tests/test_refusal_wording.py` (`test_an_unknown_id_answers_404_with_its_fixed_detail`)
- **INV-INT-3.** `POST /internal/devices/batch` answers only `id`, `name`,
  `connection_type` (null without a driver), `status`, `exclusive` (the template's), and
  `resolved_poll_interval_seconds` (INV-POLL-3; null for a device with no poll interval,
  and in every entry), for at most 500 ids, collapsing repeats and leaving out unknown
  ids. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch_internal`, `InternalDeviceBatchEntry`) \
  Pinned by: `services/inventory/tests/test_devices_internal_batch.py` (`test_batch_returns_identity_and_connection_type`, `test_batch_device_with_no_driver_has_null_connection_type`, `test_batch_says_whether_a_device_is_exclusive`, `test_batch_omits_ids_that_do_not_exist`, `test_batch_deduplicates_repeated_ids`, `test_batch_request_rejects_more_than_cap_ids`, `test_batch_request_accepts_exactly_cap_ids`); `services/inventory/tests/test_poll_interval.py` (`test_every_route_names_the_same_interval_for_a_device`)
- **INV-INT-4.** An empty id list answers `[]` without a query. \
  Enforced in: `services/inventory/app/routers/devices.py` (`get_devices_batch_internal`) \
  Pinned by: `services/inventory/tests/test_devices_internal_batch.py` (`test_batch_empty_ids_returns_empty_list_no_query`)
- **INV-INT-5.** `POST /devices/resolve-by-name` maps each exact device name to its id
  and leaves out names with no device; empty names are ignored. \
  Enforced in: `services/inventory/app/routers/devices.py` (`resolve_devices_by_name`) \
  Pinned by: `services/inventory/tests/test_bulk.py` (`test_resolve_by_name_internal`, `test_resolve_by_name_requires_internal_token`); `services/inventory/tests/test_router_edge_cases.py` (`test_resolve_by_name_empty_names_returns_empty`); `services/inventory/tests/test_devices.py` (`test_resolve_by_name_answers_only_the_named_devices`)

**Out of scope.** What each caller does with the answer.

### 8.16 Poll interval

**What it does.** An admin can ask for a device to be health-polled every N seconds,
set on the template for all its devices or on one device; inventory refuses intervals
the poller cannot honor.

**Surfaces.** Template and device create and update; the template editor; route
`GET /devices/health-config`. Polling itself is `operations-and-observability.md`'s.

**Rules.**

- **INV-POLL-1.** `poll_interval_seconds` on a device or a template is null or at least
  `MIN_POLL_INTERVAL_SECONDS` (30); a smaller value answers 422 on create and update. \
  Enforced in: `services/inventory/app/schemas/device.py` (`MIN_POLL_INTERVAL_SECONDS`, `_validate_poll_interval`); `services/inventory/app/schemas/template.py` (`TemplateCreate`, `TemplateUpdate`) \
  Pinned by: `services/inventory/tests/test_poll_interval.py` (`test_poll_interval_below_minimum_rejected_on_device`, `test_poll_interval_below_minimum_rejected_on_template`)
- **INV-POLL-2.** The floor equals execution's default scheduler tick and the shortest
  interval execution takes from a registry row (OPS-POLL-2), and a unit test fails when
  either drifts. \
  Enforced in: `services/inventory/app/schemas/device.py` (`MIN_POLL_INTERVAL_SECONDS`) \
  Pinned by: `tests/unit/test_poll_floor_parity.py` (`test_inventory_floor_matches_execution_default_tick`); `tests/unit/test_poll_floor_parity.py` (`test_executions_registry_floor_matches_inventorys_floor`)
- **INV-POLL-3.** A device's resolved interval is its own value, else its template's,
  else none; the health-config route lists only devices with a resolved interval. One
  function resolves it for that route, the device reads, and the internal batch read
  (INV-INT-3), so all name the same value for a device (issue #2216). They name a stored
  value as it is: one below the floor, 0 included, which only a direct database change
  can leave, is named and not replaced by the template's, and execution does not poll at
  it (OPS-POLL-2). \
  Enforced in: `services/inventory/app/services/inventory_service.py` (`resolve_poll_interval`, `resolved_poll_interval`); `services/inventory/app/routers/devices.py` (`list_devices_health_config`, `_device_to_response`, `get_devices_batch_internal`) \
  Pinned by: `services/inventory/tests/test_poll_interval.py` (`test_health_config_returns_only_devices_with_resolved_interval`, `test_create_device_without_poll_interval_inherits_from_template`, `test_device_poll_interval_overrides_template`, `test_every_route_names_the_same_interval_for_a_device`)
- **INV-POLL-4.** The template editor refuses a poll interval below 30 or not a whole
  number before it saves, and treats a blank value as null. \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`handleSave`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`rejects a poll interval below the 30-second floor`, `rejects a non-integer poll interval`, `accepts a blank poll interval as null (no polling)`)

- **INV-POLL-5.** `poll_interval_seconds` on a device or a template is at most
  2147483647, the largest value of its `integer` column; a larger value answers 422
  `Input should be less than or equal to 2147483647` naming the field, on create and
  update, and an import row carrying one is rejected with that item as its reason
  (INV-BULK-28). There is no product bound below it. \
  Enforced in: `services/inventory/app/schemas/device.py` (`PollInterval`, `DeviceCreate`, `DeviceUpdate`); `services/inventory/app/schemas/template.py` (`TemplateCreate`, `TemplateUpdate`); `services/inventory/app/schemas/column_bounds.py` (`INT32_MAX`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_an_integer_at_the_column_maximum_passes_and_one_more_is_refused`, `test_the_route_answers_the_one_422_item_naming_the_field`, `test_values_at_each_bound_are_accepted_through_the_routes`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_values_at_each_bound_are_stored_by_the_real_columns`, `test_values_past_a_bound_answer_422_on_the_interactive_routes`)

**Out of scope.** Poll tiers and the scheduler (`operations-and-observability.md`).

### 8.17 Request field bounds

**What it does.** Every value an inventory request schema accepts for a device,
template, port, device group, or hypervisor is one its column stores: a string field
is bounded to its column's length, a text field refuses a NUL character, and a value
written to a `json` column refuses a number that is not finite; a name, and any other
text that must say something, refuses a blank value; a JSON object the
service stores and answers back refuses nesting deeper than it can answer. Each refusal is the
ordinary 422 item naming the field, with fixed wording and no input value, and an
import row carrying one is rejected with that item as its reason (INV-BULK-28).

**Surfaces.** `DeviceCreate`, `DeviceUpdate`, `InternalDeviceCreate`,
`TemplateCreate`, `TemplateUpdate` (with `FieldDefinition` in its sections),
`PortCreate`, `BulkPortCreate`, `PortUpdate`, `DeviceGroupCreate`,
`DeviceGroupUpdate`, `HypervisorCreate`, and `HypervisorUpdate`, on the create and
update routes of section 5, `POST /devices/internal`, and both importers; for
INV-COL-6 and INV-COL-7, `DeviceConfigVersionCreate` too, and for INV-COL-8 the driver
upload and `DriverUpdate`.

**Rules.**

- **INV-COL-1.** A string field is bounded to its column's length, counted in
  characters: a device, port, template, or hypervisor name at most 255; a template's
  vendor, model, and part number at most 255; a hypervisor's endpoint at most 512 and
  its type at most 50; a device group name at most 100. A bulk port prefix keeps its
  own bound of 200 (INV-PORT-5) and a device group description its 2000 (INV-GRP-2).
  A longer value answers 422 `String should have at most <n> characters` naming the
  field. \
  Enforced in: `services/inventory/app/schemas/column_bounds.py` (`column_string`); `services/inventory/app/schemas/device.py` (`DeviceName`); `services/inventory/app/schemas/template.py` (`TemplateString`); `services/inventory/app/schemas/port.py` (`PortName`, `BulkPortCreate`); `services/inventory/app/schemas/device_group.py` (`DeviceGroupName`, `DeviceGroupDescription`); `services/inventory/app/schemas/hypervisor.py` (`HypervisorName`, `HypervisorEndpoint`, `HypervisorType`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_a_string_at_its_bound_passes_and_one_past_is_refused`, `test_a_string_bound_is_its_column_length_or_shorter`, `test_the_route_answers_the_one_422_item_naming_the_field`, `test_values_at_each_bound_are_accepted_through_the_routes`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_values_at_each_bound_are_stored_by_the_real_columns`, `test_values_past_a_bound_answer_422_on_the_interactive_routes`)
- **INV-COL-2.** A string field written to a text or varchar column refuses a NUL
  character with herd_common's refusal, the item INV-COL-6's fields answer too: one
  422 item `{"type": "text_holds_nul", "loc": [..., "<field>"], "msg": "Value holds a
  NUL character, which no database column takes"}` naming the field, and an import
  row holding one is rejected `<field>: Value holds a NUL character, which no database
  column takes` (INV-BULK-28). The fields are
  every field of INV-COL-1, a template's icon and description, a device group's
  description, and a hypervisor's description. A request schema's value past its
  length bound is refused by its length alone (INV-COL-1), whether or not it holds a
  NUL, and so is an import row's field other than its `name`. An import row's `name`,
  device or template, is checked for a NUL before its length (INV-BULK-28): a name past
  255 characters holding a NUL is rejected `name: Value holds a NUL character, which no
  database column takes`, and one past 255 without a NUL `name: String should have at
  most 255 characters`. A string inside `field_data` or `sections` is stored in a
  `json` column, which holds a NUL, and is not refused. \
  Enforced in: `services/inventory/app/schemas/column_bounds.py` (`ColumnText`, `column_string`); `services/common/herd_common/column_text.py` (`refuse_nul`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`); `services/inventory/app/services/bulk_service.py` (`_RowName`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_a_nul_character_in_a_text_field_is_refused`, `test_a_string_past_its_bound_holding_a_nul_is_refused_by_its_length_alone`, `test_the_route_answers_the_one_422_item_naming_the_field`, `test_the_device_importers_name_the_field_a_row_breaks`, `test_the_template_importers_name_the_field_a_row_breaks`, `test_an_import_row_name_is_checked_for_a_nul_before_its_length`); `services/inventory/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_values_past_a_bound_answer_422_on_the_interactive_routes`, `test_values_at_each_bound_are_stored_by_the_real_columns`, `test_device_rows_past_a_column_bound_name_the_field`, `test_template_rows_past_a_column_bound_name_the_field`); `tests/integration/test_bulk_import_export.py` (`test_template_import_rows_past_a_column_bound_name_the_field`)
- **INV-COL-3.** A device's or port's `field_data`, on every create and update, and a
  template section field's `default` refuse a number that is not finite (NaN,
  Infinity, or -Infinity, nested at any depth) with 422 `Value error, must not hold a
  number that is not finite (NaN or Infinity)` naming the field; a `json` column
  refuses such a number. A finite number of any size is accepted. \
  Enforced in: `services/inventory/app/schemas/column_bounds.py` (`JsonObject`, `refuse_non_finite`, `NON_FINITE_NUMBER_MESSAGE`); `services/inventory/app/schemas/template.py` (`FieldDefinition`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_a_number_that_is_not_finite_in_a_json_field_is_refused`, `test_a_finite_number_in_a_json_field_passes`, `test_the_non_finite_scan_needs_no_recursion`, `test_a_section_field_default_that_is_not_finite_is_refused_on_its_own`, `test_the_route_answers_the_one_422_item_naming_the_field`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_values_past_a_bound_answer_422_on_the_interactive_routes`)
- **INV-COL-4.** A unit check fails when a string, integer, or JSON field of the
  schemas above is neither bounded by these rules nor named exempt with its reason:
  the bulk port index and count, and the template type (a three-value literal). The
  check reads each string field's column from inventory's request-text
  classification (`test_request_text_nul.py`, `written_to`), where the column is named
  once. That classification's shared checks hold every inventory request string the
  walk reads that a route writes to a `String(n)` column, these schemas' and the
  driver package routes', to at most `n` (issue #1803), and name every `String(n)`
  column of every inventory table as written by a classified leaf or exempt with its
  reason in that file's `COLUMN_EXEMPTIONS` (the audit names, which come from the
  caller's token, the template type, written from a literal whose members
  `test_the_template_type_literal_fits_its_column` holds to the column, and the
  columns the service sets itself). The uploaded driver file name is no `str` leaf the
  walk reads a bound on: `_bounded_filename` holds it (INV-DRV-25), and the
  classification carries that bound as `held_to`. \
  Enforced in: `services/inventory/tests/test_column_bounds.py` (`_EXEMPT_FIELDS`, `_PRODUCT_BOUNDS`, `_written_fields`); `services/inventory/tests/test_request_text_nul.py` (`CLASSIFICATION`, `COLUMN_EXEMPTIONS`); `services/common/herd_common/column_text.py` (`classification_problems`, `column_coverage_problems`) \
  Pinned by: `services/inventory/tests/test_column_bounds.py` (`test_every_field_of_the_covered_schemas_is_in_the_table_or_exempt`, `test_the_tables_read_from_the_classification_cover_every_covered_schema`); `services/inventory/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_every_string_column_is_written_by_a_classified_leaf_or_exempt`, `test_the_template_type_literal_fits_its_column`)
- **INV-COL-5.** An update body that sends an explicit null for a field whose column is
  NOT NULL answers 422 `<field> cannot be null; omit the field to leave it unchanged`
  naming the field, before any database or other service is asked, on every update
  route: a template's `name`, `exclusive`, `vendor`, `model`, and `sections`; a port's
  `name` and `field_data`; a hypervisor's `name`, `endpoint`, `hypervisor_type`,
  `secret_id`, and `enabled`; a device group's `name`; a driver's `name` and
  `connection_type`; a device's four (INV-DEV-11). The stored record is unchanged.
  Before issue #1654 such a null answered 500 (a template's or a port's), stored a
  JSON null that every later read failed on (a template's `sections`, a port's
  `field_data`), answered a false name clash (a hypervisor's), or answered 200 and
  changed nothing (a device group's, a driver's). A null on a nullable field passes
  the schema. A unit check pairs every `*Update` schema under `app/schemas` with its
  table and fails when a field's refusal disagrees with its column's nullability, or
  when a nullable field names no route test that sends it a null. \
  Enforced in: `services/common/herd_common/explicit_null.py` (`refuse_explicit_null`); `services/inventory/app/schemas/explicit_null.py` (`refuse_explicit_null`); `services/inventory/app/schemas/template.py` (`TemplateUpdate`); `services/inventory/app/schemas/port.py` (`PortUpdate`); `services/inventory/app/schemas/hypervisor.py` (`HypervisorUpdate`); `services/inventory/app/schemas/device_group.py` (`DeviceGroupUpdate`); `services/inventory/app/schemas/driver_package.py` (`DriverUpdate`); `services/inventory/app/schemas/device.py` (`DeviceUpdate`) \
  Pinned by: `services/inventory/tests/test_update_explicit_null.py` (`test_every_update_field_refuses_null_exactly_when_its_column_is_not_null`, `test_an_omitted_field_stays_out_of_the_update`, `test_every_update_schema_is_paired_with_its_table`, `test_every_nullable_update_field_names_an_existing_route_test`); `services/inventory/tests/test_templates.py` (`test_update_template_explicit_null_on_not_null_field_is_422_and_changes_nothing`); `services/inventory/tests/test_ports.py` (`test_update_port_explicit_null_is_422_and_changes_nothing`); `services/inventory/tests/test_hypervisors.py` (`test_update_hypervisor_explicit_null_on_not_null_field_is_422_and_changes_nothing`); `services/inventory/tests/test_device_groups.py` (`test_update_device_group_explicit_null_name_is_422_and_changes_nothing`); `services/inventory/tests/test_drivers.py` (`test_update_driver_explicit_null_is_422_and_changes_nothing`); `tests/integration/test_template_description_clear.py` (`test_template_description_cleared_with_null_reads_back_null`)
- **INV-COL-6.** The request strings INV-COL-2 does not cover that are written to, or
  compared with, a text column refuse a NUL character with herd_common's refusal:
  one 422 item `{"type": "text_holds_nul", "loc": [..., "<field>"], "msg": "Value
  holds a NUL character, which no database column takes"}`, before the route runs.
  They are a driver's `name` and `description` on upload (form fields) and on update,
  a device configuration version's
  `description` on create and on restore, its `config` when any string or key in it,
  at any depth, holds one (`loc` `["body", "config"]`: the configuration is stored in
  a `json` column, but applying the version sends it to the driver as a `configure`
  run's keyword arguments, and the driver's transcript stores the lines it builds
  from them in a text column, CFG-EXEC-14), each name of the internal resolve-by-name
  read (`loc` ends with its index), and the device list's `search` and the template
  list's `template_type` filters (`loc` `["query", "<name>"]`). PostgreSQL refuses a
  NUL in a text column and in a bound value (SQLSTATE 22021); before issue #1764 each
  answered 500. A driver's `connection_type` is held to a fixed set, the strings of
  `field_data` and `sections` are stored in `json` columns (INV-COL-2), and an
  uploaded driver's file name is held by INV-DRV-3. \
  Enforced in: `services/inventory/app/schemas/driver_package.py` (`DriverUpdate`); `services/inventory/app/routers/drivers.py` (`create_new_driver`); `services/inventory/app/schemas/device_config.py` (`DeviceConfigVersionCreate`, `DeviceConfigRestoreRequest`); `services/inventory/app/routers/devices.py` (`ResolveByNameRequest`, `get_devices`); `services/inventory/app/routers/templates.py` (`get_templates`); `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul_deep`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`) \
  Pinned by: `services/inventory/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_driver_upload_with_a_nul_is_a_422_and_stores_nothing`, `test_a_write_or_lookup_with_a_nul_is_a_422_naming_it`, `test_a_filter_holding_a_nul_is_a_422_naming_it`, `test_a_config_version_holding_a_nul_anywhere_is_a_422_and_stores_nothing`)

- **INV-COL-7.** Every request field that takes a JSON object inventory stores and
  answers back refuses one nested deeper than 63 levels (`JSON_OBJECT_MAX_DEPTH`, the
  object itself being level 1, a string or a number adding none), with one 422 item
  `{"type": "json_too_deep", "loc": ["body", "<field>"], "msg": "Value is nested
  deeper than 63 levels"}` that names no value, before the route runs, so nothing is
  written. The fields are a device's and a port's `field_data` on every create and
  update, the internal create (whose unknown keys are kept, INV-DYN-3) and a repost
  with its `request_id`, and a device configuration version's `config` on create; an
  import row breaking it is rejected with `field_data: Value is nested deeper than 63
  levels` (INV-BULK-28). The rule is judged after INV-COL-3 and INV-COL-6, so a value
  either refuses keeps that refusal, and by an iterative walk, so a value nested past
  the interpreter's recursion limit is refused by its depth. The response models
  refuse to serialize a value past 255 levels: before issue #1842 the internal create
  stored such a `field_data`, answered 500, and left a row every read of which
  answered 500 (INV-DEV-19 answers those rows now, INV-BULK-29 leaves them out of the
  export, and a configuration version stored that deep is refused with a fixed 409,
  CFG-VER-3). The bound is the one
  `herd_common.json_depth` holds for every service, and execution refuses a recipe's
  `field_data` past the same bound before sending it (DYN-RESULT-5). A unit check
  walks every route's request models (`request_object_fields`) and fails when a field
  that takes a JSON object is not guarded by the bound (a field typed `Any`, `object`,
  a bare or `Any`-item sequence, a TypedDict, or a dataclass counts as one, fail
  closed; none exists in inventory today), and another fails when a response that
  carries such a value cannot serialize three times the bound. \
  Enforced in: `services/common/herd_common/json_depth.py` (`refuse_too_deep`, `nested_deeper_than`, `JSON_OBJECT_MAX_DEPTH`, `JSON_TOO_DEEP_TYPE`, `JSON_TOO_DEEP_MESSAGE`, `request_object_fields`); `services/inventory/app/schemas/column_bounds.py` (`JsonObject`); `services/inventory/app/schemas/device_config.py` (`DeviceConfigVersionCreate`) \
  Pinned by: `services/inventory/tests/test_field_data_depth.py` (`test_every_request_object_field_is_guarded_by_the_depth_bound`, `test_an_object_at_the_bound_passes_and_one_level_more_is_refused`, `test_a_deep_branch_inside_a_long_list_is_found`, `test_a_value_far_past_the_recursion_limit_is_refused_by_its_depth`, `test_a_value_too_deep_and_not_finite_keeps_the_non_finite_refusal`, `test_every_response_serializes_an_object_at_the_bound_with_room_to_spare`, `test_the_internal_create_stores_an_object_at_the_bound_and_refuses_one_deeper`, `test_every_admin_field_data_route_refuses_one_level_past_the_bound`, `test_the_importers_reject_a_row_one_level_past_the_bound`, `test_a_config_version_one_level_past_the_bound_is_refused_and_stores_nothing`); `services/common/tests/test_json_depth.py` (`test_a_value_at_the_limit_is_not_deeper_and_one_level_more_is`, `test_the_walk_counts_depth_not_size`, `test_a_value_far_past_the_recursion_limit_is_measured_without_recursion`, `test_the_validator_passes_the_bound_and_refuses_one_level_more`, `test_the_refusal_names_the_bound_and_never_the_value`, `test_the_bound_leaves_three_times_its_depth_under_what_a_dict_field_serializes`, `test_the_walk_puts_no_scalar_on_its_stack`, `test_the_walk_names_every_object_field_and_whether_the_bound_guards_it`, `test_a_field_that_admits_an_object_without_naming_a_dict_fails_closed`); `services/inventory/tests/test_bulk_import_reasons_live_pg.py` (`test_a_field_data_at_the_depth_bound_is_stored_and_a_deeper_row_reads_withheld`)
- **INV-COL-8.** A text that must say something holds at least one character that is not
  white space, as Python's `str.strip` knows it (spaces, tabs, line breaks, and the no-break
  and other Unicode spaces; a character that only shows as nothing, such as a zero-width
  space, is not one). One validator judges it, `refuse_blank`, on create, on update, on the
  internal create, and in an import row: the name of a device, a port, a template, a device
  group, a hypervisor, a driver, and a template's section; a template's vendor, model, and
  part number; and a hypervisor's endpoint and type. A blank value, an empty one included,
  answers 422 `Value error, must not be blank or whitespace` naming the field (issues #2407
  and #2494: a template could be created with an empty name, and a device, a port, a
  template, a device group, and a driver with a name of spaces); in a driver upload an empty
  `name` is an absent one, `Field required`. Any other value is kept as
  sent, a space at its start or end included. A null and an omitted field are not judged by
  it. A bulk port prefix may be blank (INV-PORT-5). \
  No migration changes a row stored blank before the rule: it is read, listed, and exported
  as it is, and it can be deleted. An update that leaves the field out changes the rest and
  keeps the blank value; one that sends it again is refused, whether or not it is the
  stored value, so a page that sends every field asks for a name first. An import row that
  matches such a device or template by its name of white space updates it (INV-BULK-8); any
  other row with a blank name is rejected as a row without one, `missing required field:
  name`. An empty part number in a row is an absent one. \
  A unit check fails when a request string that inventory's classification says is written
  to a `String(n)` column takes a blank value and is not named exempt with its reason, and
  another when a schema module asks by itself whether a stripped text is empty. The first
  does not see a text stored in a `json` or `Text` column, such as a section field's label;
  the second does not see the question asked another way, such as by a pattern. \
  Enforced in: `services/inventory/app/schemas/column_bounds.py` (`refuse_blank`, `is_blank`, `filled_string`, `FilledText`, `BLANK_MESSAGE`); `services/inventory/app/schemas/device.py` (`DeviceName`); `services/inventory/app/schemas/port.py` (`PortName`); `services/inventory/app/schemas/template.py` (`TemplateString`, `SectionDefinition`); `services/inventory/app/schemas/device_group.py` (`DeviceGroupName`); `services/inventory/app/schemas/hypervisor.py` (`HypervisorName`, `HypervisorEndpoint`, `HypervisorType`); `services/inventory/app/schemas/driver_package.py` (`DriverName`); `services/inventory/app/routers/drivers.py` (`create_new_driver`) \
  Pinned by: `services/inventory/tests/test_not_blank.py` (`test_the_exemptions_name_leaves_there_are`, `test_a_blank_value_is_refused_by_name_on_create_and_update`, `test_any_other_value_is_kept_as_sent`, `test_a_field_and_its_update_refuse_the_same_values`, `test_a_sections_name_is_judged_by_the_same_validator`, `test_the_generated_schema_says_at_least_one_character`, `test_no_other_schema_module_judges_a_blank_text`, `test_the_scan_finds_a_second_check`, `test_the_scan_leaves_an_honest_line_alone`, `test_each_route_answers_the_one_422`, `test_a_driver_upload_and_update_refuse_a_blank_name`, `test_a_row_stored_blank_is_read_and_updated_and_can_be_named`, `test_the_internal_create_refuses_a_blank_name_and_generates_one_for_none`); `services/inventory/tests/test_bulk.py` (`test_an_export_of_names_an_import_could_confuse_changes_nothing_stored`)

**Out of scope.** Driver packages (section 8.10) and device configurations
(`device-configuration.md`) keep their own bounds. Query parameters of the read
routes are not request bodies and are not covered here.

### 8.18 Requests that wait for each other

**What it does.** Two requests can each hold a row or a name the other needs. PostgreSQL
ends such a deadlock after its `deadlock_timeout` (one second by default) by refusing one of
them; this section says what that one answers.

**Surfaces.** Every route but the immediate apply of a configuration.

**Rules.**

- **INV-ERR-1.** A request that fails because PostgreSQL ended a deadlock by refusing its
  statement (SQLSTATE 40P01) answers 409 `Another request held what this one needed; nothing
  was stored. Send it again`; a call that carries `X-Internal-Token` answers 503 with the
  same detail, since execution gives up a dynamic device on any 4xx and tries again after a
  5xx (`dynamic-resources.md`). The transaction the request had open is undone. One handler
  answers for every route but one, so where a rule of this document or of
  `device-configuration.md` says that any other refusal of the database propagates or
  answers 500, a deadlock is not meant. The log line names the
  exception's class only. An error that is no deadlock stays the 500 it was. A row of an
  import or of a rehearsal that is refused this way is a `reject` in the report instead
  (INV-BULK-28), and a lock wait that reached the limit of an admin write keeps the answer
  of INV-TPL-33. One route is left out: an immediate apply of a configuration writes its
  outcome after execution has answered, so when that write is refused the device may have
  the configuration. It answers the bare 500, which the page reads as "the configuration
  may have been applied" (`device-configuration.md`), never this 409, which a page reads as
  "nothing changed". \
  Enforced in: `services/inventory/app/services/db_refusal.py` (`answer_deadlock`, `DEADLOCK_DETAIL`, `DEADLOCK_DETECTED`); `services/inventory/app/main.py` (`app`) \
  Pinned by: `services/inventory/tests/test_deadlock_answer.py` (`test_an_admin_write_the_database_refuses`, `test_a_write_with_no_mapping_of_its_own`, `test_a_call_of_another_service_keeps_a_status_it_tries_again`, `test_the_hold_read`, `test_an_apply_the_device_took_is_not_answered_as_undone`, `test_the_log_line_names_the_class_only`); `services/inventory/tests/test_bulk_rehearsal_live_pg.py` (`test_a_rename_that_crosses_a_rehearsal`, `test_two_bulk_adds_that_cross_answer_in_words`); `services/inventory/tests/test_device_stored_with_its_group_live_pg.py` (`test_a_membership_that_cannot_be_written_leaves_no_device`)

**Out of scope.** Which of the two requests PostgreSQL refuses.

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list of `{loc, msg, type}`; every
other error carries `detail` as a string or as the object shown.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 401 | `Not authenticated` or `Could not validate credentials` | no bearer token, or one that does not verify | INV-AUTH-1 |
| 401 | `invalid token subject` | a non-admin list or batch with a non-UUID subject | INV-VIS-5, INV-BATCH-5 |
| 403 | `Admin or superadmin role required` | a non-admin on an admin route | INV-AUTH-2, INV-HYP-1 |
| 403 | `Cannot query visible devices for another user` | a non-admin asks for another user's visible devices | INV-VIS-8 |
| 403 | `Invalid internal token` | an internal route with a wrong token, or with none configured | INV-INT-1 |
| 404 | `Device not found` | unknown device on read, update, delete, port create, internal read, status write; a hidden device for a non-admin; a device another request deleted while an update or a status write of it, a port create (before its commit or its read-back), or a device or dynamic instance create (before its read-back) was under way | INV-DEV-2, INV-DEV-4, INV-DEV-8, INV-DEL-1, INV-PORT-2, INV-PORT-3, INV-INT-2, INV-STATUS-5, INV-VIS-6, INV-DYN-6, INV-DYN-7 |
| 404 | `Device <id> not found` | the by-device group lookup on an unknown or hidden device | INV-GRP-10, INV-GRP-13 |
| 404 | `{"error": "devices_not_found", "device_ids"}` | a status batch naming an id no device has; nothing written | INV-STATUS-10 |
| 404 | `Port not found` | unknown port, or a port on a hidden device; a port deleted while an update of it was under way | INV-PORT-2, INV-PORT-7, INV-PORT-8 |
| 404 | `Template not found` | unknown template on read, update, or delete, one deleted while its create (before its read-back), an update, or a delete of it was under way included; never the hold read, which answers a gone template as a 200 with `template_found` false | INV-TPL-1, INV-TPL-3, INV-TPL-15, INV-TPL-19, INV-DYN-12 |
| 404 | `Driver package not found` | unknown driver package, one deleted while its upload (before its read-back), a metadata update, a file replace, or a delete of it was under way included | INV-DRV-1, INV-DRV-8, INV-DRV-10, INV-DRV-12, INV-DRV-13 |
| 404 | `Hypervisor not found` | unknown hypervisor, one deleted while its create (before its read-back), an update, or a delete of it was under way included | INV-HYP-2, INV-HYP-5, INV-HYP-7, INV-HYP-8 |
| 404 | `Device group not found` | unknown device group on read, update, delete, or a bulk route; one deleted while its create (before its read-back), an update of it, or a device or grant bulk add to it was under way | INV-GRP-1, INV-GRP-2, INV-GRP-3, INV-GRP-4, INV-GRP-6, INV-GRP-7, INV-GRP-8, INV-GRP-9, INV-GRP-18 |
| 409 | `{"error": "device_in_use", "reservation_ids", "transit_reservation_ids", "transit_reservations"}` | delete of a device a live reservation depends on | INV-DEL-3 |
| 409 | `{"error": "device_cabled", "connection_count", "connection_ids"}` | delete of a device a connection names | INV-DEL-4 |
| 409 | `{"error": "port_cabled", "connection_count", "connection_ids"}` | delete or rename of a port a connection names | INV-PORT-8, INV-PORT-10 |
| 409 | `The ports of this device are the network cards its recipe reported; they cannot be added, renamed, or deleted` | a port create, delete, or rename on an instance stored with its ports | INV-DYN-14 |
| 409 | `Cannot delete device: hypervisor '<name>' names it as its switch` | delete of a device a hypervisor names | INV-HYP-20 |
| 409 | `Cannot change the driver: a hypervisor names a device of this template as its switch, ...`, `Cannot change connection_type: a hypervisor names a device with this driver as its switch, ...` | a template's driver or a driver's type changed to another type than `Layer 2 Switch` while a hypervisor names a device of it | INV-HYP-20 |
| 409 | `Device with name '<name>' already exists` | duplicate device name | INV-DEV-1, INV-DEV-11, INV-DYN-5 |
| 409 | `Device violates a database constraint` | a non-unique integrity error on device create or update, or on a dynamic-instance create | INV-DEV-11, INV-DYN-10 |
| 409 | `Port violates a database constraint` | a port create, bulk create, or update the database refuses at its commit, for any reason but a create's device being gone (its template deleted after the read, for one) | INV-PORT-3, INV-PORT-7 |
| 409 | `Could not generate a unique device name for prefix '<prefix>'` | the dynamic-instance name search ran out | INV-DYN-9 |
| 409 | `Device is not a dynamic instance` | internal delete of a non-dynamic device | INV-DYN-7 |
| 409 | `Template with name '<name>' already exists` or `Template violates a database constraint` | duplicate template name; another integrity error | INV-TPL-3 |
| 409 | `Cannot delete template: devices still reference it` `... ports still reference it`, or `... dynamic templates still name it for their ports` | template delete while referenced, a reference committed after its counts included | INV-TPL-19 |
| 409 | `Cannot delete template: the network cards of dynamic instances are made from it when their template names no other` | delete of "Network card" | INV-TPL-37 |
| 409 | `Cannot delete template: execution still tracks an instance of it (one being created, or one whose teardown has not finished)` | a dynamic template delete, no device or port referencing it, while execution counts a live ledger row of it | INV-TPL-19 |
| 409 | `A password field of a dynamic template cannot be removed, renamed, or retyped while instance devices of the template exist; ...` | a dynamic template update that does not keep a password field while an instance device of it exists | INV-TPL-31 |
| 409 | `The devices and ports of this template store fields that the new sections do not define; ... Missing: <keys>` | a template update with `sections`, the stored ones not naming the template's fields (INV-TPL-34), that leaves out a field a device or a port of the template stores | INV-TPL-35 |
| 409 | `The driver of a dynamic template cannot be changed while instance devices of the template exist; ...` | a dynamic template update that changes `driver_id` while an instance device of it exists | INV-TPL-33 |
| 409 | `The hypervisor of a dynamic template cannot be changed while instance devices of the template exist; ...` | a dynamic template update that changes `hypervisor_id`, and not `driver_id`, while an instance device of it exists | INV-TPL-33 |
| 409 | `The driver of a dynamic template cannot be changed while execution still tracks an instance of the template (one being created, or one whose teardown has not finished); ...` | the same change with no instance device, while execution counts a live ledger row of the template | INV-TPL-33 |
| 409 | `The hypervisor of a dynamic template cannot be changed while execution still tracks an instance of the template (one being created, or one whose teardown has not finished); ...` | the same hypervisor change with no instance device, while execution counts a live ledger row of the template | INV-TPL-33 |
| 409 | `Another change to this template or hypervisor is in progress; nothing was changed. Try again` | a dynamic template update that locks its row, a dynamic template delete, or a hypervisor delete waited past 1 s for a lock | INV-TPL-33, INV-TPL-19, INV-HYP-7 |
| 409 | `Other dry runs are still running, so this one was not started and nothing was stored. Send it again in a minute.` | a dry run or rehearsal whose turn did not come within 60 seconds | INV-BULK-33 |
| 409 | `Another request held what this one needed; nothing was stored. Send it again` | PostgreSQL ended a deadlock between this request and another by refusing this one | INV-ERR-1 |
| 409 | `Driver with name '<name>' already exists` | duplicate driver name on upload or rename (a unique violation only) | INV-DRV-8, INV-DRV-10 |
| 409 | `Cannot delete driver: templates still reference it` | driver delete while referenced, a template committed during the delete included (the foreign key refuses the row delete) | INV-DRV-13 |
| 409 | `Driver file was replaced by another request during this upload; this file was not applied, upload it again` | a file replace whose row another replace changed after this one read it; nothing is changed by this one | INV-DRV-12 |
| 409 | `Cannot change connection_type: device templates use this driver, ...` or `Cannot change connection_type: dynamic templates use this driver, ...` | a driver connection-type change that breaks a template using it | INV-DRV-11 |
| 409 | `Hypervisor with name '<name>' already exists` | duplicate hypervisor name | INV-HYP-2, INV-HYP-14 |
| 409 | `Hypervisor '<name>' already names this device as its switch` | a second hypervisor names the device | INV-HYP-18 |
| 409 | `The switch device of a hypervisor cannot be changed or cleared while execution still tracks an instance on it (...)` | another switch device, or none, while execution counts a live ledger row naming the hypervisor | INV-HYP-19 |
| 409 | `Hypervisor violates a database constraint` | a non-unique integrity error on hypervisor create or update | INV-HYP-14 |
| 409 | `Cannot delete hypervisor: templates still reference it` | hypervisor delete while referenced, a template committed after its count included | INV-HYP-7 |
| 409 | `Cannot delete hypervisor: execution still tracks an instance on it (one being created, or one whose teardown has not finished)` | a hypervisor delete, no template referencing it, while execution counts a live ledger row naming it | INV-HYP-7 |
| 409 | `Device group '<name>' already exists` | duplicate group name on create or rename (a unique violation only) | INV-GRP-2 |
| 422 | validation list | schema violations: name lengths, a string past its column's length, a NUL character in a text field, a number that is not finite in `field_data` or a section default, a `field_data` or a configuration `config` nested deeper than 63 levels, unknown enum values, an explicit null on a NOT NULL field of an update body (INV-DEV-11, INV-COL-5), poll interval below the floor or above 2147483647, template field and section rules, batch over 500 ids, a status batch with no ids or over 500, group bulk over 500 ids, port bulk bounds, a blank name or other text that must not be (INV-COL-8), bad export or import `format`, missing internal token header | INV-DEV-1, INV-DEV-6, INV-DEV-11, INV-POLL-1, INV-POLL-5, INV-COL-1 to INV-COL-3, INV-COL-5, INV-COL-7, INV-TPL-2, INV-TPL-4 to INV-TPL-12, INV-BATCH-1, INV-STATUS-13, INV-GRP-2, INV-GRP-4, INV-GRP-9, INV-GRP-17, INV-PORT-4, INV-PORT-5, INV-HYP-11, INV-BULK-19, INV-INT-1, INV-INT-3, INV-DRV-25 |
| 422 | `Devices not found: <ids>` | group bulk add naming a device that does not exist, or one another request deleted before the add's rows were written | INV-GRP-7 |
| 422 | `Template not found`, `Template is not a device template`, `Template is not a port template`, `Template is not a dynamic template` | device, port, or dynamic-instance create from the wrong template | INV-DEV-2, INV-PORT-3, INV-DYN-1 |
| 422 | `Port template does not exist`, `port_template_id must name a port template`, `port_template_id is only valid on dynamic templates` | a template create or update | INV-TPL-36 |
| 422 | `Switch device does not exist`, `The switch device of a hypervisor must use a driver of type 'Layer 2 Switch'` | a hypervisor create or update | INV-HYP-18 |
| 422 | `Template '<name>' has unknown hardware identity. ...` | device create from a template whose vendor or model is `unknown` | INV-DEV-3 |
| 422 | `Unknown fields: <keys>`, `Required field missing: <key>`, `Field '<key>' must be a string`, `... a number`, `... a boolean`, `... one of: <options>` | `field_data` validation | INV-FIELD-1 to INV-FIELD-6 |
| 422 | `Dynamic templates require a Hypervisor-type driver` or `Device templates cannot use a Hypervisor-type driver` | template driver of the wrong connection type, on create or update | INV-TPL-13, INV-TPL-16 |
| 422 | `Device templates must have a driver`, `Dynamic templates must have a driver`, `Dynamic templates must have a hypervisor`, `hypervisor_id is only valid on dynamic templates`, `driver_id is only valid on device or dynamic templates` | a template update whose merged driver or hypervisor breaks the create-time rules | INV-TPL-16 |
| 422 | `Referenced hypervisor or driver does not exist` | template create or update with an unknown driver or hypervisor id | INV-TPL-14 |
| 422 | `Invalid file type: must be one of ...`, `Invalid file name: path separators and traversal segments are not allowed`, `Invalid file name: a NUL character is not allowed`, `Invalid file name: at most 255 characters`, `Invalid file name: at most 233 bytes in UTF-8, the most the driver store holds in a file name`, `File too large: max <N> bytes`, `Invalid connection_type: must be one of ...` | driver upload, replace, or metadata update | INV-DRV-3, INV-DRV-4, INV-DRV-5, INV-DRV-10, INV-DRV-25 |
| 422 | `driver_metadata.json is larger than 1048576 bytes; nothing was stored`, `Driver package has a tar header record over 1048576 bytes (a pax extended header or GNU long name); nothing was stored` | driver upload or file replace whose metadata entry or tar header record is over 1 MiB | INV-DRV-7 |
| 422 | `Secret does not exist` | hypervisor with an unknown secret | INV-HYP-3, INV-HYP-6 |
| 422 | `Secret is managed by a service and cannot be used as a hypervisor credential` | hypervisor with a secret a service manages, or an update that changes the endpoint or the type of a hypervisor whose stored secret a service manages | INV-HYP-17, INV-HYP-6 |
| 422 | `Invalid JSON: ...`, `JSON import must be a list of records or an object with an 'items' list`, `'items' must be a list` | unparseable JSON import | INV-BULK-4 |
| 422 | `Invalid JSON: the document is nested too deeply or holds a number too long to read` | a JSON import nested past the parser's depth bound or holding an integer longer than 4,300 digits | INV-BULK-4 |
| 422 | `Import file must be UTF-8 encoded; re-save it as UTF-8 and retry` | an import file that is not valid UTF-8 | INV-BULK-20 |
| 422 | `Import file holds a lone surrogate escape, which is not valid text; fix it and retry` | a JSON import file holding a lone surrogate | INV-BULK-22 |
| 422 | `Invalid CSV: line <n> could not be read; fix it and retry` | a CSV import the csv module refuses | INV-BULK-25 |
| 422 | `Secret data cannot be read; an admin must replace it in the secrets service` | hypervisor with a secret whose stored data the secrets service cannot return | INV-HYP-4, INV-HYP-6 |
| 422 | `generated port names would exceed 255 characters; ...` (validation list) | a bulk port create whose last generated name is too long | INV-PORT-6 |
| 500 | `internal: missing Authorization header while resolving user groups` or `... group names` | a visibility lookup, or a name lookup with a user group to name, with no header to forward | INV-VIS-3 |
| 500 | `Internal Server Error` (the framework's unhandled-error answer) | the driver archive could not be stored on upload or file replace; no row is committed or changed | INV-DRV-20 |
| 500 | `Internal Server Error` (the framework's unhandled-error answer) | a file replace's UPDATE or commit failed, or a driver delete's DELETE or commit failed other than by the foreign key or a deadlock (INV-ERR-1); whichever archive the row names is still stored | INV-DRV-12, INV-DRV-13 |
| 500 | `Internal Server Error` (the framework's unhandled-error answer) | the database refused a row of a status batch, or its commit, other than to end a deadlock (INV-ERR-1); no row is changed | INV-STATUS-10 |
| 503 | `auth service unreachable while fetching user groups` or `auth service returned <status> when fetching user groups` | visibility lookup failed | INV-VIS-2, INV-VIS-6, INV-VIS-8, INV-BATCH-5 |
| 503 | `auth service unreachable while fetching group names`, `auth service returned <status> when fetching group names`, or `auth service group list did not end within 200 pages when fetching group names` | by-device group name lookup failed | INV-GRP-11, INV-GRP-12 |
| 503 | `Could not verify device is not in use` | the delete guard could not ask reservations or cabling | INV-DEL-5 |
| 503 | `Could not verify port is not cabled` | the port delete or rename guard could not ask cabling | INV-PORT-8, INV-PORT-10 |
| 503 | `secrets service unreachable while validating secret` or `secrets service returned <status> while validating secret` | hypervisor secret check failed | INV-HYP-4, INV-HYP-6 |
| 503 | `secrets service returned an unreadable answer while validating secret` | the secrets service answered 200 without a readable `managed_by` | INV-HYP-17, INV-HYP-6 |
| 503 | `The execution service could not say whether a dynamic instance still depends on this; nothing was changed. Try again once the execution service answers` | a dynamic template's driver or hypervisor change, a dynamic template delete, a hypervisor delete, or another switch device that asked execution for its live ledger rows and got no usable count | INV-TPL-33, INV-TPL-19, INV-HYP-7, INV-HYP-19 |
| 503 | `The port template for network cards is not stored; restart the inventory service, which stores it at startup` | an instance with ports whose template names no port template, "Network card" gone | INV-TPL-37 |
| 503 | `The template or the hypervisor is held by a change in progress; try again` | the hold read waited past 8 s for a lock | INV-DYN-12 |
| 503 | `Another request held what this one needed; nothing was stored. Send it again` | the same deadlock, on a call that carries `X-Internal-Token` | INV-ERR-1 |
| 503 | `fault injection: simulated inventory status-update failure` | the test seam fired, on the per-device route or for a whole status batch | INV-STATUS-6 |

A rejected import row is not an HTTP error: it is a `reject` entry with a `reason` in a
200 report (INV-BULK-7), and its reason is chosen as INV-BULK-28 says.

## 10. Interactions with other services

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| inventory to auth | auth | `GET /groups/user/{id}` with the caller's JWT | a non-admin's user groups, for visibility | fail closed: 503 (INV-VIS-2) |
| inventory to auth | auth | `GET /groups?skip=&limit=500` with the caller's JWT, paged until every wanted id is named, at most 200 pages | user group names for the by-device group lookup | fail closed: 503 (INV-GRP-11) |
| inventory to reservations | reservations | `GET /internal/by-device/{id}` (`X-Internal-Token`, 5 s) | delete guard: reservations booking the device | fail closed: 503, a non-JSON 200 included (INV-DEL-5, INV-DEL-6) |
| inventory to reservations | reservations | `POST /internal/names` (`X-Internal-Token`, 2 s in all) | delete guard: the purpose and owner of each transit holder | fail open: the refusal gives the ids alone (INV-DEL-3) |
| inventory to cabling | cabling | `GET /internal/forks/by-device/{id}` (`X-Internal-Token`, 5 s) | delete guard: fork wiring and connections naming the device | fail closed: 503 (INV-DEL-5) |
| inventory to cabling | cabling | `GET /connections/internal/by-port?device_id&port_name` (`X-Internal-Token`, 5 s) | port delete and rename guard: connections naming the port | fail closed: 503 (INV-PORT-8) |
| inventory to secrets | secrets | `GET /internal/secrets/{id}/value` (`X-Internal-Token`, 10 s); only the status code and, on a 200, `managed_by` are read | hypervisor secret exists and no service manages it | fail closed: 404 and 409 are 422, a managed secret is 422, a 200 without a readable `managed_by` and anything else 503 (INV-HYP-3, INV-HYP-4, INV-HYP-17) |
| inventory to storage | local disk or MinIO | put, get, remove object, on the storage threads (INV-DRV-22), each MinIO request bounded by INV-DRV-23 | driver archives | upload or download failure, a MinIO timeout included, is unhandled (500); a delete, which comes only after the row's commit, that fails leaves an orphan archive and logs its error's class name only (INV-DRV-12, INV-DRV-13) |
| inventory to execution | execution | `GET /internal/dynamic-instances/live-count?template_id=` or `?hypervisor_id=` (`X-Internal-Token`, 3 s for the whole request) | a dynamic template's driver or hypervisor change, a dynamic template delete, a hypervisor delete: execution's live ledger rows | fail closed: 503, nothing changed (INV-TPL-33, INV-TPL-19, INV-HYP-7) |
| inventory to execution, acl, reservations | | config schema, apply, and fire-time checks | device configuration | specified in `device-configuration.md` |

The calls other services make to inventory are section 7.

## 11. Configuration

| Setting | Default | Effect |
|---|---|---|
| `DRIVER_MAX_SIZE_BYTES` | `10485760` | Largest accepted driver upload (INV-DRV-4) |
| `DRIVER_STORAGE_PATH` | `/data/drivers` | Local storage root, used when `MINIO_ENDPOINT` is empty (INV-DRV-14) |
| `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET` (`herd-drivers`), `MINIO_USE_SSL` (`false`) | empty | MinIO storage when the endpoint is set (INV-DRV-14) |
| `INTERNAL_API_TOKEN` | empty | Shared service token; empty refuses every internal call (INV-INT-1) and makes the delete guard answer 503 (INV-DEL-5) |
| `AUTH_SERVICE_URL`, `RESERVATIONS_SERVICE_URL`, `CABLING_SERVICE_URL`, `SECRETS_SERVICE_URL` | the compose service names | Upstreams of section 10 |
| `HERD_FAULT_INJECTION` | unset | Enables the status-write fault seam (INV-STATUS-6); set only by `docker-compose.override.yml` |
| `APPLY_SCHEDULER_ENABLED`, `APPLY_SCHEDULER_INTERVAL_SECONDS`, `APPLY_JOB_MAX_HORIZON_DAYS`, `APPLY_JOB_CHECK_RETRY_SECONDS`, `EXECUTION_SERVICE_URL`, `ACL_SERVICE_URL` | see [ENV_VARS.md](../ENV_VARS.md) | Device configuration (`device-configuration.md`) |

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/inventory/tests/` (`test_*_unit.py`, `test_db_refusal.py`, `test_deadlock_answer.py`, `test_template_schema_validators.py`, `test_schema_bounds.py`, `test_update_explicit_null.py`, `test_storage.py`, `test_storage_atomic_write.py`, `test_storage_constraints.py`, `test_device_delete_guard.py`); `services/common/tests/test_csv_safety.py`, `services/common/tests/test_csv_import.py`; `tests/unit/test_poll_floor_parity.py`; frontend `frontend/src/test/api/deleteDeviceErrorMessage.test.ts` | SQLite in memory; `test_storage_constraints.py` turns on SQLite foreign keys, no other inventory suite does |
| Functional (through the service API) | `services/inventory/tests/test_devices.py`, `test_templates.py`, `test_ports.py`, `test_drivers.py`, `test_driver_metadata_bounds.py`, `test_driver_archive_ceilings.py`, `test_driver_storage_offload.py`, `test_driver_storage_threads.py`, `test_driver_storage_consistency.py`, `test_hypervisors.py`, `test_hypervisor_switch.py`, `test_machine_ports.py`, `test_device_groups.py`, `test_bulk.py`, `test_bulk_port_template.py`, `test_bulk_create_only.py`, `test_bulk_template_read.py`, `test_bulk_rehearsal.py`, `test_devices_internal.py`, `test_device_stored_with_its_group.py`, `test_field_data_depth.py`, `test_device_status_batch.py`, `test_device_read_visibility_gate.py`, `test_rbac_denial.py`, and siblings; frontend page tests under `frontend/src/test/pages/` | Upstream services are patched; the delete guard is patched to pass in most suites. `test_bulk_import_reasons_live_pg.py` drives the import routes with the request session on a real Postgres, in the gates' Postgres-live phase only (INV-BULK-28), `test_bulk_round_trip_live_pg.py` imports HERD's own export back there (INV-BULK-8), `test_bulk_rehearsal_live_pg.py` holds the rehearsal of templates and devices to the two imports there (INV-BULK-32), `test_bulk_template_read_live_pg.py` puts changes of a template beside a device import that names it (INV-BULK-34), and `test_device_status_batch_live_pg.py` proves the status batch all or nothing there (INV-STATUS-10, INV-STATUS-11), and `test_device_stored_with_its_group_live_pg.py` proves a device and its group stored together or not at all there (INV-DEV-4) |
| Integration (running stack) | `tests/integration/test_device_delete_guard.py`, `test_device_group_visibility.py`, `test_device_batch_fetch.py`, `test_bulk_import_export.py`, `test_driver_flow.py`, `test_driver_archive_ceilings.py`, `test_dynamic_resources.py`, `test_machine_ports.py`, `test_provisioning_failed.py`, `test_device_status_batch.py`, `test_template_description_clear.py` | Run by the required CI `integration` job and the gates |
| Stress and load | `tests/load/locustfile.py` (`InventoryBrowser`, `BulkExporter`; `ReservationUser` writes status batches through its bookings; `ImportRehearser`, `make test-load-import-rehearsals`, in no gate) | Read and export load, and the status batches every booking and release sends, three devices at a time in `create_and_release_several`; `ImportRehearser` rehearses a template with 50 devices beside device lists, its users all on the same names (INV-BULK-32, INV-BULK-33) |
| Browser end-to-end | `tests/e2e/test_inventory_filters_playwright.py`, `test_inventory_expanded_playwright.py`, `test_inventory_saved_search_late_load_playwright.py`, `test_inventory_effects_playwright.py`, `test_templates_playwright.py`, `test_dynamic_template_authoring_playwright.py`, `test_device_groups.py`, `test_drivers.py`, `test_bulk_import_export.py`, `test_add_device_ui.py` | Nightly and the gates, not per-PR CI |

Run while writing this document: the inventory backend suite (876 passed), the cited
common suites `test_csv_safety.py` and `test_internal_auth.py`, and `tests/unit/`. Not
run: the frontend suites, and the integration, load, and end-to-end suites (no stack was
started). Behavior marked unpinned was confirmed by reading the code and, for INV-GRP-7,
INV-BULK-20, INV-BULK-18, INV-BULK-12, INV-DEV-11, INV-TPL-16, INV-DRV-11, and
INV-PORT-6, by a throwaway script against the service on SQLite with foreign keys on.

## 13. Known limits and gaps

### Open defects

- Issue #2606: a write other than a device create that is committed is answered as a
  failure when the row cannot be read back after the commit. A write route answers 500, and
  an import row that updates a device, or creates or updates a template, reads `reject`
  though its change is stored (INV-BULK-7).
- Issue #2611: in a CSV import a quotation mark that is never closed takes the rest of the
  file into one cell, so the rows after it are not read as rows, and the report does not say
  so (INV-BULK-25).
- Issue #2643: in the import dialog the answer of a run sent for one file is shown beside a
  file chosen since, also after the dialog was closed and opened again, so the dry run of one
  file can read as the other's (INV-BULK-17).

(#1279 is resolved by INV-DRV-7.)

### Limits by decision

- Any signed-in user may download a driver package ([ROLES.md](../ROLES.md), Driver
  Management) (INV-DRV-17).
- The batch fetch does not force `dut_only` for a non-admin (the `get_devices_batch`
  docstring) (INV-BATCH-4).
- The internal dynamic-instance delete skips the delete guard (the
  `delete_dynamic_device_internal` docstring) (INV-DEL-9).
- The device export leaves out dynamic-instance devices rather than exporting them
  marked for the importer to skip (the `export_devices` docstring, issue #1068)
  (INV-BULK-21).
- A dynamic instance's ports may lack a field their port template requires, when it has no
  default for it: the recipe reports a card's name alone (INV-DYN-13).
- An instance create sent again with another list of ports answers the instance as it is
  (INV-DYN-13); `port_count` says how many ports it has (INV-DYN-15).
- The delete guard has no force flag (the `device_delete_guard.py` module docstring)
  (INV-DEL-7), and neither has the port delete and rename guard (the
  `port_cabling_guard.py` module docstring) (INV-PORT-8).
- The port guard counts plain cabling connections only, not a live fork's wires that
  name the port (INV-PORT-8, TOPO-CONNINT-2), and its check and the write are not
  atomic.
- Unreadable or missing driver metadata reads as no capability (the
  `_parse_driver_metadata` docstring) (INV-DRV-7).
- An admin status write ignores reservation holds (INV-STATUS-9). The manual's
  troubleshooting page ([troubleshooting.html](../manual/troubleshooting.html)) says
  `OFFLINE` or `MAINTENANCE` means an admin took the device down on purpose, and
  reservations' own conflict check reads its own database, not inventory's status.
- The delete guard's check and the delete are not atomic (INV-DEL-8). The window after
  a cancel is recorded in the `device_delete_guard.py` module docstring, and the same
  check-to-commit window is an accepted known limit of the topology delete guard (issue
  #977, [topology.md](topology.md)).

Documentation that disagrees with the code: [ROLES.md](../ROLES.md) and
[ENV_VARS.md](../ENV_VARS.md) each make an inventory statement the code contradicts
(the driver connection types and template types, and whether the MinIO bucket must
exist); #1025 tracks the corrections.
- Three older device-scoped reads (`GET /devices/{id}`, `GET /ports/{id}`,
  `GET /device-groups/device/{id}`) carry inline visibility checks that test existence before
  visibility, so during an auth outage an unknown id answers 404 while a hidden existing id
  answers 503, where the shared helper's routes answer 503 for both. Verified and judged
  negligible on 2026-10-06; no issue.

### Rules with no test

- INV-STATUS-7: status writes other than a batch with `only_from` or `write_number` have no compare-and-swap.
- INV-STATUS-8: create and import create accept any status.
- INV-STATUS-9: an admin status write ignores reservation holds.
- INV-TPL-6: a key repeated across sections.
- INV-TPL-24: a template's type cannot change.
- INV-PORT-9: repeated port names on one device.
- INV-GRP-15: a device left in no group is not returned to `No Pool`.
- INV-DRV-9: the storage key, the store-before-commit order, and the cleanup on a
  refused commit.
- INV-DRV-17: a user-role download and the download content type.
- INV-DRV-18: capability flags and uploader on a file replacement.
- INV-BULK-3: export content (clear passwords).
- INV-DEL-8: the guard and the delete are not atomic.
- INV-DYN-9: the generated-name attempt cap.
