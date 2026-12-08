# Load Testing

HERD's load tests drive the HTTP API with [Locust](https://locust.io/), a Python load-generation framework. A single locustfile spawns multiple virtual user classes, each logging in and exercising a different slice of the product.

## What the tests do

The locustfile lives at `tests/load/locustfile.py`. It defines one abstract base class and eleven concrete user classes in the default mix (plus the opt-in `OidcLoginUser`, which runs only in the OIDC-mode stack phase):

### `HerdUser` (base)

Shared behavior for every virtual user:

- Logs in against `/api/auth/login` during `on_start`, stashes the access token, and attaches it as a Bearer header.
- Provides `_auth_get`, `_auth_post`, `_auth_put`, `_auth_delete` helpers that inject the token and disable TLS verification (the stack uses a self-signed chain behind Traefik).
- Marked `abstract = True`, so Locust does not spawn it directly.

### `ReservationUser` (weight 3)

Exercises the reservation flow as an admin.

- `on_start`: logs in, caches IDs of devices that are `AVAILABLE` and `exclusive=True`.
- Tasks:
  - `list_reservations` (weight 3): `GET /api/reservations/`
  - `query_calendar` (weight 2): `GET /api/reservations/calendar` with a 24-hour window
  - `create_and_release` (weight 1): `POST /api/reservations/` then `PUT /api/reservations/{id}/release`
- Think time: 1 to 3 seconds between tasks.

### `InventoryBrowser` (weight 5)

Simulates read-heavy inventory and topology-list browsing.

