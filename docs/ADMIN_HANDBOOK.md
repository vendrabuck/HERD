# Admin Handbook

Operational playbook for administrators. For the permission matrix, see [ROLES.md](ROLES.md). For first-install steps, see [FRESH_SETUP.md](../FRESH_SETUP.md). For day-2 ops, see [OPERATIONS.md](OPERATIONS.md).

## Who does what

| Task | User | Admin | Superadmin |
|---|:---:|:---:|:---:|
| Register, log in, edit own profile | yes | yes | yes |
| Browse inventory (within visibility) | yes | yes | yes |
| Create, edit, cancel, and release own reservations | yes | yes | yes |
| List every user's reservations (`GET /reservations/?all=true`) | - | yes | yes |
| Edit, cancel, and release any user's reservation, and edit its live topology | - | yes | yes |
| Declare a long-running test | own only | own only | own only |
| Upload drivers, create templates | - | yes | yes |
| Create/delete devices and ports | - | yes | yes |
| Create/delete device groups and assign permissions | - | yes | yes |
| Create/delete user groups and manage membership | - | yes | yes |
| Execute drivers (`POST /execute`) | configure-only, with device manage grant | yes | yes |
| Grant and revoke ACL grants (devices, topologies, reservations, secrets) | - | yes | yes |
| Promote a user to admin or demote | - | - | yes |

A non-admin may call `POST /api/execution/execute` when `action == "configure"` and the
caller holds an ACL `manage` grant on the target device; every other non-admin call to
that endpoint is rejected 403. Full API-level matrix with every endpoint:
[ROLES.md](ROLES.md).

## First-day setup (after FRESH_SETUP.md)

The superadmin is seeded from env vars on first startup. After that:

1. **Log in as superadmin.** HERD has no password change or reset route, so the seeded `SUPERADMIN_PASSWORD` stays the account's password; do not seed a default.
2. **Promote anyone else who needs admin**: **Administration > Users**, then **Promote to admin** on the person's row (or `PUT /api/auth/users/{id}/role` with body `{"role": "admin"}`).
3. **Create a few user groups** to start (e.g. `networking`, `security`, `qa`). New users land in `Not Grouped` automatically.
4. **Upload one or more drivers** (see [Seeding drivers](#seeding-drivers) below).
5. **Create a template per device class**, pointing at the matching driver. Mark DUT templates `Management`; infrastructure templates use the relevant switch type.
6. **Create your devices** from those templates. They auto-assign to the `No Pool` device group.
7. **Create device groups** and bulk-move devices out of `No Pool` into the right groups.
8. **Grant each user group permissions** on the device groups it should see.

At this point regular users can log in, see the equipment they have access to, and start reserving.

## Seeding drivers

A driver is a Python package that teaches HERD how to log into and configure a real piece of hardware.

1. Get the driver package (`.zip` or `.tar.gz`, ≤10 MB). Driver authors: see [DRIVERS.md](DRIVERS.md) and its packaging-quickstart section.
2. Go to **Drivers** (under the Administration menu).
3. Click **Upload Driver**. Fill in:
   - **Name** (unique; e.g. `juniper-fw-mgmt`).
   - **Description** (what it drives).
   - **Connection type** (`Management` for DUTs, `Layer 1 Switch` / `Layer 2 Switch` / `Layer 3 Switch` for infrastructure, or `Hypervisor` for a dynamic-resources recipe driver).
   - **File** (the `.zip` or `.tar.gz`).
4. Upload. The driver is stored locally under `/data/drivers/` by default (or in MinIO if configured) and validated on first use. The upload itself refuses with 422 a `driver_metadata.json` over 1 MiB, and a `.tar.gz` holding a tar header record over 1 MiB or past one of the fixed tar ceilings (entries, decompressed size, header bytes, sparse members), and stores nothing (see [DRIVERS.md](DRIVERS.md)).

Drivers are reference-counted by templates: you can't delete a driver that a template points at. Remove the template first or update it to a different driver. For the same reason, changing a driver's connection type is refused with 409 when a template using it could not take the new type (a device template cannot use a `Hypervisor` driver, and a dynamic template needs one; issue #1018).

## Creating templates and devices

### Templates

Templates define the fields your devices carry. Three template types:

- `device` templates define a class of physical or cloud Device. Must reference a driver.
- `port` templates define a class of Port. Ports are children of devices; no driver.
- `dynamic` templates define a hypervisor-backed instance type (ADR 0004, issue #32):
  they pair a registered hypervisor with a `Hypervisor`-connection-type recipe driver so
  a reservation can materialize an instance rather than claim a physical device.

Typical workflow:

1. **Templates > Create Template** (Templates is its own top-level nav item).
2. Pick `device`, `port`, or `dynamic`.
3. If `device`, pick the driver and mark `exclusive` (default true). Exclusive devices enforce one-reservation-at-a-time; non-exclusive are shared infrastructure. If `dynamic`, pick a `Hypervisor`-connection-type recipe driver and a registered hypervisor (see Hypervisors below and [docs/design/0004-dynamic-resources.md](design/0004-dynamic-resources.md)).
4. Fill in **Vendor** and **Model** (e.g. `Juniper Networks` / `EX2300`). **Part number** is optional and only used when the template represents a specific orderable SKU. The **Suggest with AI** button (admin only, requires an AI provider to be configured) infers vendor/model from the template name; review and edit before saving. Identity fields enable the AI reservation assistant to ground responses in actual hardware context.
5. Add field sections with typed fields (`string`, `number`, `boolean`, `password`, `dropdown`). Add per-field defaults where useful. Password fields are masked in the UI and excluded from search; a password field's default is stored in clear and shown to admins, while non-admin template reads return it as `********`.
6. Save.

Changing a template mid-life is fine, but: new required fields without defaults will break existing devices' validation. Prefer adding optional fields. An update that names a driver or a hypervisor is checked against the same rules as a new template (a device template cannot lose its driver, and the driver's connection type must fit the template type), and is refused with 422 in the create path's words (issue #1018).

### Hypervisors

**Admin > Hypervisors** registers the backends dynamic templates create instances on: a name, the endpoint, a free-form type, and the secret that holds its credentials. Two settings decide who may use it:

- **Bookable by device group** (issue #1053). Non-admins see and book a dynamic template only when its hypervisor names a device group and one of their user groups has a permission on that device group, the same permission rows that make devices visible. **Admins only** (no device group) is the default and the value every hypervisor registered before this setting existed has, so open each hypervisor to the right group after upgrading. Admins can always book every template.
- **Enabled** (issue #1033). While unticked, bookings of the hypervisor's dynamic templates are refused with a message naming the hypervisor, and the execution service creates no new instance on it for bookings taken before you disabled it (those reservations fail at the provision timeout). Instances that already exist are still torn down. Use it while a hypervisor is down for maintenance.

A non-admin owner sees the instance device of their own live reservation without any permission on "No Pool" (issue #1030); see [ROLES.md](ROLES.md#instance-devices-of-your-own-reservation).

### Devices

**Administration, Add Device**, then click **Add Device** to open the form. Give a name, pick the template, set the topology type, and fill in field data. The form has no group field: every new device joins `No Pool`; move it into a real group under **Administration, Device Groups**.

**From a list.** Where `AI_ADMIN_ASSISTANT_ENABLED` is on (off by default), **Administration, Create with AI** turns a description or a pasted list of up to 50 devices of one template, or a table or CSV file of up to 500, into a plan, which the inventory rehearses. Of a table the AI model is told the headers and the kinds of text under them, never a cell, and a table whose columns you match yourself needs no AI provider. You read every value, type the passwords the template requires, and create the devices with one button; it never changes a device that exists. Where no template fits, **Plan a new template** on the same page makes one: the AI can propose its fields from a description, you correct them, pick the driver, and say of each field whether it holds a password or another secret, and its devices can be added to the plan, so that one button creates the template and then the devices. The manual's page [Create with AI](https://vendrabuck.github.io/HERD/manual/admin-create-with-ai.html) explains every mark and result. To turn the page on, set the variable in `.env` and run `make up` (`make prod` on a production host).

**Deleting a device** is refused with 409 while wiring depends on it: `device_in_use` when a live reservation books it or routes through it as a transit hop on its fork (the response lists `reservation_ids` and `transit_reservation_ids`, and names the latter by purpose and owner in `transit_reservations`), and `device_cabled` when any cabling connection still names it (remove the cables on the Connections page first). If reservations or cabling cannot be reached the delete fails closed with 503. There is no force flag. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#deleting-a-device-is-refused-with-409-device_in_use-409-device_cabled-or-503).

### Ports

From an existing device's page, **+ Add Port**. Pick a port template, fill in field data, submit. **+ Add Multiple Ports** creates a run at once from a name prefix, a starting index, and a number of instances.

**Deleting or renaming a port** is refused with 409 `port_cabled` while any cabling connection names it, because a cable records its ports by name (the response carries `connection_count` and `connection_ids`). Remove the cables on the Connections page first. If cabling cannot be reached the delete or rename fails closed with 503. Editing only a cabled port's field data is allowed. There is no force flag. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#deleting-or-renaming-a-port-is-refused-with-409-port_cabled-or-503).

**Sharing a trunk** between two Layer 2 switches lets any number of active reservations use it (ADR 0019). On the admin **Connections** page, the Sharing column shows each cable, **Shareable chains** lists the switch-to-switch chains that can be shared, and sharing a chain, or making it exclusive again, takes one confirmation that names every cable of it. A chain is the cable plus every cable reached through devices with no driver, such as patch panels, and it changes together. It is refused (422) when an end is a server, a Layer 3 switch, or a Layer 1 switch, and refused (409) while execution holds wiring on one of its ports or an active reservation wires one, and when made exclusive while more than one active reservation uses it. The ends of a shared cable are backbone ports: HERD never adds one to a reservation's VLAN or cross-connects it, and the topology editor does not take one as the end of a drawn link. Deleting one cable of a longer shared chain, or creating an exclusive cable that would join one, is refused until the chain is made exclusive.

## Device groups (visibility)

Device groups control which devices non-admin users can see.

- A device group is a named collection of devices.
- A device group can have user-group permissions attached. If user group `networking` has access to device group `lab-a`, then every user in `networking` can see and reserve every device in `lab-a`, and can see and book the dynamic templates of every hypervisor whose **Bookable by device group** is `lab-a` (issue #1053).
- A device can be in multiple device groups.
- Admins always see all devices regardless of group memberships.
- The `No Pool` group is seeded on startup; new devices auto-join. When you bulk-add a device to any other group, it's auto-removed from `No Pool`. A bulk add that names any unknown device id adds nothing and answers 422 `Devices not found: <ids>` (issue #1019).

### Setup

1. **Administration > Device Groups > Create Device Group**. Name + description, then **Create**.
2. **Add devices**: on the group's page, **Add or Remove Devices** opens a TransferList. Move from "Available Devices" to "Group Devices".
3. **Add user-group permissions**: **Add or Remove Permissions** opens the same kind of list; move user groups from "Available User Groups" to "Assigned User Groups".

Each move in either list is saved at once; there is no separate Save.

The button between the lists says how many items it moves (`Move 2`). Only ticked items the list shows are moved: a search that hides a ticked item unticks it, so move what you ticked before you search for the next one. The list says how many it unticked, under its search box.

If an add is refused because a device was deleted meanwhile, nothing is added. The message names the device (`Devices not found: Switch 3`), the list drops it once it has been read again, and the other ticks stay, so press the button again to add the rest.

To restrict a user group: remove its permission from the device group, not the user from the user group.

## User groups

User groups do the opposite: they collect users so you can grant many of them access at once.

- A user can be in multiple user groups.
- The `Not Grouped` group is seeded; new registrations auto-join. When a user is added to any other group, they're auto-removed from `Not Grouped`.
- Admins and superadmins can CRUD groups and bulk-manage members. A bulk add that names any user id with no account adds nobody and answers 404 `Users not found: <ids>` (issue #1009).

Setup is symmetrical to device groups: **Administration > User Groups > Create User Group**, a name, **Create**, then move people from "Available Users" to "Members" on the group's page; each move is saved at once. The move button and the search work as in the device group lists above.

## Promoting and demoting users

Only superadmins. On **Administration > Users**, each row has a **Promote to admin** or **Demote to user** button; an admin sees the page without them. The superadmin's row and your own have none. Under the hood this is `PUT /api/auth/users/{id}/role` with the new role. Only `user` and `admin` are assignable; a request with `role: "superadmin"` is refused with HTTP 400, since the superadmin role can only be set outside the API (see [ROLES.md](ROLES.md#superadmin)).

## Reservations administration

### Viewing anyone's reservations

The calendar is cross-user for every role. A non-admin sees a reservation there only
when they can see every device in it. The
reservations list (`/reservations`) is scoped to your own reservations by default for
every role. Admins and superadmins get an "All reservations" toggle on that page that
switches the list to every user's reservations; it is wired to the admin-only
`GET /reservations/?all=true` query param (issue #340). A non-admin who passes
`all=true` is rejected with 403 `Only admins can list all reservations`. The toggle sits
in the page's left filter panel (issue #959), and the search and filters there apply
inside whichever view is on.

`GET /reservations/` takes these optional filters (issue #959), each combined with the
others and with `sort_by`, `sort_dir`, `skip`, and `limit`; `total` is the filtered
total:

| Parameter | Meaning | Bad value |
|---|---|---|
| `search` | Case-insensitive substring of `purpose`. A term of 8 or more hex digits (hyphens ignored) also matches an id prefix. At most 200 characters. | 422 when too long |
| `status` | One status; repeat the parameter for several (`status=PENDING&status=ACTIVE`). | 422 |
| `purpose_category` | One configured category, or `none` for reservations with no category. | 422 for a category not in the configured list, including one since removed from it |
| `starts_after`, `starts_before` | `start_time` at or after, or strictly before, a timezone-aware ISO 8601 instant. | 422, including a timestamp with no offset |
| `ends_after`, `ends_before` | The same bounds on `end_time`. | 422 |
| `id` | Only the reservations with exactly these ids; repeat the parameter for several, at most 100 (issue #2164). | 422 for more than 100, or for an id that is not a UUID |

The bounds are half-open, so for one instant `now` the page's three periods partition
the rows: Upcoming is `starts_after=now`, Current is `starts_before=now&ends_after=now`,
and Past is `ends_before=now`. The `/api/v1/reservations` facade does not take these
parameters; it still forwards only `skip` and `limit`.

### Acting on someone else's reservation

Admins and superadmins can cancel or release any reservation, change its devices, end
time, and purpose, and edit its live topology, not just their own (issue #2164). When you
add a device to a regular user's reservation, it must be one that user can see; the
dialog marks the others and the save refuses them. Reading one reservation by id
(`GET /reservations/{id}`) stays with its owner, so the page finds other people's through
the list.

To cancel one, turn on the
"All reservations" toggle, then use the Cancel action on the target row (or call
`DELETE /reservations/{id}` directly). This frees a stuck or abandoned lab without
database surgery. The cancel is audited: when an admin cancels a reservation they do
not own, the reservation's `cancelled_by` field records the acting admin's user id; an
owner cancelling their own reservation leaves `cancelled_by` null. The cancel emits the
same `reservation.cancelled` event as an owner self-cancel, so the owner is still
notified and the devices are released. A non-admin cancelling a reservation they do not
own gets 404.

### Recovering a FAILED reservation

A FAILED reservation never became active and holds no devices; the row is kept for audit. What it held while it was being set up is released. If you need to investigate, there are three causes:

- **The devices could not be reserved** when an immediate booking was made: the log of the reservations service has `action=reservation_provision_failed` with the reservation id. The usual cause is that inventory did not answer during the three attempts. Book again once inventory is healthy.
- **A dynamic instance could not be created**, or execution reported no result within `PROVISION_TIMEOUT_SECONDS` (900 by default). Look at the execution runs of the reservation, and see [Hypervisors](#hypervisors).
- **The window passed before the reservation could start**, for example because HERD was down. A scheduled reservation whose devices cannot be reserved at its start goes back to `PENDING` and is tried again until its end time.

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#reservation-is-failed).

### Utilization report

Admin-only page at `/reporting`. Answers "who used what, for how long" across completed reservations in a selected window.

- Pick a window: **7 days**, **30 days**, or **Custom** (two date pickers; UTC-anchored so what the picker shows matches what the backend filters on regardless of browser timezone). Default is 30 days.
- Headline cards show **total reservation-hours**, **reservations counted**, and **execution runs** for the window. The runs count is sourced from the execution service; if that service is unreachable the card shows `n/a` and the rest of the report still renders.
- **Daily trend chart**: SVG bar chart of reservation-hours per UTC day in the window. A reservation spanning midnight contributes to both days correctly.
- Five tables:
  - **By User** (owner name, hours, reservation count)
  - **By Device** (device name with its template, hours, count)
  - **By Group (cost center)** (user-group name, hours, count; users in multiple groups count against each, users with no group land in `Ungrouped`)
  - **By Topology Type** (`PHYSICAL` / `CLOUD`, hours, count)
  - **By Template** (template name, hours, count)
- **Fleet Utilization** card: every inventory device joined against reserved hours in the window, with a per-device utilization rate (`reserved hours / window hours`), the device's current status, and an "Idle only" toggle that filters to devices with zero bookings in the window. Summary numbers show the fleet-wide rate, device count, and idle count. Unlike the tables above, this slice counts ACTIVE plus COMPLETED reservations by default, so in-flight usage is visible in a window that includes the present; an explicit `status` query applies to every section. The denominator is always the full window: device status has no history, so a box that sat in MAINTENANCE shows a low rate with its current status next to it rather than a silently adjusted denominator. If the inventory service is unreachable the card degrades to an "unavailable" notice and the rest of the report still renders. The rate is not clamped at 100 percent; overlapping rows (possible when the filter includes FAILED) show through rather than being hidden.
- **Purpose** section (issue #646 phase 1): a ranked bar of device-hours by lab purpose category, plus two mix tables (top 10 by device-hours, with a show-all toggle) breaking the same window down by user and category and by device and category. A reservation with no `purpose_category` set AND no AI suggestion reports under an explicit `unclassified` bucket rather than being dropped, so the gap in coverage is visible; since phase 2 (ADR 0013 point 9), a reservation with a suggestion but no confirmed category moves out of `unclassified` into its own bucket instead (see the `ai_suggested` bullet below), so `unclassified` now means genuinely untouched, not merely unconfirmed. Like the tables above, this section honors the COMPLETED-only default (and any explicit `status` override). Since phase 3, the by-device mix table's totals are INCLUSIVE of transit gear: a switch or router the reservation's fork wiring passed through, but never reserved, inherits the reservation's category and counts toward the same row (a device both reserved and on a path counts once, as reserved). A "Transit" column shows the transit share of a row's hours, with the percentage of the row's total in muted text and a small "transit" tag on a row that is transit-only; a helper line under the table names which semantics are in effect ("Includes transit gear on the reservation's paths" or "Reserved devices only"), driven by the `include_transit` query parameter described below (default true). A dynamic-only reservation still counts toward the category and user breakdowns with zero device-hours and contributes no device row of its own. The section is hidden cleanly if the backend has not shipped it yet (`by_purpose` absent from the response).
- **AI-suggested (`ai_suggested`) purpose bucket** (issue #646 phase 2, ADR 0013 point 9): `by_purpose_suggested` in the same report, same shape as `by_purpose` (`purpose_category`, `reservations`, `device_hours`), keyed by the AI suggestion's top category for every reservation that has a suggestion but no confirmed `purpose_category` yet (dismissed suggestions still count here; dismissing only removes a row from the review queue below, not from reporting). A row never appears in both `by_purpose` and `by_purpose_suggested`: the moment an owner or admin confirms a category, the row moves into `by_purpose` under that value and drops out of the suggested bucket, even if the suggestion itself is still stored. CSV: a standalone `purpose_suggested` section (`section=purpose_suggested`), same two-column shape as `purpose`.
- **Purpose review** (issue #646 phase 2, ADR 0013 point 10; reconciler task and outcome taxonomy per the 2026-09-05 amendment, issues #702/#706): a separate admin-only page at `/admin/purpose-review` (**Purpose Review** under **Administration** in the nav), not part of the Reporting page itself, backed by a background reconciler on its own task (`purpose_classify_loop`, its own `PURPOSE_CLASSIFY_INTERVAL_SECONDS` interval, independent of the reservations expiration task since issue #702) that picks up to `PURPOSE_CLASSIFY_BATCH_SIZE` terminal reservations per tick, oldest-requested first, and calls the AI orchestrator's internal classify-purpose endpoint for each, storing the returned suggestion without ever writing `purpose_category` itself. A reservation becomes eligible the moment it goes terminal (COMPLETED, CANCELLED, or FAILED): that transition stamps `purpose_classify_requested_at` automatically, so nothing needs enabling per reservation. If the orchestrator's `AI_PURPOSE_CLASSIFICATION_ENABLED` flag is off, the reconciler sees a `403` carrying a structured `purpose_classification_disabled` marker; the same not-available treatment applies to a `404`, which means the running orchestrator image predates the classify endpoint entirely (a mixed-version deployment mid-upgrade, or a stack where only reservations was updated). Either way the reconciler logs it once (403 and 404 are kept distinguishable in that log line) and ends that tick without marking any row as attempted. Since issue #706, two more outcomes also end the tick without counting an attempt: a `403` WITHOUT that marker (most likely a stale internal token after a rotation, logged as a warning rather than the flag-off info) and a `transient` outcome (the provider's own error or rate limit, a 503 or 504, or an AI orchestrator that cannot be reached, since a rate limit or an outage can outlast the attempt cap many times over). A model endpoint can fail the same way on one reservation's prompt at every tick, so a tick that ends like this before the provider answered for any reservation puts the one it ended on at the back of the queue, and the next tick goes on with the others. Since issue #2648 a refusal that is the reservation's own does not end the tick: an answer of the model that cannot be used or was cut off, and a model that ran out of time, each count an attempt on that row, and the reconciler goes on to the next one. The owner's spent daily token quota counts no attempt: that owner's reservations wait until the quota is back, and the reconciler goes on with the other owners' reservations. A request that the provider itself refuses (its 400, 413, or 422: a prompt longer than the model's context window, or a setting the endpoint does not take) counts an attempt only when the provider answered for another reservation of the same tick, so a wrong setting uses up nobody's attempts. An answer that does not come in time is deliberately NOT treated as transient (2026-09-05 amendment, proven live on the dev stack: one slow-answering reservation was stalling every eligible row behind it forever, oldest-requested-first): it is per-row evidence rather than provider-wide evidence, so it counts an attempt on that row and the reconciler moves on to the next row in the same tick. A genuine per-row rejection (any other non-200 status, or a 200 whose body is not a usable suggestion: one that does not parse, or anything but a JSON object with a string `top_category`, issue #1543) also increments that row's attempt count; a timeout or a rejection each move a row toward `PURPOSE_CLASSIFY_MAX_ATTEMPTS` before it stops retrying on its own (the backfill endpoint below resets a capped row to try again). `GET /api/reservations/admin/purpose-review?skip=&limit=&category=` (admin-only) pages through reservations that have an undismissed suggestion still worth a look: a row with no confirmed category, or a confirmed category that disagrees with the suggestion's top category, so an admin can catch a bad self-classification too; a confirmed row that agrees with the AI drops out of the queue on its own. Each item carries `reservation_id, user_id, purpose, start_time, end_time, status, purpose_category, purpose_suggestion, purpose_suggested_at, device_count`; `category` filters on the suggestion's top category. `POST /api/reservations/admin/purpose-review/{id}/accept` (JSON body `{"purpose_category": <value>}`; a JSON `null` VALUE, as in `{"purpose_category": null}`, accepts the suggestion's own top category, while a bare `null` or empty body is a 422; a non-null value must be in the configured taxonomy) writes `purpose_category`/`purpose_category_set_by`/`purpose_category_set_at` with the accepting admin as `set_by`, even when the value it writes equals what an owner had already picked. `POST /api/reservations/admin/purpose-review/{id}/dismiss` marks the suggestion reviewed-and-declined (it keeps its `ai_suggested` status and stays in the reporting bucket above; only the review queue stops surfacing it). Both return 404 for an unknown reservation and 409 `Reservation has no suggestion to accept` when the reservation has none yet.
- **Classify now** (issue #822): the Purpose Review page lists only reservations that already carry a suggestion, so a finished reservation with none is classified from its detail view instead. Open the reservation on the Reservations page (admins can list everyone's with the "All reservations" toggle), and on the Details tab click **Classify now**; the button appears only for an admin, on a COMPLETED, CANCELLED, or FAILED reservation with no suggestion. It calls `POST /api/reservations/admin/purpose-review/{id}/classify`, runs the classifier for that one reservation immediately, and ignores `PURPOSE_CLASSIFY_MAX_ATTEMPTS`, so it is also the retry for a single exhausted row. A successful answer toasts the suggested category and the row appears on the Purpose Review page; a timeout, transient, unusable, failed, or forbidden outcome toasts a sentence naming it, so check the AI orchestrator; with `AI_PURPOSE_CLASSIFICATION_ENABLED` off the toast reads "Purpose classification is disabled." and nothing is stored.
- **Classify history (backfill)**: the **Classify history** button on the Purpose Review page, or `POST /api/reservations/admin/purpose/backfill` (admin-only, no body), marks every terminal reservation that has no suggestion and no classify stamp yet, confirmed or not, as eligible for the sweep, by stamping `purpose_classify_requested_at`; the same timestamp the terminal-transition sites stamp automatically. It also resets `purpose_classify_attempts` to 0 on any row that already hit `PURPOSE_CLASSIFY_MAX_ATTEMPTS` and still has no suggestion, so a batch of rows capped out by a transient condition (a mixed-version deployment where the orchestrator did not yet expose the classify endpoint, for example) gets another run instead of needing a manual database edit. Both kinds of row count into the single `{"marked": <count>}` response, and the endpoint is idempotent: running it again after the sweep has caught up returns `{"marked": 0}`.
- **Activity through HERD** section: active device-hours beside reserved device-hours, by user, by group, and by device, with the hours a **Long-running test** declaration covers and the hours of cancelled reservations in columns of their own. An hour is active for a device when someone started a driver run on it, a scheduled apply fired, a configuration version was saved, or a commit of the reservation's topology changed its connections; HERD's own wiring and health polls do not count, and a session opened directly on a device is not seen. HERD started to measure when the release with this feature was installed, so a reservation that ended before that reads "Not measured". The figures are a hint about unused equipment, not a verdict: ask before you act on one.
- Reservations are clamped to the window: a 30-day reservation seen through a 7-day window contributes 7 days, not 30.
- Only COMPLETED reservations count by default; Fleet Utilization adds ACTIVE, and Activity through HERD counts ACTIVE, COMPLETED and CANCELLED. The underlying endpoint accepts an optional `status` query param if you want a different slice.
- **CSV export**: "Download CSV" button on the By User, By Device, By Template, Fleet Utilization, Purpose, and Activity through HERD tables. User/device/fleet/purpose CSVs come from the server; the template CSV is serialized in the browser from the same rollup the table uses. A free-text cell that would otherwise open as a spreadsheet formula (an owner_name or device name beginning with `=`, `+`, `-`, `@`, a tab, or a carriage return) is neutralized with a leading single quote before it is written, server-side via `herd_common.csv_safety.csv_safe_cell` and, for the browser-built template CSV, the page's own `csvSafeCell` (issue #910, see [BULK_IMPORT_EXPORT.md](BULK_IMPORT_EXPORT.md#csv-formula-injection-neutralization-issue-910)); this report has no CSV importer, so the neutralization is one-way.

Under the hood:

- `GET /api/reservations/reports/utilization?start=&end=&status=&include_transit=` returns `UtilizationReport{window_start, window_end, total_hours, total_reservations, by_user, by_device, by_topology_type, by_day, by_group, execution_run_count, health_poll_run_count, fleet, by_purpose, by_user_purpose, by_device_purpose, by_purpose_suggested, transit_included, activity}` (admin-only). `fleet` is `FleetSection{device_count, idle_device_count, window_hours, total_reserved_hours, utilization_pct, devices}` or `null` when inventory is unreachable. Each purpose bucket carries `purpose_category`, `reservations`, and `device_hours`; `by_user_purpose` adds `user_id` and `owner_name`. `by_purpose_suggested` (issue #646 phase 2) shares `by_purpose`'s three-field shape but is a separate list, never merged into `by_purpose`. `by_device` adds `device_id`, `device_name`, `transit_reservations`, and `transit_hours`; `by_device_purpose` adds `device_id`, `device_name`, `transit_reservations`, and `transit_device_hours` (issue #646 phase 3; the names issue #2150: inventory's current name, else the one the reservations kept, else empty): `reservation_count`/`hours` and `reservations`/`device_hours` are INCLUSIVE of transit gear (the switches and routers a reservation's fork wiring passed through), and the transit fields report that share alone. `include_transit` (default `true`) toggles the inheritance; `transit_included` on the response echoes the effective value. When `include_transit` is true and the cabling service cannot answer (unreachable, or a non-200), the request fails CLOSED with 503 `{"error": "transit_gear_unavailable"}` rather than silently reporting zero transit devices.
- `GET /api/reservations/reports/utilization.csv?start=&end=&section=user|device|fleet|purpose|user_purpose|device_purpose|purpose_suggested|activity&status=&include_transit=` returns a `text/csv` download with `Content-Disposition: attachment`. `section=template` is rejected with 422 because the template rollup depends on the inventory service and is computed client-side. `section=fleet` returns 503 `Inventory service is unreachable` when the inventory join cannot be made (the CSV has no way to degrade partially); any section returns the same `transit_gear_unavailable` 503 as the JSON route when cabling cannot answer and `include_transit` is true. The purpose sections are standalone (`purpose`, `user_purpose`, `device_purpose`, `purpose_suggested`) rather than an extra column on `user`/`device`, since a single user or device can span multiple categories in the window and a CSV row cannot carry more than one; `device` and `device_purpose` gained trailing `transit_reservations`/transit-hours columns in phase 3, appended after the existing columns, and, since issue #2150, end with a `device_name` column after those, as `user_purpose` ends with an `owner_name` one. A reader that checks for an exact header or number of columns in these three sections needs the new one.
- The purpose taxonomy is the reservations service's `PURPOSE_CATEGORIES` setting (see [ENV_VARS.md](ENV_VARS.md)): a comma-separated list that replaces the seven-category default, read by `GET /api/reservations/purpose-categories` and enforced at write time on create and on `PATCH /{id}/purpose-category`. It is a plain string list, not an enum and not a table, so removing a category from the list does not rewrite reservations that already carry it: their `purpose_category` value stays as it was, and reporting still shows it, only the create/edit dropdown stops offering it going forward.
- For the fleet section the reservations service pages through inventory's `GET /api/inventory/devices` (500 per page, forwarding the admin JWT); devices deleted from inventory keep their hours in `by_device` but are omitted from `fleet`.
- The reservations service calls the execution service's `GET /api/execution/runs?created_after=&created_before=&limit=1&exclude_initiator=health_poll&exclude_initiator=device_check` endpoint, forwarding the admin JWT, and reads `.total` for the run-count card, so the card leaves out HERD's own health polls and device checks. A second call with `initiator=health_poll` fills `health_poll_run_count` (API only; the page does not show it).
- The reservations service calls the auth service's batch endpoint `POST /api/auth/groups/users/groups` once with the full set of distinct report users (request body `{user_ids: [...]}`, response `{user_id: [group, ...]}`) to build the By Group slice, so the rollup is a single round-trip rather than one call per user.
- The **By Template** slice is still computed on the client by joining `by_device` with the inventory device list, so the hours of devices deleted since the reservation was created are in one row, `Deleted devices`, whatever template they had. When the device read fails, the card says so with a Retry button in place of the table, and its CSV button is disabled; a table already shown stays, under a notice.
- Postgres has indexes on `reservations.start_time`, `end_time`, and `status` so the window scan stays cheap as data grows.

## Driver execution

The execution service runs driver code on infrastructure at reservation lifecycle events. Admins can:

- **View execution runs** at `/api/execution/runs` (paginated). Each run records the driver, action, status (`PENDING` and `RUNNING`, then `SUCCESS`, `FAILED`, or `TIMEOUT`), output, error, duration, and input params. The driver method's keyword arguments are stored masked: a value under a credential-named key, and the rest of a configuration line after a keyword such as `password`, `secret`, `community`, `key`, or `md5`, read `[redacted]`, and `input_params.method_kwargs_redacted` says whether anything was masked. A reservation owner who is not an admin can list the runs of their own reservation, but only those on devices inside their device-group visibility; a run on a transit switch they cannot see is left out of the list and its transcript answers 404. Runs a dynamic-resource recipe makes are filed under the hypervisor, not a device, so only admins see them. In their output, a value the recipe returned in `field_data` under a password field of the template reads `***REDACTED***`; the instance device in inventory holds the value while the instance exists.
- **Manually execute** a driver method: `POST /api/execution/execute` with device id, action, user id, reservation id, and method_kwargs. A reservation id must name a reservation that holds the device (and, for a non-admin caller, one they own), or the call is refused with 422 before anything runs.
- **Retry a failed run**: `POST /api/execution/runs/{id}/retry`. Only runs with status `FAILED` or `TIMEOUT` can be retried; successful runs are immutable. A retried dry run stays a dry run (the run records `dry_run` in its `input_params`); a run created before that record existed cannot be retried (409). A run stores its arguments masked; when masking changed them, the retry reads the configuration back from the config version the run names (inventory's apply paths always name one) and refuses with 409 when there is none or it no longer matches.

Execution is mostly event-driven via NATS: reservation lifecycle events trigger L1 port connect/disconnect and L2 VLAN provision/deprovision automatically. Manual `/execute` is for AI commits with configs and for ad-hoc admin actions.

## ACL grants (devices, topologies, reservations, secrets)

Device visibility for non-admin users is primarily via device groups (above); ACL
device grants layer narrower per-device carve-outs on top (e.g. the execute-drivers
carve-out above, and the reservation-owner widening on device-config writes). ACL also
covers topology, reservation, and secret resources.

- `POST /api/acl/grants` creates a grant: `{resource_type: "device|topology|reservation|secret", resource_id, group_id, permission: "view|manage"}` (`group_id` is the user-group UUID).
- `manage` implies `view`.
- `POST /api/acl/check` checks if a user has a given permission on a resource.
- `GET /api/acl/resources?user_id=&resource_type=&permission=` lists resources accessible to a user.

The **Grants** page (Administration) lists, creates, and deletes grants, and names the device, topology, reservation, or secret each one is about.

What a grant changes today: a device `manage` grant lets the group run `configure` on the device, save its configuration versions, and apply or schedule them; a secret grant opens the secret's metadata (`view`), or its value (`manage`); creating, replacing, and deleting a secret stays with admins. A device grant does not make the device visible; that is what device groups do. HERD stores topology grants, reservation grants, and device `view` grants and answers `/check` for them, but no service asks, so they open nothing.

In practice you rarely need manual ACL grants for daily use. Without any grant, every signed-in user can open and clone every topology, and only its creator and admins can change or delete it; a reservation is open to its owner and admins, and shows on the calendar to anyone who can see all of its devices.

When the auth service does not answer, the ACL service answers a check with 503 `Could not read the user's groups, so the permission was not checked. Retry the request.`, and HERD treats that as no grant. A scheduled configuration apply is the exception: it waits and asks again (see below).

## Device configuration versions and applies

Every device page ends with **Configuration history** and **Scheduled applies**; [USER_GUIDE.md](USER_GUIDE.md#device-configuration) describes what each person may do there. For an operator:

- A config apply needs a `Management` driver; for any other the apply and the schedule are refused with 409 `driver_cannot_configure`, and the versions store intent only.
- `APPLY_JOB_MAX_HORIZON_DAYS` (30) is how far ahead an apply may be scheduled, `APPLY_SCHEDULER_INTERVAL_SECONDS` (30) how often due jobs are looked for, and `APPLY_JOB_CHECK_RETRY_SECONDS` (600) how long a job whose checks get no answer from acl, auth, or reservations stays `pending` before it ends `skipped` with `could not check in time whether the creator is authorized for this device` or `could not check in time whether the reservation is active`.
- A job ends `skipped` with `creator no longer authorized for this device` when its creator lost the right in the meantime, for example because their reservation ended. The admin role does not count at that check: a job an admin scheduled fires only while that admin is in a group with a `manage` grant on the device or owns an active reservation that holds it, and otherwise ends `skipped` with the same reason. An immediate **Apply** needs neither from an admin. A job made by the AI assistant is tied to its reservation too, and ends `skipped` with `reservation not currently active` once that is over.
- The version marked **Current** is the last one HERD pushed with success. A change made on the device itself does not show there.

## API tokens and webhooks

**Administration > API Tokens** creates and revokes the tokens that automation signs in with, and **Administration > Webhooks** registers endpoints that HERD posts reservation and health events to. [EXTERNAL_API.md](EXTERNAL_API.md) describes both, and the API behind them.

## Secrets (encrypted credential store)

Admins manage named secrets in the secrets service; values are encrypted at rest and a database dump alone never yields plaintext (see `docs/ARCHITECTURE.md`). Administration, then Secrets (`/admin/secrets`) lists, creates, edits, and deletes them and rotates the key; it never shows a value and does not list the secrets a service manages. The routes below are what it calls, except the reveal, which only the API offers.

- `POST /api/secrets/secrets` creates a secret: `{name, type, description, data: {key: value, ...}}`. The response carries metadata only; plaintext is never echoed on create, list, or get.
- `GET /api/secrets/secrets/{id}/value` reveals the plaintext. Non-admin reveal requires a `manage` grant on the secret (`view` sees metadata only, and gets 403 on reveal).
- `PUT /api/secrets/secrets/{id}` replaces the payload (re-encrypted wholesale); `DELETE` removes it, refused with 409 (naming the blockers) while any hypervisor still references the secret: delete or re-point the hypervisor first. The check fails closed with 503 if inventory is unreachable or answers with anything other than a list of hypervisors.
- A secret a service manages on a subscription's behalf (today the signing key of an outbound webhook, named `webhook-signing-key-<subscription id>`) shows `managed_by` in the list and the metadata read. Its reveal answers 409, for an admin and a `manage` holder alike (a reveal without `manage` is refused first, as above), and so do an admin's `PUT` and `DELETE`, which change nothing (anyone else's are 403, as for every secret); deleting the webhook removes its key. `POST /api/secrets/secrets` refuses a name that starts with `webhook-signing-key-` with 422. Administration, then Hypervisors offers only secrets no service manages, and inventory answers 422 for a registration, or an update that changes the secret, endpoint, or type, that would leave a managed secret as the credential.
- `POST /api/secrets/keys/rotate` (admin) introduces a new encryption-key version and re-encrypts every secret. Other secrets replicas pick up the new version without a restart; a rotation that collides with another answers 409 and changed nothing, so retry it (issue #1085).
- `SECRETS_KEK` in `.env` is the key-encryption key; the service refuses to boot without it. See `docs/ENV_VARS.md` for generation and the `SECRETS_KEK_PREVIOUS` rotation flow.

## Routine checks

- **`make logs`** (or container logs) for error spikes.
- **Reservations dashboard**: watch for unusually high `FAILED` rates (symptoms: inventory or internal token trouble).
- **NATS DLQs**: each durable consumer has its own DLQ subject, retained in the `HERD_DLQ` stream: `herd.reservations.dlq.execution`, `herd.reservations.dlq.notifications`, `herd.health.dlq.notifications`, `herd.reservations.dlq.integration`, `herd.health.dlq.integration`, `herd.execution.dlq.reservations`, and `herd.inventory.dlq.reservations`. Any messages there are poisoned events that the respective service couldn't handle. Check every one during incident triage since one can fill up without the others. See [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq).
- **Config page login limits**: from a source address's third consecutive failed config login, that source waits before its next try (1 second, doubling to 60 seconds), and `CONFIG_LOGIN_MAX_ATTEMPTS` failures (default 20) from any sources within `CONFIG_LOGIN_LOCKOUT_SECONDS` (default 300) make every login wait that long. A waiting login is answered 429 with `Retry-After` (the page shows `Too many failed login attempts; try again in N seconds` and holds **Sign in** for that wait), and the config log carries one `config_login_locked` line per wait. A successful login or a config service restart clears the counts. See [OPERATIONS.md](OPERATIONS.md#option-b-use-the-config-ui).
- **Config service state**: if services crash-loop on startup, read the first error line: a refused `AUTH_SECRET_KEY` or `AUTH_ALGORITHM` is named there (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#services-crash-loop-on-startup)), and a saved `config.json` that has become unusable is named by `ConfigFileUnusable` (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-service-exits-at-startup-naming-configjson)). Otherwise `config.json` probably hasn't been written yet. Either populate every required var in `.env` and restart (the config service auto-bootstraps from env on first start) or go through the wrench-icon flow. See [OPERATIONS.md](OPERATIONS.md#config-service-first-run).
- **About page** (Administration, then About): the version, build, and build date of the frontend and of all 12 services. Check it after an upgrade and before filing a bug. A row marked "differs" means that service is running a different version or build from the frontend, which usually means it was not rebuilt: `ai-orchestrator`, `notifications`, `acl`, and `user-profile` have no dev mount and need `docker compose up -d --build <service>` to pick up new code. A build of `dev` means the image was built outside the Makefile (or is dev-mounted) and is never flagged. Status has three states (issue #874): "reachable" (a `GET /version` that answered with a well-formed body), "unreachable" (the service did not answer at all), and "invalid response" (the call got a `200` back but the body did not match the expected shape, e.g. a proxy's HTML error page or a JSON body missing a required field), shown with dashed version/build/build-date cells and no skew badge, since a version comparison against a malformed body would be meaningless. `make version` on the host prints the build string a fresh build would carry. Version comparison tolerates the backend's PEP 440 spelling and the frontend's semver spelling of the same pre-release, including a matching release-candidate number (`0.6.0rc1` and `0.6.0-rc.1` compare equal; `0.6.0rc1` and `0.6.0-rc.2` do not, the rc number matters). Limits worth knowing: the build string identifies the commit an image was built FROM, not the bytes in it, so two images built from different uncommitted trees at the same commit carry the same `-dirty` string and compare as equal; and on a dev-mounted stack the string describes the image while the running code is the working tree. A matching row is strong evidence on a clean, tagged build and weak evidence on a dirty one.
- **Disk usage**: the execution service caches driver packages at `/data/driver-cache/`; size grows with driver churn.

## AI topology generation

The AI feature is opt-in and gated by `ai_is_configured()`:

- For the default `AI_PROVIDER=anthropic`, either `AI_API_KEY` (hosted API) or `AI_BASE_URL` (a local Anthropic-compatible endpoint, e.g. vLLM) being set is enough. For `AI_PROVIDER=openai_compat`, `AI_BASE_URL` must be set. Set the relevant variable(s) in `.env` and run `make up` (`make prod` on a production host), which recreates the containers whose environment changed, or set them in the config UI's AI Integration section and click **Save and Restart**. `make restart` is not enough after a `.env` edit: `docker compose restart` keeps each container's creation-time environment. The frontend checks `GET /api/ai/status` on load: the **Use AI** button of the topology editor works only while the provider is configured, and is otherwise greyed out with the reason on hover, which for an admin names the settings to set.
- Optional `AI_MODEL` (default `claude-sonnet-4-6`) lets you bias for quality (`claude-opus-4-7`) or cost (`claude-haiku-4-5`). On the Claude models Anthropic documents as refusing a forced tool choice (Claude Opus 5.5, Sonnet 5.5, Fable 5.1 and 5.2, Mythos 5.1 and 5.2) the structured AI calls make at least one extra request and may need a higher `AI_MAX_TOKENS`; that fallback follows Anthropic's documentation and is tested against HERD's scripted AI mock, not yet against a live model. See [AI_PROVIDERS.md](AI_PROVIDERS.md#anthropic).
- To turn the feature off cleanly, blank the relevant variable(s) the same way (`make up` or `make prod` after a `.env` edit, **Save and Restart** in the config UI); users will see the button greyed out on reload.
- `/api/ai/status` is unauthenticated by design (no secret content) so the frontend can decide whether to render the button before any user logs in. It returns `{enabled, provider, model, recipe_authoring, admin_assistant, degraded, reason, purpose_classification, generation_window}`, the last one being the window bounds the generate dialog checks.
- What each AI feature sends to the provider, stores, and logs is in its own guide: [AI_GENERATE.md](AI_GENERATE.md#what-is-sent-stored-and-logged), [AI_ASSISTANT.md](AI_ASSISTANT.md#privacy-and-safety), [AI_PURPOSE_CLASSIFICATION.md](AI_PURPOSE_CLASSIFICATION.md#signals), and [AI_RECIPES.md](AI_RECIPES.md#what-is-sent-and-stored); for Create with AI it is in the manual, [What the AI model is sent](https://vendrabuck.github.io/HERD/manual/admin-create-with-ai.html#sent).

See [AI_GENERATE.md](AI_GENERATE.md) for the user-facing flow and [TROUBLESHOOTING.md](TROUBLESHOOTING.md#ai-topology-generation) for failure modes.

## Notifications

Notifications is a pair of durable NATS consumers plus a small REST API; there's no admin UI for it today. What you need to know:

- Two consumers join two streams on startup. `notifications-consumer` on `HERD_RESERVATIONS` (DLQ `herd.reservations.dlq.notifications`) handles reservation lifecycle events, including `reservation.wiring_refused`, which tells an owner once that the wiring of an active reservation was not set up, and `reservation.wiring_unblocked`, which tells them once that it is no longer blocked and HERD is setting it up (both under the "Wiring not set up" toggle on Settings; integration's webhooks cannot subscribe to either). `notifications-health-consumer` on `HERD_HEALTH` (DLQ `herd.health.dlq.notifications`) handles `device.health_transition` events published by the execution-service health-poll scheduler. Distinct durables so a stuck health-event consumer cannot block reservation events.
- Per-user preferences live under `user_preferences.extras.notifications` in the user-profile service. Users manage them at `/settings`; admins don't need to touch prefs directly, but if a user reports silence the fastest check is their Settings page (per-channel toggles + per-event checkboxes; the `device.health_transition` toggle is fleet-wide). In-app is on by default; the outbound channels (email, chat, webhook) default off, so a user hears nothing on a new channel until they opt in.
- The consumer reads prefs via user-profile's internal endpoint and resolves a recipient's email and username via auth's `/internal/users/{id}/contact` endpoint, so `INTERNAL_API_TOKEN` must be identical on the notifications, user-profile, auth, and reservations containers. If you rotate the token, run `make up` (`make prod` on a production host) so that every service that reads it is recreated and none is stuck on the old value.
- NATS absence is non-fatal: the notifications REST API (list, mark-read, preferences) stays up even if JetStream is unreachable, and the consumers reconnect when NATS returns. A notifications service that STARTED while NATS was down keeps retrying the connect in the background, waiting 1 second and then twice as long each time up to 60 seconds, and starts its consumers once NATS answers, with no restart (issue #1350; see the NATS-down section of `docs/OPERATIONS.md`). Reservation and health events produced during the outage are not lost: the reservations and execution services stage them in a transactional outbox (issue #21) and a relay delivers them once NATS is back.
- Iteration 1 of notifications notified only the reservation owner. Iteration 2 (ROADMAP #13) added health-transition fan-out to admins + active reservation holders, deduped, with emit-on-Nth-failure suppression.
- ROADMAP #40 shipped the three outbound dispatchers as peers of the in-app one: `EmailDispatcher` (SMTP), `ChatDispatcher` (Slack-style incoming webhook), and `WebhookDispatcher` (HMAC-signed POST). Channel transport is instance-level config on the notifications service (see [ENV_VARS.md](ENV_VARS.md#notifications-service)); per-user opt-in is the channel toggle. A channel that a user has enabled but whose transport you have not configured is a logged no-op, not an error, so opt-in can precede wiring. A send failure on one channel is logged and isolated: it never blocks the other channels or in-app delivery. Outbound sends are deduped on the stable event id (the payload `event_id`, falling back to the source NATS stream+sequence for pre-outbox events) via the `outbound_deliveries` ledger, so a JetStream redelivery or a relay republish does not resend an email or re-POST a webhook.
- Outbound webhooks are signed with HMAC-SHA256 over the exact request body, sent as `X-HERD-Signature: sha256=<hex>` keyed by `WEBHOOK_SIGNING_SECRET`. A receiver authenticates a payload by recomputing the HMAC over the received bytes.
- ROADMAP #40 also added an upcoming-expiry reminder. The reservations expiration task publishes a `reservation.expiring_soon` event onto `HERD_RESERVATIONS` for each ACTIVE reservation whose `end_time` falls within `EXPIRY_REMINDER_LEAD_SECONDS` of now; notifications consumes it through the existing consumer (no new stream). The reminder fires exactly once per reservation, deduped via the reservation's `expiry_reminder_sent_at` column. Set the lead window to 0 to disable reminders.

## Device health monitoring

Each device template and each device can carry a `poll_interval_seconds` field (minimum 30, NULL means no polling). Device-level value wins; falls back to the template value; both NULL means the device is not polled. Set the template's value in the template editor, and a device's own value in the **Add Device** form when you create it. The device's edit form has no field for it: change it on an existing device with `PUT /api/inventory/devices/{id}` (body `{"poll_interval_seconds": 60}`, or `null` to go back to the template's), or set it with a [bulk import](BULK_IMPORT_EXPORT.md).

The execution service runs an asyncio background scheduler that scans `device_health_status` every `HEALTH_POLL_SCHEDULER_TICK_SECONDS` (default 30) for rows due to poll. Each due device runs the existing `login` / `status` / `logout` driver sequence; the outcome lands in `device_health_status` (HEALTHY, DEGRADED, UNREACHABLE, UNKNOWN) and three rows go into `execution_runs` for audit. The frontend renders the snapshot as a colored badge on the device-detail page.

What admins typically check:

- **A device flipped UNREACHABLE or DEGRADED.** Inspect `GET /api/execution/device-health` (admin-only list endpoint) to see the snapshot. Then look at the most recent `execution_runs` for that device to see which step failed: a failed read of the device or its template, or a login failure, reads UNREACHABLE and means credentials or reachability; a status failure reads DEGRADED and means the login worked but the status check did not. A `status` run that ended `SUCCESS` is a failed status too when its output holds a `reachable` key with a falsy value (the driver answered that the device is not reachable, issue #1694); the badge reads DEGRADED, and any reason the driver gave is in that run's output. Both succeeded with logout failing means the driver's cleanup is buggy but the device is fine; a failed logout does not change the badge.
- **A device should be polled but isn't.** Check that `poll_interval_seconds` is set on either the device or its template, and that it is at least 30: a stored interval below 30 (HERD refuses one on every write, so only a direct database change leaves one) is not polled, the device's health badge stops changing, and execution logs `skipped N of M registry rows` once per refresh; save an interval of 30 or more to poll it again. The resolved value appears in the device-detail response under `resolved_poll_interval_seconds`. The scheduler refreshes its in-memory registry every `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` (default 300), so newly-opted-in devices may take up to five minutes to be picked up, and so may a changed interval: a shortened one then brings the next poll to at most one new interval away, a lengthened one leaves the next poll at the time it has. The health row of a deleted device goes away by itself, at the default settings within about 11 minutes.
- **Notifications fire too often or not at all.** The bad-news event fires only when `consecutive_failures` crosses `HEALTH_POLL_MAX_CONSECUTIVE_FAILURES` (default 3). Below the threshold, polls are silent; past it, the next poll triggers exponential backoff with jitter capped at `HEALTH_POLL_BACKOFF_CAP_SECONDS` (default 3600). Recovery fires on the first successful poll after a failure for which the bad-news event was sent; a failure that ends below the threshold is silent from start to end. If transitions need to be quieter, raise the threshold; if they need to fire sooner, lower it (devices already past the new threshold do NOT re-fire, which is correct dedupe behavior).
- **Silence the publisher entirely.** Set `HEALTH_POLL_NOTIFY_ENABLED=false` in `.env` and run `make up` (`make prod` on a production host), which recreates execution; a restart alone keeps the old value. The scheduler still polls and updates snapshots; only the NATS publish is skipped.

## Backup and restore

See [OPERATIONS.md](OPERATIONS.md#backup-and-restore). In short, preserve:

- The `postgres-data` Docker volume: the one PostgreSQL database, which holds every service's schema.
- The `herd-config` Docker volume (has `config.json` and password hash).
- `driver-storage` volume (or MinIO bucket) for uploaded driver packages.

## Wiring up LDAP / Active Directory

By default HERD authenticates against its own bcrypt-hashed password store. To point the stack at a corporate directory instead:

1. In the config editor (wrench icon), set `AUTH_METHOD=ldap` and fill in the `LDAP` group: server URL (prefer `ldaps://...:636`), service-account bind DN + password, user search base DN, and optionally the filter / attributes / TLS toggle. Full list with an AD-flavored example: [ENV_VARS.md](ENV_VARS.md#ldap--active-directory).
2. Click **Save and Restart** so the auth service picks up the new values. Local registration (`POST /api/auth/register`) now returns 409; new HERD accounts are provisioned lazily on the first successful LDAP bind.
3. Have an admin log in with their directory credentials so their account is created as an LDAP user (`auth_source='ldap'`, no local hash). A superadmin promotes them via `PUT /api/auth/users/{id}/role` if they need `admin`. The route is superadmin-only and refuses `superadmin` with HTTP 400 (see [Promoting and demoting users](#promoting-and-demoting-users)), and in LDAP mode a superadmin session comes only from the paths in the bootstrap note below.
4. Role still lives inside HERD; promote admins by hand as in step 3. `UserGroup` membership can now mirror directory groups: map a directory group to a HERD group at **Admin > LDAP Sync** (`/admin/ldap-sync`), then either trigger a one-off **Sync now** or turn on `LDAP_GROUP_SYNC_ENABLED` for the background interval loop. Unmapped groups still need HERD group membership assigned by hand.

Rolling back: flip `AUTH_METHOD` back to `local` and apply. Pre-existing local accounts resume working; LDAP-sourced rows stay in the table but cannot log in until you switch back to `ldap` (they have no password hash).

Bootstrap gotcha: the seeded `SUPERADMIN_*` account is always `auth_source='local'`, and a local account cannot log in while `AUTH_METHOD=ldap`. LDAP accounts are provisioned as `user` and group sync never changes a role, so in LDAP mode no login yields a superadmin session. Token refresh and API token exchange do not check the auth method, so a superadmin access token can still come from either of these:

- A superadmin API token created before the switch (`POST /api/auth/tokens` with the superadmin as principal and role `superadmin`), exchanged at `POST /api/auth/tokens/exchange`. This is the break-glass path; store the raw token like any other privileged credential, and revoke it with `DELETE /api/auth/tokens/{id}` when it is no longer needed.
- A refresh token from a superadmin login made before the switch. That session survives the switch and keeps renewing until the refresh token expires (`AUTH_REFRESH_TOKEN_EXPIRE_DAYS`) or is revoked by a logout.

Without either, switch `AUTH_METHOD` back to `local` in the config editor, make the role change as the local superadmin, and switch back to `ldap`; LDAP accounts cannot log in while local mode is on.

## Wiring up OpenID Connect single sign-on

HERD can send people to an external identity provider (Keycloak, Entra ID, Okta, Dex, or any OpenID Connect provider) instead of checking passwords itself (ADR 0016). Only one method is active at a time: in single sign-on mode no local or LDAP account signs in with a password, except the break-glass login below.

1. At the provider, register HERD as a confidential client using the authorization-code flow. Register exactly one redirect URI, the address users browse to followed by `/api/auth/oidc/callback` (for example `https://herd.example.com/api/auth/oidc/callback`). HERD sends the client secret with HTTP Basic authentication (`client_secret_basic`), sends PKCE, and asks for the scopes `openid email profile` by default. The ID token must be signed with an asymmetric algorithm (RS, PS, or ES family) and carry the email and username claims you name below.
2. In the config editor (wrench icon), set `AUTH_METHOD=oidc` and fill in the `OIDC` group: the issuer URL (copy the `issuer` value from the provider's `<issuer>/.well-known/openid-configuration` exactly, trailing slash included if it has one), the client id and secret, and the redirect URI from step 1. The other fields have working defaults. Every setting, with its rule: [ENV_VARS.md](ENV_VARS.md#openid-connect-single-sign-on). Do not save yet.
3. Before you save, arrange a way to get a superadmin session in single sign-on mode. Accounts created by single sign-on are `user`, and the seeded `SUPERADMIN_*` account is local, so with the defaults no one can sign in as an admin once auth restarts in this mode; only a session signed in before the switch keeps working, for as long as it keeps refreshing before its refresh token expires. Either set `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true` in the same `OIDC` group (see Break-glass below), or, while the stack is still in local mode, sign in as the superadmin and create a superadmin API token (`POST /api/auth/tokens`, as in the LDAP section's bootstrap note), keeping the raw token safe. If you skipped this step and are locked out, the config page still works, since it has its own password: set `AUTH_METHOD` back to `local` there, Save and Restart, do the superadmin work, then come back to step 3.
4. Click **Save and Restart**. A save that auth would refuse is refused with one message that names every refused setting, joined by semicolons (an issuer that is not https, a redirect URI whose path does not end in `/oidc/callback`, scopes without `openid`, a missing client id or secret); it is shown above the Save buttons until you edit a field or save again, and nothing is written until all of them pass. The page cannot see files in the auth container, so a wrong `OIDC_CA_CERT` path shows only in auth's startup warning, `OIDC settings missing or invalid`.
5. Open the login page: it shows a "Sign in with" button (its text is `OIDC_PROVIDER_NAME`) and no Register link. With break-glass off there is no password form; with break-glass on, the password form sits behind an "Administrator sign-in" toggle under the button, for the superadmin alone. A person's first sign-in creates their HERD account as a `user` with `auth_source='oidc'`; it is refused when its email or username already belongs to an account, since HERD never links by email. Role and group membership stay in HERD: promote admins by hand as in the LDAP section, from the superadmin session step 3 arranged.

Break-glass: the seeded `SUPERADMIN_*` account is local, so in single sign-on mode no one gets a superadmin session by default. Set `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true` (OIDC group) to let `POST /api/auth/login` admit an active local superadmin with the right password and refuse every other account; the login page then shows the password form behind its "Administrator sign-in" toggle, and auth logs a warning at startup and at each such login. Turn it off again once the superadmin work is done. A superadmin API token minted beforehand works too, as in LDAP mode.

Rolling back: set `AUTH_METHOD` back to `local` (or `ldap`) and Save and Restart. Single sign-on accounts have no password, so they cannot sign in until you switch back. Before changing `OIDC_ISSUER` on a live deployment, read "Changing the OIDC issuer" in [OPERATIONS.md](OPERATIONS.md): every linked account is keyed by that exact string.

Saved values outrank `.env`: once you save the config page, a later `.env` change to an `OIDC_*` setting takes effect only for a setting saved blank.

## Things you cannot do from the admin UI today

- Password reset for a locked-out user. No route sets a local account's password or deletes an account, so it takes a change in the auth database.
- Deactivate or reactivate an account. Admins do it with `POST /api/auth/users/{id}/deactivate` and `POST /api/auth/users/{id}/activate`; your own account and the superadmin's cannot be deactivated.
- Schema migration from the UI. None is needed: since issue #1349 each service upgrades its own schema when it starts on a new release (`make prod`); see [OPERATIONS.md](OPERATIONS.md#upgrade-path).
- Cert rotation from the UI. Run `make certs CERT_FORCE=1` (or replace the two files under `infra/traefik/certs/`) and recreate Traefik; see [OPERATIONS.md](OPERATIONS.md#tls-certificate-rotation).
- Inspect or replay NATS DLQ from the UI. Use the `nats` CLI (see [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq)).
- Settle a failed wiring row that an ended reservation still holds and HERD drives no more. It is an admin API call, made after checking the switch; see [OPERATIONS.md](OPERATIONS.md#settling-a-wiring-row-by-hand).
