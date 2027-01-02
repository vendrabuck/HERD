# Load Testing

HERD's load tests drive the HTTP API with [Locust](https://locust.io/), a Python load-generation framework. A single locustfile spawns multiple virtual user classes, each logging in and exercising a different slice of the product.

## What the tests do

The locustfile lives at `tests/load/locustfile.py`. It defines one abstract base class and twelve concrete user classes in the default mix (plus the opt-in `OidcLoginUser`, which runs only in the OIDC-mode stack phase, `SlowDriverCaller`, which runs only under `make test-load-slow-drivers`, `DevicePlanner`, which runs only under `make test-load-device-plans`, `AssistantCrowd`, which runs only under `make test-load-assistant-turns`, and `ImportRehearser`, which runs only under `make test-load-import-rehearsals`):

### `HerdUser` (base)

Shared behavior for every virtual user:

- Logs in against `/api/auth/login` during `on_start`, stashes the access token, and attaches it as a Bearer header.
- Provides `_auth_get`, `_auth_post`, `_auth_put`, `_auth_delete`, and `_auth_patch` helpers that inject the token and disable TLS verification (the stack uses a self-signed chain behind Traefik).
- Marked `abstract = True`, so Locust does not spawn it directly.

### `ReservationUser` (weight 3)

Exercises the reservation flow as an admin.