- `on_start`: logs in as admin, caches all device IDs.
- Tasks:
  - `list_devices` (weight 5): `GET /api/inventory/devices`
  - `get_device_detail` (weight 3): `GET /api/inventory/devices/{id}`
  - `list_templates` (weight 2): `GET /api/inventory/templates`
  - `list_topologies` (weight 2): `GET /api/cabling/topologies` (the Topologies page's default view)
  - `search_topologies` (weight 1): `GET /api/cabling/topologies` with a random `search`, `owner`, `sort_by`, and `sort_dir` (issue #958)
- Think time: 1 to 2 seconds.

### `ACLChecker` (weight 2)

Hits the permission-check endpoints as a non-admin user.

- `on_start`: logs in with `SEED_USER_EMAIL` / `SEED_USER_PASSWORD`, pulls its own user id from `/api/auth/me`, caches the first four device ids.
- Tasks:
  - `batch_check` (weight 3): `POST /api/acl/check/batch` for all cached devices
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
  - `unread_count` (weight 5): `GET /api/notifications/notifications/unread-count`
  - `list_notifications` (weight 3): `GET /api/notifications/notifications`
  - `update_preferences` (weight 1): updates the user's notification preferences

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

Locust picks which class to spawn using the `weight` attribute. With the defaults (`ReservationUser` 3, `InventoryBrowser` 5, `BulkExporter` 1, `RoutedTopologyValidator` 1, `NotificationUser` 2, `ACLChecker` 2, `BulkConnectionAdmin` 1, `DeviceConfigUser` 1; total 16), out of every 16 virtual users you get roughly 3 reservation users, 5 inventory browsers, 1 bulk exporter, 1 routed-topology validator, 2 notification users, 2 ACL checkers, 1 bulk-connection admin, and 1 device-config user. `LoginLimitProbe`, `OversizedBodySender`, and `LargeCanvasSaver` have no weight: each is always exactly one user. Increase `-u` to scale the eight weighted classes proportionally.

## Prerequisites

- A running HERD stack (`make up`), reachable via HTTPS.
- Seeded data so the user classes have devices and users to exercise. The repo ships the `seedtools` package, run via `make seed` (`python -m seedtools full`), which creates admin and regular users, templates, devices, switches, cabling, groups, and demo topologies. It resolves its login from `SEED_EMAIL`/`SEED_PASSWORD`, then `SUPERADMIN_EMAIL`/`SUPERADMIN_PASSWORD`, then a generic `admin@example.com` default.
- `locust` installed; it ships as a dev dependency in the workspace, so `make install` (or `uv sync --all-extras`) pulls it in.

The admin credentials default to `SEED_EMAIL=admin@example.com` / `SEED_PASSWORD=<your-admin-password>`; the regular user defaults to `SEED_USER_EMAIL=user1@herd.dev` / `SEED_USER_PASSWORD=<your-user-password>`. Override via environment to match your seed. If the regular user does not exist the `ACLChecker` class will emit 401s; either seed that account or unset the class by reducing its weight.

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
print it) against the p95 locust kept for the whole run, the same number its
percentile table prints and its CSV holds:

- a row whose p95 is above its budget fails the run with `p95 over budget: <row>:
  p95 <N> ms, budget <B> ms (<n> requests)`; a p95 equal to the budget passes;
- a budgeted row that recorded no requests fails the run with `p95 budget row
  recorded no requests: <row>`, so a renamed or dropped task cannot pass unnoticed;
- a row the table does not know (a new task, such as one another pull request adds,
  or a renamed request) passes, and is logged as `p95 no budget: <row>: p95 <N> ms
  over <n> requests`; it is judged once the table is derived again with it in;
- a row the table lists under `too_few_requests` passes and is only counted.

The listener logs one summary line, `p95 budgets: <n> budgeted, <n> within, <n> over,
<n> without requests; <n> rows with no budget`, which the `make everything-withsummary`
summary shows after the load figures, and writes every row with its requests, p95,
and budget to `load_p95_budgets.txt` beside the CSV files. It only ever sets locust's
exit code to 1, never to 0, so request errors fail the run exactly as before. Only a
run given `--p95-budgets` is judged: the OIDC sign-in load, `make test-load-ui`, and a
hand-run locust are not.

### How the table was derived

`tests/load/p95_budgets.py` derives it, never by hand, from five green nightly runs
after the AI mock landed (#1637), as the owner decided on 2026-11-28: 47543791190,
47494446751, 47463940732, 47411582689, and 47401653627 (2026-12-04 and 2026-12-05,
all on main). Those runs predate the stats artifact, so the p95 values were read from
the percentile table each run's log prints after its last `Shutting down (exit code
0)` line. For a row present in all five runs:

- budget = max(ceil(1.5 x the median of its five p95 values), 250 ms), when the row
  has at least 21 requests in every run;
- a row with fewer requests in any run is not budgeted (`too_few_requests`). Locust's
  p95 of 20 requests or fewer is the slowest single request (its percentile walks
  down from the top and stops at the first request), so for such a row the "p95" is
  one request's time, not a percentile. From 21 to 40 requests it is the second
  slowest, which is where most budgeted rows sit, so the 21-request minimum is a
  floor on what the number means, not a promise that it is a stable percentile.

A budgeted row is judged in every run whatever its request count in that run; a row
under `too_few_requests` or not in the table passes.

| Row | p95 in the five runs (ms) | Median | Budget |
|---|---|---|---|
| `GET /api/cabling/topologies?limit=50` | 62, 56, 78, 94, 31 | 62 | 250 |
| `GET /api/inventory/devices` | 35, 54, 100, 51, 23 | 51 | 250 |
| `GET /api/notifications/notifications/unread-count` | 12, 12, 16, 12, 9 | 12 | 250 |
| `GET /api/reservations/` | 42, 34, 53, 17, 21 | 34 | 250 |
| `POST /api/acl/check/batch` | 55, 45, 64, 31, 25 | 45 | 250 |
| `POST /api/auth/login` | 640, 630, 620, 530, 520 | 620 | 930 |
| `POST /api/auth/login [429 attempt limit]` | 7, 6, 7, 6, 4 | 6 | 250 |

Why the floor and the request minimum, from the data: 61 rows appear in all five
runs. With 1.5 x the median alone, 43 of their 305 values would have failed the budget
derived from them, every one of the five runs at least once, and so would every one of
eight other green nightlies checked against that table (47551951765 and 46816115260 on
main, 47389830287, 46749927881, 46739513380, 46739509137, 46724858270, and
46612425926 on branches). A GitHub runner's p95 for a fast endpoint moves between
about 10 and 140 ms from run to run, and a row of 16 requests (the bulk connection
create) reached 1100 ms in one of those green runs (46749927881).

The floor is 250 ms. The first table used 150 ms; judged against 40 green nightlies
(the five, the eight above, and 27 earlier ones), two rows came within 7 percent of
it: `GET /api/cabling/topologies?limit=50` at 140 ms (run 46739513380) and
`GET /api/reservations/` at 140 ms (run 46081688251). The judged number is the second
slowest of about 35 requests, and its tail is fat. At 250 ms the worst green p95 of
every row at the floor has at least 1.79 times headroom, and even the slowest single
request of every such row stays at or under 250 ms in all 40 runs, which also covers a
run in which such a row falls under 21 requests. None of the 40 nightlies, and none
of the nine gate runs below, fails the table.

What the check catches, from those 40 runs. A fixed delay added to every request of a
row moves its p95 by the same amount, so it fails a run once it is more than the
budget minus that run's p95; "every run" below is the budget minus the smallest p95
of the 40. A slowdown by a factor f multiplies the p95 by f, so it fails a run once f
is more than the budget over that run's p95: "every run" divides by the smallest p95
of the 40, "half the runs" by their median. Locust rounds a time over 100 ms to 10 ms,
so each edge holds to a few ms.

| Row | Budget (ms) | Worst green p95 of 40 (ms) | Headroom | Delay that fails every run | Slowdown that fails every run | Slowdown that fails half |
|---|---|---|---|---|---|---|
| `GET /api/cabling/topologies?limit=50` | 250 | 140 | 1.79x | over 219 ms | over 8.1x | over 4.4x |
| `GET /api/inventory/devices` | 250 | 100 | 2.50x | over 227 ms | over 10.9x | over 5.9x |
| `GET /api/notifications/notifications/unread-count` | 250 | 16 | 15.6x | over 245 ms | over 50x | over 22.7x |
| `GET /api/reservations/` | 250 | 140 | 1.79x | over 235 ms | over 16.7x | over 9.1x |
| `POST /api/acl/check/batch` | 250 | 67 | 3.73x | over 226 ms | over 10.4x | over 6.5x |
| `POST /api/auth/login` | 930 | 710 | 1.31x | over 490 ms | over 2.1x | over 1.7x |
| `POST /api/auth/login [429 attempt limit]` | 250 | 11 | 22.7x | over 247 ms | over 83x | over 50x |

So a deliberate 2 s delay on any one of the seven rows fails every one of the 40 runs
(each row's smallest p95 plus 2000 ms is at least 2003 ms, over every budget); on a
row at the floor a delay of 300 ms does too, and on the login one of 500 ms. A
slowdown is caught only once it is large: a threefold slowdown of the device list
fails 1 of the 40 runs and a fourfold one 5, and a 50 percent slowdown of the login
fails 13. The 54 rows that run too rarely in one minute are not judged at all, nor
are the rows the five runs did not have (docs/GAPS.md names the busiest of both). A
longer run would let more rows in; the owner kept the run at one minute.

One table serves the nightly and the gate. The gate runs on a faster host: in the nine
`make everything` runs of 2026-11-29 to 2026-12-05 on the 32-core build host the
login p95 was 340 to 370 ms against its 930 ms budget and every other budgeted row was
at most 90 ms against 250 ms, so budgets from GitHub runners only ever pass more easily
there. Nothing scales the budgets for a host busy with other work: a run that fails a
budget names the row, its p95, and its budget, and a failure that does not repeat on
a second `make test-load` was the host, not the code.

### Deriving the table again

After a change that moves latency on purpose, or once five green nightlies carry the
`nightly-load-stats` artifact, derive the table from five green nightly runs:

```bash
uv run python tests/load/p95_budgets.py <run id> <run id> <run id> <run id> <run id> \
  --save-dir tests/unit/fixtures/load_p95
```

It refuses a run that is not a successful `Nightly` run, reads each run's
`load_stats.csv` from its artifact (or, for an older run, its log), writes
`tests/load/p95_budgets.json` with the run ids and the date, and keeps what it read
under `tests/unit/fixtures/load_p95/` (remove the old runs' files there):
`tests/unit/test_load_p95_budgets.py` derives the table again from those files and
fails when it differs from the checked-in one. `--source RUN_ID=PATH` reads a saved
log or CSV instead of fetching the run, and then nothing checks that the run was a
green nightly: only use it for a run you checked yourself.

The first table had no stats under the fixed row names (issue #1305 gave the device
detail and the calendar requests one name each), so a table derived from runs that
carry the `nightly-load-stats` artifact will hold NEW budgeted rows, such as
`GET /api/inventory/devices/[id]` and `GET /api/reservations/calendar`. A reviewer of
that change should expect them and read each new row as a tightening: a row that
passed unjudged before can now fail a run.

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
| `SEED_EMAIL` | Admin login for `ReservationUser` and `InventoryBrowser` | `admin@example.com` |
| `SEED_PASSWORD` | Admin password | `admin123!` |
| `SEED_USER_EMAIL` | Regular user login for `ACLChecker` | `user1@herd.dev` |
| `SEED_USER_PASSWORD` | Regular user password | `user1user1xx` |
| `HERD_LOAD_RESULTS_DIR` | Where `make test-load` and the OIDC sign-in load leave their stats (an absolute path) | `$TMPDIR/herd-load-results` (`/tmp/herd-load-results` when `TMPDIR` is unset); the nightly sets `load-results` in its workspace |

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
   none. A new row runs unbudgeted (`p95 no budget`) until the table is derived again.

Run a short smoke before committing:

```bash
cd tests/load && uv run locust -f locustfile.py \
  --host https://localhost --headless -u 3 -r 3 --run-time 5s
```

Every user class should appear in the "All users spawned" line and produce at least one request of each task.

## Troubleshooting

- **`locust: not found`.** `locust` is a dev dependency; run `make install` (or `uv sync --all-extras`), or invoke it via `uv run locust` rather than the bare binary.
- **Every user 401s immediately.** Login failed; check `SEED_*` env vars match the actual seed and that `/api/auth/login` is reachable.
- **`TypeError: string indices must be integers`.** A task is treating a paginated response as a list. Unwrap `.json()["items"]`.
- **`ACLChecker` fails 401 while other classes pass.** The regular user (`SEED_USER_EMAIL`) is not seeded. Create it or reduce the class weight to 0.
- **Self-signed TLS warnings.** Expected; the helpers pass `verify=False`. The one-time `InsecureRequestWarning` is harmless noise.