- `on_start`: logs in, caches IDs of devices that are `AVAILABLE` and `exclusive=True`, the IDs of every listed device (at most 200), and the ids of up to 50 reservations from one `GET /api/reservations/?all=true` (row `/api/reservations/ [all, start]`), and the distinct topology ids of those rows.
- Tasks:
  - `list_reservations` (weight 3): `GET /api/reservations/`
  - `read_topology_names_of_a_page` (weight 3): `GET /api/cabling/topologies` with one `id` per cached topology id, the read the Reservations list makes for its Topology column (issue #2140; row `/api/cabling/topologies [ids of a page]`, unbudgeted); it sends nothing when the start's page held no topology
  - `query_calendar` (weight 2): `GET /api/reservations/calendar` with a 24-hour window
  - `check_availability` (weight 2, issue #1939): `POST /api/reservations/availability` for every listed device over the coming week
  - `read_activity` (weight 1): `GET /api/reservations/{id}/activity` for one of the cached reservations (issue #1944; row `/api/reservations/[id]/activity`, unbudgeted)
  - `list_a_page_of_500_with_activity` (weight 1): `GET /api/reservations/?all=true&limit=500`, whose activity figures are one ledger read for the page (issue #1946; row `/api/reservations/ [all, 500]`, unbudgeted)
  - `read_a_year_of_utilization` (weight 1): `GET /api/reservations/reports/utilization` over the last 365 days, whose activity section is one ledger read for the window (issue #1946; row `/api/reservations/reports/utilization [year]`, unbudgeted)
  - `create_and_release` (weight 1): `POST /api/reservations/` then `PUT /api/reservations/{id}/release`
  - `create_and_release_several` (weight 1): the same with three devices (row `/api/reservations/ [create several]`)
- A task that books finishes when locust stops the user in the middle of it (`finish_when_stopped`), so its reservation is released. When a request gets no answer, the task is cut off 10 seconds after the stop (`STOP_WAIT_SECONDS`) with an error in the log and has 10 more to release, so the run still ends, and a booking whose release cannot be sent in that time ends by itself after its window.
- Think time: 1 to 3 seconds between tasks.

### `ReservationEditor` (exactly one user)

Edits reservations as an admin (issue #2230): without it no request of the run changed one.

- `on_start`: signs in and reads 500 devices once. It books from the free, exclusive, physical ones past the first hundred, since `ReservationUser` books from the list's first page; with fewer than four of those it takes them from the whole list. It never takes a `DeviceConfigUser`'s device, whose `on_stop` cancels a reservation that holds it.
- Task: books three devices (row `/api/reservations/ [create several]`), makes four rounds of edits with 0.4 seconds after each, and releases the booking. A round is one swap of a device for another (`PATCH /api/reservations/{id}`, row `/api/reservations/[id] [edit devices]`), one move of the end time by a minute (row `/api/reservations/[id] [edit end time]`), and one `GET /api/reservations/`, the list the page reads again after a save. Every swap does the same work: the checks, the device locks, the commit, one hold and one release in inventory, and two calls to cabling: the number of the new device set before the commit, and a prune after it, which finds no fork because the booking has no topology.
- An edit must answer 200 with the reservation as edited. A refusal because another user holds the device is no failure and is recorded as `/api/reservations/[id] [edit refused]`, apart from the edits, since a refusal is quicker than an edit and would pull their p95 down. The route answers it in two ways: 409 `Time conflict: devices ...` for a booking in the window, and 400 `The following devices are not available: ...` for a device that is held now (RES-PATCH-9). Any other answer, another 409 or 400 included, is a recorded failure and the run exits 1.
- It releases the booking on every way out: after an exception, and when locust stops the user in the middle, where it ends after the round it is in. A killed locust process cannot, nor can a task whose release gets no answer in time (`finish_when_stopped`, above); such a booking ends by itself, 5 to 9 minutes after its create. `tests/unit/test_load_reservation_edits.py` runs each way out on real locust objects against a stub.
- It is one user on one loop, not a task of `ReservationUser`, so that the number of edits is about the same in every run: 52 to 60 of each kind in the one-minute runs of issue #2230, where 21 are needed ("p95 latency budgets").
- Think time: 1 to 2 seconds.

### `InventoryBrowser` (weight 5)

Simulates read-heavy inventory and topology-list browsing.

- `on_start`: logs in as admin, caches the device IDs of the list's first page and the ids of the driver packages the default seed uploads.
- Tasks:
  - `list_devices` (weight 5): `GET /api/inventory/devices`
  - `get_device_detail` (weight 4): `GET /api/inventory/devices/{id}`
  - `list_templates` (weight 2): `GET /api/inventory/templates`
  - `download_driver` (weight 1): `GET /api/inventory/drivers/{id}/download` for one of those packages
  - `list_topologies` (weight 4): `GET /api/cabling/topologies?limit=50` (the Topologies page's default view)
  - `search_topologies` (weight 1): `GET /api/cabling/topologies` with a random `search`, `owner`, `sort_by`, and `sort_dir` (issue #958)
- Think time: 1 to 2 seconds.

### `ACLChecker` (weight 2)

Hits the permission-check endpoints as a non-admin user.

- `on_start`: logs in with `SEED_USER_EMAIL` / `SEED_USER_PASSWORD`, pulls its own user id from `/api/auth/me`, then caches the first four device ids.
- Tasks:
  - `batch_check` (weight 7): `POST /api/acl/check/batch` for all cached devices
  - `read_device_names` (weight 2): `POST /api/inventory/devices/batch` for all cached devices, the one batch read a regular user's reservation screen sends for the names its device list lacks (issue #2141; row `/api/inventory/devices/batch [names a page lacks]`, unbudgeted)
  - `read_device_cables` (weight 2): `GET /api/cabling/connections?device_id=` for one cached device, what the device page, an expanded Inventory row, and a reservation's Inventory tab each send once: cabling resolves the regular user's visibility and reads the names at the cables' ends from inventory in one batch (issue #2154, TOPO-CONN-15; row `/api/cabling/connections [one device's cables]`, unbudgeted)
  - `single_check` (weight 2): `POST /api/acl/check` for one device
- Think time: 1 to 3 seconds.

### `BulkExporter` (weight 1)

Exercises the bulk export/import surface as an admin.

- Tasks:
  - `export_devices_json` (weight 3): `GET /api/inventory/devices/export?format=json`
  - `export_devices_csv` (weight 2): `GET /api/inventory/devices/export?format=csv`
  - `export_templates_json` (weight 2): `GET /api/inventory/templates/export?format=json`
  - `export_topologies_json` (weight 2): `GET /api/cabling/topologies/export?format=json`
  - `dry_run_device_import` (weight 1): `POST /api/inventory/devices/import` with `dry_run=true`

### `RoutedTopologyValidator` (weight 1)

Exercises the Layer 3 routing-intent validate pass (ADR 0014, issue #34 phase 3) as
an admin.

- `on_start`: looks for an existing Layer 3 Switch device among the seeded device
  pool; if found, creates one small persistent topology wiring a DUT to it with one
  `data.l3` route. If no Layer 3 Switch device is seeded (a stack without
  `SEED_FRR=1`), the class is a safe no-op: it deliberately never creates its own
  driver, template, or device.
- Tasks:
  - `validate_routed_topology` (the class's only task): `POST
    /api/cabling/topologies/{id}/validate` against the persistent topology. The
    route need not resolve `valid: true` to be useful load; an unconfigured or
    unattached switch still exercises the same inventory batch-fetch and per-route
    judgement path, just landing a different `invalid_routes` reason.
- `on_stop`: deletes the topology it created, if any.
- Think time: 2 to 5 seconds.

### `NotificationUser` (weight 2)

Simulates a user polling and tuning notifications.

- Tasks:
  - `unread_count` (weight 8): `GET /api/notifications/notifications/unread-count`
  - `list_notifications` (weight 3): `GET /api/notifications/notifications`
  - `update_preferences` (weight 1): `PUT /api/notifications/notifications/preferences`, turning the email channel on and off
  - `update_profile` (weight 1): `GET /api/auth/me`, then `PATCH /api/auth/me/profile`, alternating between two names
- `on_start` signs in as the regular user (`SEED_USER_EMAIL`) and notes the account's name; `on_stop` puts it back.
- Think time: 1 to 3 seconds.

### `BulkConnectionAdmin` (weight 1)

Exercises `POST /connections/bulk`, the admin-only bulk cable-create path.

- `on_start`: logs in as admin, caches up to 50 device ids.
- Tasks:
  - `bulk_create_and_cleanup` (the class's only task): posts a small batch (2 to
    5 pairs) built from the cached device ids, then deletes every row the
    batch actually created so the stack's connection count stays flat across
    a run. A rejected row (the self-loop guard, or a 503 batch-wide abort if
    inventory's device-group check is momentarily unreachable) is a
    legitimate outcome under concurrency, not a load-test failure.
- Think time: 2 to 5 seconds.

### `DeviceConfigUser` (weight 1)

Exercises the device-configuration paths (issue #1100) on one device of its own.

- `on_start`: logs in as admin and walks the device templates whose connection
  type is `Management` in the order the template list answers (newest first). For
  each it reads the driver's config schema through inventory's proxy and keeps the
  first whose `source` is `registry`: the version bodies use the registry's
  vocabulary, and a driver that publishes its own schema (frr_mgmt accepts only
  `commands`) would refuse every create. It creates one `load-cfg-<hex>` device from
  that template, filling the template's required fields with inert placeholders (an
  `ip` field gets the documentation address `192.0.2.10`). With no such template,
  nothing is created and every task does nothing. A refused device create is a
  recorded locust failure (the run exits 1), and every task then does nothing.
- `on_stop`: deletes the device, which removes every config version it wrote. The
  device is `AVAILABLE`, so a `ReservationUser` can book it: a delete refused with
  409 `device_in_use` cancels the reservations the answer lists and tries once
  more; a delete that still fails is a recorded failure and a logged warning naming
  the device. A run killed before `on_stop` leaves the device behind; delete it by
  name.
- Tasks:
  - `list_versions` (weight 4): `GET /api/inventory/devices/{id}/config-versions`
  - `create_version` (weight 2): `POST` a new version with the registry's
    `Management` vocabulary (`hostname`, `vlan`), validated on every create
  - `read_version` (weight 2): `GET` one version this user wrote
  - `diff_versions` (weight 1): `GET .../config-versions/diff` of the two newest
  - `read_config_schema` (weight 2): `GET /api/inventory/drivers/{id}/config-schema`
  - `list_apply_jobs` (weight 2): `GET /api/inventory/devices/{id}/apply-jobs`
- It never applies or schedules: a push would reach execution and a driver.
  Seeded devices are never written to.
- Think time: 1 to 3 seconds.

### `LoginLimitProbe` (exactly one user)

Shows auth's per-source password-attempt limit (IAM-LOGIN-7) under load.

- Every user signs in from this host, which auth counts as one source address (60 attempts at once by default, refilling one a second), so `_login` treats a 429 as the limit working: it records it as `/api/auth/login [429 attempt limit]`, waits the `Retry-After`, and tries again.
- `on_start`: waits 15 seconds so every other user has signed in.
- Task: sends wrong-password logins for an unknown account until auth answers 429, then keeps going for 5 seconds. Every answer must be the 401 a judged attempt gets or a 429 with a whole-second `Retry-After`; any other answer, a 503 from the hashing pool included, is a recorded failure and the run exits 1.
- It empties this host's allowance, so a suite started right after `make test-load` may meet a 429 until it refills (about a minute with the defaults). See `tests/load/README.md`.

### `OversizedBodySender` (exactly one user)

Shows the request body limit (OPS-VALID-9, issue #1466) under load.

- It never signs in, so it costs none of this host's login allowance, and every request it sends has no credentials.
- Task: sends a body of `MAX_REQUEST_BODY_BYTES` + 1 bytes (read from the environment or the repo-root `.env`, 262144 by default since issue #1484) that is not JSON to one route of every service in turn, the first round with a `Content-Length` and the next chunked, and so on. None of them is a route that takes a larger body. The routes: `POST /api/acl/grants`, `POST /api/ai/templates/suggest-identity`, `POST /api/auth/groups`, `POST /api/cabling/topologies`, `PUT /api/config/settings`, `POST /api/execution/device-check`, `POST /api/inventory/devices`, `PUT /api/notifications/notifications/preferences`, `PATCH /api/reservations/<a zero id>`, `POST /api/secrets/secrets`, `PUT /api/user-profile/preferences`, `POST /api/v1/webhooks`.
- Every answer must be 413 with the one `body_too_large` item naming the limit; a 401 (authentication ran first), a 422 (the body was parsed), a 5xx, or any other answer is a recorded failure and the run exits 1. Its requests are named `<path> [413 over the body limit]` and `<path> [413 over the body limit, chunked]`, apart from everyone else's.
- What to compare: the other users' p95 and p99 in the same report against a run that names the other classes on the command line and leaves this one out. A refusal costs a service at most the limit's worth of reading and never a parse, so the other rows should not move.
- Think time: 1 to 2 seconds.

### `LargeCanvasSaver` (exactly one user)

Shows a large-JSON route (OPS-VALID-10, issue #1484) taking a body over the default limit beside `OversizedBodySender`.

- `on_start`: signs in as the seeded admin and creates one topology; `on_stop` deletes it.
- Task: saves one canvas of `MAX_REQUEST_BODY_BYTES` plus a quarter of the 4 MiB large-JSON allowance (1310720 bytes at the defaults: network element nodes with descriptive text) to `PUT /api/cabling/topologies/{id}`, named `/api/cabling/topologies/[id] [large canvas save]`. Each save names the revision the last answer gave (`expected_revision`, issue #1813), written into a fixed-width field so the body keeps its size; this user is the topology's only writer. Every answer must be 200; a 413 means the route lost its mark, and it or any other answer is a recorded failure and the run exits 1. A 409 `topology_changed` (a save cabling stored whose answer was lost) is a recorded failure too, and the next save names its `current_revision`, so one lost answer fails one request rather than every later one. The canvas is the same on every save, so only the first writes a version row.
- What to compare: its p95 and p99 against a run that leaves `OversizedBodySender` out, to see what the refusals cost a legitimate large save.
- Think time: 2 to 4 seconds.

### Class weighting

Locust picks which class to spawn using the `weight` attribute. With the defaults (`ReservationUser` 3, `InventoryBrowser` 5, `BulkExporter` 1, `RoutedTopologyValidator` 1, `NotificationUser` 2, `ACLChecker` 2, `BulkConnectionAdmin` 1, `DeviceConfigUser` 1; total 16), out of every 16 virtual users you get roughly 3 reservation users, 5 inventory browsers, 1 bulk exporter, 1 routed-topology validator, 2 notification users, 2 ACL checkers, 1 bulk-connection admin, and 1 device-config user. `LoginLimitProbe`, `OversizedBodySender`, `LargeCanvasSaver`, and `ReservationEditor` have no weight: each is always exactly one user, so the default 20 users are those four and one round of the 16. Increase `-u` to scale the eight weighted classes proportionally.

## Prerequisites

- A running HERD stack (`make up`), reachable via HTTPS.
- Seeded data so the user classes have devices and users to exercise. The repo ships the `seedtools` package, run via `make seed` (`python -m seedtools full`), which creates admin and regular users, templates, devices, switches, cabling, groups, and demo topologies. It resolves its login from `SEED_EMAIL`/`SEED_PASSWORD`, then `SUPERADMIN_EMAIL`/`SUPERADMIN_PASSWORD`, then a generic `admin@example.com` default.
- `locust` installed; it ships as a dev dependency in the workspace, so `make install` (or `uv sync --all-extras`) pulls it in.

The admin credentials default to `SEED_EMAIL=admin@example.com` / `SEED_PASSWORD=<your-admin-password>`; the regular user defaults to `SEED_USER_EMAIL=user1@herd.dev` / `SEED_USER_PASSWORD=<your-user-password>`. Override via environment to match your seed. Each admin value falls back to `SUPERADMIN_EMAIL` or `SUPERADMIN_PASSWORD` when its `SEED_*` variable is unset, and the locustfile loads the repo-root `.env` for any variable the environment lacks. If the regular user does not exist, `ACLChecker` and `NotificationUser` get 401s; either seed that account or take both classes out of the run by setting their weight to 0.

## Running

### Headless (CI-friendly)

```bash
make test-load
```

Equivalent to:

```bash
cd tests/load && uv run locust -f locustfile.py \
  --host https://localhost \
  --headless -u 20 -r 5 --run-time 1m \
  --csv "$HERD_LOAD_RESULTS_DIR/load" --p95-budgets p95_budgets.json
```

where the host is the Makefile's `LOAD_HOST`: `HERD_BASE_URL` with a trailing `/api` dropped (the locustfile's paths start with `/api`), and `HERD_BASE_URL` defaults to `https://<gateway host>/api`, the address `HERD_GATEWAY_BIND` gives (`make gateway-url`; `localhost` when unset).

- `-u 20`: total virtual users
- `-r 5`: spawn rate (users per second)
- `--run-time 1m`: test duration
- `--csv`: where locust writes its stats files (see "Where the stats are kept")
- `--p95-budgets`: the budget table the run is judged against (see "p95 latency budgets")

### Interactive web UI

```bash
make test-load-ui
```

Opens Locust's web console at `http://localhost:8089`. Set users, spawn rate, and host in the browser, then start and stop runs interactively. Useful for exploratory runs and for watching the live charts.

### Slow driver calls

```bash
make test-load-slow-drivers
```

A run of its own (issue #2386), in no gate and not in the default mix: `SlowDriverCaller` creates a driver whose `status` takes two seconds, a template, and a device, sends 30 `status` calls at once (row `/api/execution/execute [slow driver call]`), more than execution's pool has connections, and lists runs until all have answered (row `/api/execution/runs [beside slow driver calls]`). The run fails when a call does not end `SUCCESS`, or when the p95 of that list is over 1000 ms: a list that waited for a connection would take as long as a call. These rows have no budget in `p95_budgets.json`. Its stats go to `slow_drivers_stats.csv` beside the others. The class is abstract unless `HERD_LOAD_SLOW_DRIVERS=1`, which the target sets.

### Device plans

```bash
make test-load-device-plans
```

A run of its own (issues #2592, #2608, and #2622), in no gate and not in the default mix; it needs a stack on the AI mock with the administrators' assistant on, and takes eleven minutes. `DevicePlanner` creates a driver and a template, makes 100 plans of 500 devices each from tables (about three and a half minutes; nobody confirms them, so the service deletes them after a day) and reads the page of the list that holds them (row `/api/ai/admin/plans [100 plans of 500 devices]`). Then it repeats: 30 drafts at once whose model answers after three seconds (row `/api/ai/admin/plans [slow draft]`), more than ai-orchestrator's pool has connections, with quota reads beside them; a plan of 50 devices, drafted and confirmed, with device lists beside the confirm; a table of 500 devices with a mapping of its own, drafted (row `/api/ai/admin/plans/table [500 devices]`) and confirmed, with device lists beside both; the deletion of those devices; and a new template of 60 fields, planned (row `/api/ai/admin/plans/template [60 fields]`), confirmed with device lists beside it (row `/api/ai/admin/plans/[id]/confirm [a template]`), and deleted; and the two kinds of devices once more, each on such a template that the same plan creates: 50 from a text (row `/api/ai/admin/plans/[id]/devices [50 devices]`) and 500 from a table (row `/api/ai/admin/plans/table [500 devices on a planned template]`), confirmed in one confirm of two steps (rows `/api/ai/admin/plans/[id]/confirm [a template and 50 devices]` and `[a template and 500 devices]`), with device lists beside them, and deleted; and a table of 500 on such a template once more, its devices shared out to five new device groups (row `/api/ai/admin/plans/[id]/groups [5 groups of 500 devices]`), all three parts confirmed at once (row `/api/ai/admin/plans/[id]/confirm [a template, 500 devices, and 5 groups]`) and deleted. One round takes about a minute and a half, so an eleven-minute run judges each of these rows by about five requests, and its p95 is the slowest of them. The run fails when a draft, a plan, or a confirm does not end as it should, or when a p95 is over its limit: 1000 ms for `/api/ai/quota [beside slow drafts]` (a read that waited for a connection would take as long as a draft), 5000 ms for `/api/ai/admin/plans/[id]/confirm [50 devices]`, 1000 ms for `/api/inventory/devices [beside a plan confirm]`, 30000 ms for the draft of the table and for its confirm (`/api/ai/admin/plans/[id]/confirm [500 devices]`), 1000 ms for `/api/inventory/devices [beside a table of 500]` and for the list of 100 plans, 300 ms for the plan of the template and for its confirm, and, for devices on a template the plan creates, 2500 ms for the confirm with 50, 13000 ms for the draft of the table, and 18000 ms for the confirm with 500; for the groups, 9500 ms for the plan that names them and 20000 ms for the confirm of all three parts. On a 32-core host, with other work beside it, the draft took about 2.1 seconds, the confirm about 5.2, and the list 6 ms (2026-12-31); the plan of a template took 47 ms and its confirm, the read of the template among it, 69 ms (2027-01-01); the confirm of a template and 50 devices took 0.5 seconds, the draft of 500 on a planned template 2.6, and the confirm of both 3.5 (2027-01-02); the plan of five groups took 2.3 seconds, and the confirm of a template, 500 devices, and five groups 4.9 (2027-01-02). These rows have no budget in `p95_budgets.json`. Its stats go to `device_plans_stats.csv` beside the others. The class is abstract unless `HERD_LOAD_DEVICE_PLANS=1`, which the target sets.

### Assistant turns

```bash
make test-load-assistant-turns
```

A run of its own (issue #2557), in no gate and not in the default mix; it needs a seeded stack on the AI mock. `AssistantCrowd` registers ten persons as administrators (or finds them from an earlier run) and books one device for each, one hour after the other. Then it repeats: three questions of each person at once, thirty in all, whose answer takes five seconds (row `/api/ai/reservations/[id]/assistant [slow answer]`), more than ai-orchestrator's pool has connections, with quota reads beside them. The first round starts the conversations, and each round after it continues them. The run fails when a question is not answered, or when the slowest `/api/ai/quota [beside slow turns]` takes over 2500 ms: a read that waited for a connection would take as long as an answer. (Not the p95: the reads come one after the other, so a read that waits keeps the next from being sent, and few of them are slow.) These rows have no budget in `p95_budgets.json`. Its stats go to `assistant_turns_stats.csv` beside the others. The bookings are cancelled at the end; the ten accounts stay. The class is abstract unless `HERD_LOAD_ASSISTANT_TURNS=1`, which the target sets.

### Import rehearsals

```bash
make test-load-import-rehearsals
```

A run of its own (issue #2610), in no gate and not in the default mix. Two `ImportRehearser` users each create a driver, then repeat: one rehearsal of a new template and 50 devices on it (row `/api/inventory/import/rehearsal [50 devices]`; both users rehearse the same names, each time in another order, and wait for each other's turn, #2600), with device lists beside it, and a read that none of the devices is stored. The run fails when a rehearsal does not report `create` for every row, when a device was stored, or when a p95 is over its limit: 1200 ms for the rehearsal (420 ms and 570 ms in two runs on a 32-core host, the wait for the other user's turn included), and 1000 ms for `/api/inventory/devices [beside a rehearsal]`. These rows have no budget in `p95_budgets.json`. Its stats go to `import_rehearsals_stats.csv` beside the others. The class is abstract unless `HERD_LOAD_IMPORT_REHEARSALS=1`, which the target sets.

### Custom parameters

```bash
cd tests/load
uv run locust -f locustfile.py \
  --host https://my-stack.example.com \
  --headless \
  -u 50 \
  -r 10 \
  --run-time 5m
```

### Targeting a non-default host

Set `HERD_BASE_URL` to point the Makefile targets at a different stack (with or without the `/api` suffix):

```bash
HERD_BASE_URL=https://localhost make test-load
```

For an extra stack started with `make stack-up`, pass its two variables instead: `make test-load STACK=<project> STACK_PORT_BASE=<base>`. The run then takes the stack's own address, and its stats go to a directory named after the stack. A run whose `--host` belongs to one stack while another address in the environment (`NATS_URL_HOST`, `SELENIUM_HUB`) names a different one stops before a user starts and says which variables disagree (`tests/_stack_aim.py`).

## Reading the output

Locust prints per-endpoint stats and a final percentile table. The columns that matter most:

- `# reqs` and `# fails`: total count and failure rate per endpoint; aim for under 1% failures under normal load.
- `Avg`, `Med`, `Max`: response-time stats in milliseconds.
- `req/s`: realized throughput.
- Percentile table (`50%`, `95%`, `99%`): use p95/p99 as the SLO signal; averages hide tail latency.

An "Error report" at the bottom lists exception messages for any failed requests.

## p95 latency budgets

Since issue #1305 `make test-load` fails not only on a request error but also on a
slow endpoint. When locust quits, the locustfile's `quitting` listener judges every
row of `tests/load/p95_budgets.json` (a row is `METHOD name`, as locust's tables
print it) against the p95 locust kept for the whole run, or against the median when the
run has only 5 to 20 requests of the row. Both are the numbers its percentile table
prints and its CSV holds:

- a budgeted row with 21 or more requests whose p95 is above its budget fails the run
  with `p95 over budget: <row>: p95 <N> ms, budget <B> ms (<n> requests)`; a p95 equal
  to the budget passes;
- a budgeted row with 5 to 20 requests whose median is above its budget fails the run with
  `median over budget: <row>: median <N> ms, budget <B> ms (<n> requests, 21 needed for a
  p95)`; a median equal to the budget passes. Locust's median of an even count is the
  slower of the two in the middle, so the row fails once at least half of its requests are
  over the budget (3 of 5, 10 of 20), and one or two slow requests never fail it. A locust
  user waits for each answer, so a slow request is sent less often and can make its own row
  thin: on a stack, 3 seconds added to the unread count took it from 34 requests to 19;
- any other budgeted row with 1 to 20 requests is not judged, since its "p95" is the
  slowest single request (issue #2304): it passes at any p95 and is logged as `p95 not
  judged: <row>: <n> requests, 21 needed`;
- a budgeted row that recorded no requests fails the run with `p95 budget row
  recorded no requests: <row>`, so a renamed or dropped task cannot pass unnoticed;
- a row the table does not know (a new task, such as one another pull request adds,
  or a renamed request), or lists under `waiting_for_runs`, passes, and is logged as
  `p95 no budget: <row>: p95 <N> ms over <n> requests; not judged: ...`, which says how
  many of the five green runs it needs the table holds and how many are missing;
- a row the table lists under `too_few_requests` passes and is only listed in the
  verdict file.

The listener logs one summary line,
`p95 budgets: <n> budgeted, <n> within, <n> over, <n> without requests; <n> not judged
(under 21 requests); <n> rows with no budget`,
which the `make everything-withsummary` summary shows after the load figures. A row that
fails on its median counts as over. The listener also writes every row with its requests,
p95, and budget to `load_p95_budgets.txt` beside the CSV files. It only ever sets locust's
exit code to 1, never to 0, so request errors fail the run exactly as before. Only a run
given `--p95-budgets` is judged: the OIDC sign-in load, `make test-load-ui`, and a
hand-run locust are not.

### How the table is derived

`tests/load/p95_budgets.py` derives it, never by hand, from every green nightly on
main that carries the `nightly-load-stats` artifact, as the owner decided on
2026-12-08 (issue #1739). A run counts only when `gh` reports it as a run of the
`Nightly` workflow on `main` whose conclusion is `success`, whether the schedule or a
dispatch started it: a red, cancelled, or unfinished run, or a run on another branch,
is never counted, even when it uploaded the artifact. A run's conclusion is its latest
attempt's, so a run on attempt 2 or later counts only when its artifact was created
after that attempt started. The runs' stats are kept in the store,
`tests/unit/fixtures/load_p95/`: each run's `load_stats.csv` as `<run id>.csv`, byte
for byte as the artifact holds it (locust writes CRLF line ends, and `.gitattributes`
keeps git from changing them), and `runs.json` with each run's id, creation and start
times, commit, branch, workflow, conclusion, event, and attempt, the repository, the
artifact's id, digest, and creation time as GitHub's artifact listing gave them, and
`csv_sha256`, the SHA-256 of the CSV computed when it was fetched. GitHub's digest is
of the zip it serves, not of the CSV inside, so it names which artifact was read and
lets anyone compare while the artifact is live; `csv_sha256` is checked every time
the store is read, so a stored CSV edited after the fetch fails the unit tests.
Neither proves that the fetch read the right file. The table lists every run it was
derived from, with the time it was created and its commit, and every budgeted row's
p95 in each run.

A row is judged from its own runs (the owner's decision of 2026-12-23, issue #2230) that
recorded enough requests of it (issue #2304). A stored run says one of three things about
a row, by its count of the row's requests:

- 21 or more: a full run. Only full runs give a row its p95 values and its budget.
- 1 to 20: a thin run, which says nothing about the row's p95. Locust's p95 of 20
  requests or fewer is the slowest single request (its percentile walks down from the
  top and stops at the first request), so it is one request's time, not a percentile.
  From 21 to 40 requests it is the second slowest, which is where eight of the twelve
  budgeted rows sit in most runs, so the 21-request minimum is a floor on what the number
  means, not a promise that it is a stable percentile. The table names the thin runs of a
  budgeted or waiting row under `thin_runs`.
- 0: the run did not record the row. Before the row's first recorded run that says
  nothing, since its request was not written yet. After it, see "A row that stops being
  recorded" below.

For each row any stored run recorded, except the retired ones ("Refreshing the data"
below), the first of these that holds:

- a row whose budget is given up on purpose (`BUDGETS_GIVEN_UP`, below), or that has no
  full run, is not budgeted (`too_few_requests`);
- a row with one to four full runs is not budgeted yet (`waiting_for_runs`, with
  `runs_needed`);
- any other row has the budget max(ceil(1.5 x the worst p95 of its full runs), 250 ms),
  rounded up to a whole ms and then up to the recording step locust uses at that size
  (below).

A row that stops being recorded. A stored run later than a row's first one that did not
record it counts as 0 requests for it. It gives the row no p95, and it does not take the
budget away: the table keeps the budget, names such runs under `missed_runs`, and so
every run without the row fails with `recorded no requests`, whether the row is gone from
the newest run, from several, or came back meanwhile. A count of 0 and a count of 1 to 20
are kept apart because they mean different things. 1 to 20 is chance: the task sends the
row too rarely. A row that sends 21 or more in a run has a count of 0 by chance about
once in 10^9 runs (e^-21, taking its count as Poisson), so a 0 is a request that was
renamed, dropped, or never ran.

A row that stays thin. In a run in which its row is thin a budget judges no p95, only a
median, so a budgeted row whose newest five runs are all thin (`THIN_RUNS_LIMIT`) fails
the unit test on the table, and the refresh prints it as `STAYS THIN`. Only the runs that
recorded the row count: a run without it neither ends the thin runs in a row nor adds to
them. Then a person either raises the weight of the row's task or gives the budget up.
Stored runs do not change, so in both cases the row goes into `BUDGETS_GIVEN_UP` in
`tests/load/p95_budgets.py` with the reason, unless a run stored since is full, and the
table is derived again (`--offline` is enough). The table then lists the row under
`too_few_requests` with that reason. After a weight was raised, prefer to store one green
nightly first: one full run ends the thin runs in a row, and the budget stays. Once the
row's newest five runs are all full, the unit tests ask for the entry to be removed, and
the budget is back, from all the row's full runs. A row that never had five thin runs in a
row since its last five full ones did not stay thin, and an entry that names it fails, so
a budget cannot be given up for one thin run. They also fail on an entry whose row the
locustfile does not send, that has fewer than five full runs (it has no budget to give
up), that is retired too, or that has no reason.

What the rule does not do:

- A run in which a budgeted row is thin passes that row at any p95 while its median is
  within the budget, and with 1 to 4 requests at any median; the log and the summary line
  say how many were not judged. So a budgeted row needs a count well above 21, not just
  above it: the weights of `list_topologies`, `get_device_detail`, `batch_check`, and
  `unread_count` carry their rows, and `ReservationEditor`'s list reads carry
  `GET /api/reservations/`.
- The thin runs in a row are counted in the store, so nothing is said about them before a
  refresh has stored the nightlies. A red nightly is never stored and is not counted.
- A row that never had five full runs has no budget to give up, so no test fails on its
  thin runs; the table lists it under `too_few_requests` or `waiting_for_runs`.
- A row with no budget that stops being recorded fails no run. The unit tests see it
  when the locustfile no longer sends it.
- A nightly counts only once a refresh has stored it: until then a new row is reported as
  needing all five runs, however many nightlies recorded it.
- A row's first run is read from the store alone, so one whose earlier runs were never
  stored (red, or their artifact expired) starts at the first stored one.

What leaving thin runs out does, on the 54 green nightlies of 2026-12-06 to 2026-12-23
with a live artifact (the 15 of the store and 39 after them, which the store does not hold
yet): 17 rows have a budget instead of 5. With each nightly judged by a table derived from
the ones before it, 6 of 656 judgements fail when thin runs are judged on their p95, none
of 481 when they are not judged at all, and none of 656 when they are judged on their
median from 5 requests up, where the closest median is 0.48 of its budget. The table below
passes every one of the 39 later nightlies; 105 of its 468 judgements there are
`p95 not judged`.

Why 1.5 times the worst green run. A budget must fail on a regression and never on
noise. The worst green p95 of a row is noise the stack has already been seen to make
on a GitHub runner, so a budget 1.5 times above it fails a run only when the row is
half as slow again as the slowest green run measured. The first table (issue #1305)
took 1.5 times the median of five runs; that gave the login 930 ms, and the green run
47720867091 then measured 790 ms, 1.18 times under it. With the worst value as the
base, a green run added to the store can only keep or raise a budget, never lower it.

Why the recording step. Locust does not keep each response time as measured: before
it computes a percentile it rounds each time with Python's `round` (a tie goes to the
even neighbour) to the nearest 1 ms below 100 ms, the nearest 10 ms from 100 to under
1000 ms, the nearest 100 ms from 1000 to under 10000 ms, and the nearest 1000 ms from
10000 ms up (`bucket_response_time` in `locust/stats.py`), and it holds the
percentile between the run's fastest and slowest request. So a p95 near the login's
budget can only be recorded as 1100 or 1200 ms. A budget of 1185 ms, 1.5 x 790 ms,
would pass only what locust records as 1100 ms, a real p95 under 1150 ms, and a run
exactly 1.5 times as slow as the worst green run (1185 ms, recorded as 1200 ms) would
fail. Rounded up to the step, the budget is 1200 ms: that run passes, and the next
value locust can record above it, 1300 ms, fails. `tests/unit/test_load_p95_budgets.py`
compares the module's copy of the rounding with locust's own function, so a locust
upgrade that changes the steps fails there, and checks both edges for every budgeted
row with real locust stats.

The table is derived from at least five runs. One run is one draw of a noisy number:
if the green runs' p95 values of a row are exchangeable, the chance that the next
green run is slower than the worst of n runs is 1 / (n + 1), so a table from one run
is beaten by every other run half the time, and from five runs at most one time in
six; the 1.5 margin covers how far past the worst such a run lands. The argument is about
one row's values, so five is also the fewest full runs of its own a row needs.

The 250 ms floor is from issue #1305. The first table used 150 ms; judged against 40
green nightly runs, some on branches, two rows came within 7 percent of it
(`GET /api/cabling/topologies?limit=50` at 140 ms in run 46739513380 and
`GET /api/reservations/` at 140 ms in run 46081688251). The floor only ever raises a
budget, so every budget is still at least 1.5 times its row's worst green p95.

The table of 2026-12-09 (its four rows with thin runs were budgeted when issue #2304 left
those runs out, from the same runs), from the 15 green nightlies on main with the artifact
(47590563897 of 2026-12-06 to 48180810493 of 2026-12-08; the 185 older green
nightlies the listing returned all ran before #1305 merged, so they have no artifact).
A recorded p95 above the budget fails; with the budget on a recording step, a real
p95 under the budget plus half that step passes and one over it fails:

| Row | Worst green p95 (ms), run | Budget before #1739 (ms) | Budget (ms) | Recording step (ms) | Passes a real p95 under (ms) | Headroom over the worst |
|---|---|---|---|---|---|---|
| `GET /api/cabling/topologies?limit=50` | 106, 47604703592 | 250 | 250 | 10 | 255 | 2.36x |
| `GET /api/inventory/devices` | 56, 47964917796 | 250 | 250 | 10 | 255 | 4.46x |
| `GET /api/inventory/devices/[id]` | 79, 47720867091 | none | 250 | 10 | 255 | 3.16x |
| `GET /api/inventory/templates` (1 thin run) | 33, 47604703592 | none | 250 | 10 | 255 | 7.58x |
| `GET /api/notifications/notifications/unread-count` | 17, 47739123125 | 250 | 250 | 10 | 255 | 14.7x |
| `GET /api/reservations/` | 80, 47964917796 | 250 | 250 | 10 | 255 | 3.12x |
| `GET /api/reservations/calendar` (3 thin runs) | 170, 47636441122 | none | 260 | 10 | 265 | 1.53x |
| `POST /api/acl/check` (4 thin runs) | 52, 47639391758 | none | 250 | 10 | 255 | 4.81x |
| `POST /api/acl/check/batch` | 53, 47739123125 | 250 | 250 | 10 | 255 | 4.72x |
| `POST /api/auth/login` | 790, 47720867091 | 930 | 1200 | 100 | 1250 | 1.52x |
| `POST /api/auth/login [429 attempt limit]` | 9, 47604703592 | 250 | 250 | 10 | 255 | 27.8x |
| `PUT /api/reservations/[id]/release` (5 thin runs) | 210, 47604703592 | none | 320 | 10 | 325 | 1.52x |

The login is the one budget the rule of #1739 raised (930 to 1200 ms), and the device
detail row was budgeted for the first time then (it had no fixed name before #1305, so the
first table's runs never recorded it); every other budget it had stayed at the floor. The p95 of
each row in each run is in `tests/load/p95_budgets.json`.

What the check catches, from each row's full runs among those 15. A fixed delay added to every request of a
row moves its p95 by the same amount, so it fails a run once the run's p95 plus the
delay is over the pass threshold above (the budget plus half its step); "every run"
below is that threshold minus the smallest p95 of those runs. A slowdown by a factor f
multiplies the p95 by f, so it fails a run once f is more than the threshold over
that run's p95: "every run" divides by the smallest p95 of them, "half the runs" by
their median. Each run's p95 is itself recorded to a step, so its real value is
within half a step of the number (0.5 ms under 100 ms, 5 ms from 100 to 990 ms):
each delay edge holds to that, and a slowdown edge on a small p95 is rougher (on a
4 ms p95, half a ms is an eighth of it). The figures leave each run's count of requests as
it was. A delay also lowers the count, and once it is under 21 the median has to be over the
threshold instead, which takes a longer delay: up to 38 ms longer by row, and 259 ms longer
on the login (the threshold minus the smallest median of the 15 runs).

| Row | Budget (ms) | Delay that fails every run | Slowdown that fails every run | Slowdown that fails half |
|---|---|---|---|---|
| `GET /api/cabling/topologies?limit=50` | 250 | over 226 ms | over 8.8x | over 5.5x |
| `GET /api/inventory/devices` | 250 | over 235 ms | over 12.8x | over 6.7x |
| `GET /api/inventory/devices/[id]` | 250 | over 248 ms | over 36.4x | over 18.2x |
| `GET /api/inventory/templates` | 250 | over 242 ms | over 19.6x | over 12.1x |
| `GET /api/notifications/notifications/unread-count` | 250 | over 248 ms | over 36.4x | over 25.5x |
| `GET /api/reservations/` | 250 | over 236 ms | over 13.4x | over 9.8x |
| `GET /api/reservations/calendar` | 260 | over 230 ms | over 7.6x | over 1.9x |
| `POST /api/acl/check` | 250 | over 242 ms | over 19.6x | over 10.6x |
| `POST /api/acl/check/batch` | 250 | over 241 ms | over 18.2x | over 11.1x |
| `POST /api/auth/login` | 1200 | over 800 ms | over 2.8x | over 2.2x |
| `POST /api/auth/login [429 attempt limit]` | 250 | over 251 ms | over 63.8x | over 51x |
| `PUT /api/reservations/[id]/release` | 320 | over 237 ms | over 3.7x | over 2.1x |

So a deliberate 2 s delay on any one of the twelve rows fails every one of its full runs
(each row's smallest p95 plus 2000 ms is at least 2004 ms, over every budget), and a run
it leaves with 5 to 20 requests of the row as well (each row's smallest median plus 2000
ms is at least 2002 ms). A run it leaves with 1 to 4 requests of the row is not judged.
While the row keeps 21 requests, a delay of 260 ms does too on a row at the floor, and one
of 810 ms on the login. A slowdown is caught only once it is large: a threefold slowdown
of the topology list fails 3 of the 15 runs and a fivefold one of the device list 1, and
on the login a 50 percent slowdown fails none (790 x 1.5 is 1185 ms, which locust records
as 1200 ms, the budget itself, which passes) and a twofold one 4. The other 57 rows run
too rarely in one minute and are not judged at all (docs/GAPS.md names the busiest of
them). A longer run would let more rows in; the owner kept the run at one minute.

One table serves the nightly and the gate. The gate runs on a faster host: in the nine
`make everything` runs of 2026-11-29 to 2026-12-05 on the 32-core build host the
login p95 was 340 to 370 ms and every other row of the eight budgeted then was at most 90 ms, so
budgets from GitHub runners only ever pass more easily there. Nothing scales the
budgets for a host busy with other work: a run that fails a budget names the row, its
p95, and its budget, and a failure that does not repeat on a second `make test-load`
was the host, not the code.

### Refreshing the data

When new green nightlies exist (after a change that moves latency on purpose, or
before the newest runs' artifacts expire after 30 days), refresh the store and the
table:

```bash
uv run python tests/load/p95_budgets.py
```

The steps, in this order (the paragraphs below say more about each):

1. If `tests/load/locustfile.py` came to send a request more often, or to send a new one,
   and no green nightly on main has run it since, start one and wait until it is green:
   `gh workflow run nightly.yml --repo vendrabuck/HERD --ref main`. The refresh then stores
   it with the others. Without it a row that is busy by now is still thin in its newest
   five runs, and its budget would be given up for nothing; one full run ends the thin
   runs in a row, and the budget stays. For example, no nightly up to 2026-12-23 ran
   `ReservationEditor` (issue #2230), which carries `GET /api/reservations/`: from those
   alone the row stays thin, and with the first one that ran it (51510972046 of 2026-12-24,
   80 requests of the row) it keeps its budget.
2. Run the command above, and read the lines it prints.
3. Run `uv run pytest tests/unit/test_load_p95_budgets.py`, and settle what it names in
   `tests/load/p95_budgets.py`: a row whose request was removed on purpose goes into
   `RETIRED_ROWS` (one whose request was renamed by mistake gets its name back in the
   locustfile), and an entry of `NOT_IN_THE_DATA` that the data now hold, or of
   `BUDGETS_GIVEN_UP` whose row is full again, is removed.
4. For each row the refresh printed as `STAYS THIN`, raise the weight of its task or give
   its budget up, and name it in `BUDGETS_GIVEN_UP` with the reason ("How the table is
   derived" above).
5. Derive the table again from the store, `uv run python tests/load/p95_budgets.py
   --offline`, and run the unit file again: it passes.
6. Bring the figures of this section and of docs/GAPS.md (which rows have a budget, how
   large it is, how many runs it came from) in line with the new table: no test compares
   them.
7. Commit the store, the table, `tests/load/p95_budgets.py`, and the documents together.

The command only reads GitHub, and names the repository, `vendrabuck/HERD` (`REPOSITORY`
in the script), in every call rather than trusting `gh`'s default:

```bash
gh run list --repo vendrabuck/HERD --workflow nightly.yml --branch main --status success \
  --limit 200 \
  --json databaseId,createdAt,startedAt,headSha,headBranch,workflowName,conclusion,event,attempt
gh api --paginate "repos/vendrabuck/HERD/actions/artifacts?name=nightly-load-stats&per_page=100" \
  --jq '.artifacts[] | select(.expired | not) | {id, run_id: .workflow_run.id, digest, created_at} | @json'
gh run download <run id> --repo vendrabuck/HERD --name nightly-load-stats --dir <a temporary directory>
```

The first lists the newest 200 green Nightly runs on main (a record that is not green
is named and dropped all the same); the second, the artifacts that have not expired;
the third runs once for each green run with a live artifact that the store does not
hold yet. A run is named and not counted when it has more than one live artifact of
that name, or when it is on attempt 2 or later and its artifact was not created after
that attempt started (or `gh` gives no time to tell by). When the listing returns all
200 runs and the oldest of them was created after the newest stored run (or the store
is empty), green runs between the two may be missing: the refresh fails and asks for
a higher `LIST_LIMIT`. Each new run's `load_stats.csv` goes into the store as it came
and its record into `runs.json`; then the table is derived from every run in the
store, old and new, and written to `tests/load/p95_budgets.json`, and the command
names the new runs, says how many green runs it skipped for having no live artifact,
prints each budgeted row's worst p95 and budget, and then names each retired row
(`RETIRED`) and each row whose budget is given up (`BUDGET GIVEN UP`) with the budget it had
in the table before, each other budget of that table the new one does not hold (`LOST ITS
BUDGET`), each budgeted row whose newest five runs are thin (`STAYS THIN`) or that a later
run did not record (`NOT RECORDED`), and each row that still needs runs. A refresh that fails (fewer than
five runs, an artifact without `load_stats.csv`, a store that does not match its
manifest or a stored CSV whose SHA-256 is not the recorded one, a cut listing) writes
nothing. Commit the table and the store together: `tests/unit/test_load_p95_budgets.py`
derives the table again from the store and fails on any difference. `--offline`
derives from the store alone, without `gh`. Never run a load test or a stack to
refresh: the data are the nightlies'.

A run stays in the store after its artifact expires and counts for good, so a budget
never drops because GitHub deleted a file. The same holds for its rows: a row of the
data stays in the table after its request is renamed or removed, and the unit tests
below fail, because a removed request and a mistyped one look the same to them.

To retire a row whose request was removed on purpose (issue #2303), name it in
`RETIRED_ROWS` in `tests/load/p95_budgets.py`, with why the request is gone and the issue
number, and derive the table again (`--offline` is enough). The table then holds the row
in no section, the refresh prints it with the budget it had, and the pull request shows
the entry. The stored CSV files do not change, so every other row keeps its evidence. The
unit tests fail on an entry whose row the locustfile still sends, that no stored run
recorded (a typo retires nothing), that is in `NOT_IN_THE_DATA` too, or that has no
reason. Retire the row in the pull request that removes the request; when no stored run
recorded the row by then, remove its `NOT_IN_THE_DATA` entry there, and retire it in the
first refresh that brings the row in. If the request is sent again later, remove the entry
and derive again: the row is judged from its old full runs as before, and the runs without
it are named under `missed_runs`.

The table and the locustfile must name the same rows: the unit tests fail on a row
of the table the locustfile does not send, and on a row the locustfile sends that no
stored run recorded, unless `NOT_IN_THE_DATA` in `tests/load/p95_budgets.py` names
it with the reason. Rows are compared by method and name. A request whose row the
scan cannot read (a name, path, or method it cannot read as a string constant,
`**kwargs` with no name, a request method used without a call) fails the tests too,
unless `UNREAD_REQUESTS` in the test file names the function that holds it with the
reason; it names the five `HerdUser._auth_*` wrappers (each caller's own call is
read), `OversizedBodySender.send_oversized_body` (its rows are built from
`OVERSIZED_BODY_ROUTES`), and the OIDC chain's `_expect` (its rows are not in the
data). A pull request that adds a request names its row in `NOT_IN_THE_DATA`; the
first refresh after a nightly recorded it brings the row in, and the test then asks for the
entry to be removed. The row is budgeted from its fifth stored run with 21 or more requests. Each
newly budgeted row is a tightening: a row that passed unjudged before can now fail a run.

## Where the stats are kept

`make test-load` writes locust's `--csv` files with the prefix `load`
(`load_stats.csv`, `load_failures.csv`, `load_exceptions.csv`, and
`load_stats_history.csv`) and the budget verdict `load_p95_budgets.txt` to
`HERD_LOAD_RESULTS_DIR`, whether the run passes or fails, and prints where; the OIDC
sign-in load in the gates and the nightly writes the same CSV files with the prefix
`oidc`. Each run overwrites its own files. The nightly points the directory into its
workspace and uploads it as the `nightly-load-stats` artifact on every run, green or
red, kept 30 days.

## What to watch for

- **Auth endpoint throughput.** `/api/auth/login` runs bcrypt on auth's hashing threads (`AUTH_PASSWORD_HASH_THREADS`); it is CPU-bound and sets an upper bound on how fast you can ramp users. A 503 on login means every hashing thread was busy for 5 seconds.
- **Reservation creation contention.** `POST /api/reservations/` takes an advisory lock per device; concurrent writes to the same device serialize.
- **Calendar query latency.** `GET /api/reservations/calendar` scales with the number of reservations in the window; latency grows as the fixture ages.
- **Pagination.** List endpoints (`/api/inventory/devices`, `/api/inventory/templates`, `/api/reservations/`) return `{"items": [...], "total": N, "skip": N, "limit": N}`. The locustfile unwraps `["items"]` in each `on_start`; keep that in mind if you add new tasks that parse list responses.

## Environment variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `HERD_BASE_URL` | Target stack URL (a trailing `/api` is dropped for locust's `--host`) | `https://<gateway host>/api` under make (see `HERD_GATEWAY_BIND`), `https://localhost` otherwise |
| `SEED_EMAIL` | Admin login of every class that signs in as an admin | `SUPERADMIN_EMAIL`, else `admin@example.com` |
| `SEED_PASSWORD` | Admin password | `SUPERADMIN_PASSWORD`, else `admin123!` |
| `SEED_USER_EMAIL` | Regular user login for `ACLChecker` and `NotificationUser` | `user1@herd.dev` |
| `SEED_USER_PASSWORD` | Regular user password | `user1user1xx` |
| `HERD_LOAD_RESULTS_DIR` | Where `make test-load` and the OIDC sign-in load leave their stats (an absolute path) | `$TMPDIR/herd-load-results` (`/tmp/herd-load-results` when `TMPDIR` is unset), with `-<project>` appended under `STACK=<project>`; the nightly sets `load-results` in its workspace |

## Extending the tests

To add a new scenario:

1. Subclass `HerdUser` in `locustfile.py`.
2. Set `weight` and `wait_time`.
3. Implement `on_start` to log in (call `self._login(...)`) and cache any ids you need.
4. Add `@task(n)` methods; use the `_auth_*` helpers so the Bearer token and TLS bypass are applied.
5. When parsing a list response, unwrap the paginated envelope: `resp.json()["items"]`.
6. Give a request whose path carries an id, or whose query parameters change from
   call to call, a fixed `name=` (`/api/inventory/devices/[id]`), so its stats row is
   the same in every run; `tests/unit/test_load_p95_budgets.py` fails on one that has
   none. A new row runs unbudgeted (`p95 no budget`) until a refresh has stored five green
   nightlies that recorded it, each with at least 21 requests, so give a row that is
   to be judged a count well above that in every run: a run with fewer does not judge its
   p95. Until the first refresh it needs an entry in `NOT_IN_THE_DATA` in
   `tests/load/p95_budgets.py` ("Refreshing the data" above).

Run a short smoke of your class before committing, naming it on the command line:

```bash
cd tests/load && uv run locust -f locustfile.py <YourClass> \
  --host https://localhost --headless -u 3 -r 3 --run-time 30s
```

The class should appear in the "All users spawned" line, and each of its tasks in the stats table; raise the run time if a task with a low weight has not run yet. Without a class name a run this small shows none of the weighted classes: locust starts the four classes that are always exactly one user first, so it takes at least `-u 13` to start a user of every class; `make test-load` runs `-u 20`.

## Troubleshooting

- **`locust: not found`.** `locust` is a dev dependency; run `make install` (or `uv sync --all-extras`), or invoke it via `uv run locust` rather than the bare binary.
- **Every user 401s immediately.** Login failed; check `SEED_*` env vars match the actual seed and that `/api/auth/login` is reachable.
- **`TypeError: string indices must be integers`.** A task is treating a paginated response as a list. Unwrap `.json()["items"]`.
- **`ACLChecker` and `NotificationUser` fail 401 while other classes pass.** The regular user (`SEED_USER_EMAIL`) is not seeded. Create it or set the weight of both classes to 0.
- **Self-signed TLS warnings.** Expected; the helpers pass `verify=False`. The one-time `InsecureRequestWarning` is harmless noise.
