# Load Testing with Locust

## Prerequisites

```bash
pip install locust
# or
uv pip install locust
```

Requires a running HERD stack with seed data (`make seed`, or `uv run python -m seedtools full`).

## Running

### Web UI (interactive)

```bash
make test-load-ui
# Opens http://localhost:8089
# Configure users, spawn rate, and run duration in the browser
```

### Headless (CI-friendly)

```bash
make test-load
# Runs 20 users, ramp-up 5/s, for 1 minute, judged against p95_budgets.json
```

`make test-load` fails on a request error, and also (issue #1305) when a row of
`p95_budgets.json` recorded no requests, or recorded at least 21 with a p95 over its
budget. One with 5 to 20 requests fails on a median over its budget; any other with 1 to
20 is not judged and passes with a `p95 not judged` line; a row with no budget passes with
a `p95 no budget` line that says how many runs it still needs. It writes locust's `--csv`
files (`load_stats.csv` and the rest) and the verdict `load_p95_budgets.txt` to
`HERD_LOAD_RESULTS_DIR` (default `$TMPDIR/herd-load-results`) whether it passes or
fails; the nightly uploads them as the `nightly-load-stats` artifact on every run.
`p95_budgets.py` derives the table from every green main nightly that carries the
artifact (a budget is 1.5 times the row's worst green p95, never under 250 ms,
rounded up to the step to which locust records a time of that size, for a row that five
stored runs recorded with at least 21 requests each); how, why, and how
to refresh the data, retire a row, or give a budget up is in docs/LOAD_TESTING.md, "p95 latency budgets".

### Custom parameters

```bash
cd tests/load
locust -f locustfile.py \
  --host https://localhost \
  --headless \
  -u 50 \        # total users
  -r 10 \        # spawn rate (users/second)
  --run-time 5m  # duration
```

## User Classes

| Class | Weight | Description |
|-------|--------|-------------|
| ReservationUser | 3 | Create, list, calendar query, availability of every listed device over a week (issue #1939), release reservations; one task books and releases three devices at once, so overlapping inventory status batches lock the same rows (issue #1351); one reads a reservation's activity through HERD (`/api/reservations/[id]/activity`, issue #1944) from the admin list it reads at start; one lists 500 reservations with their activity figures and one reads a year-long utilization report with its activity section (issue #1946) |
| ReservationEditor | exactly 1 user | Books three devices, swaps one of them and moves the end time four times each (`/api/reservations/[id] [edit devices]` and `[edit end time]`, issue #2230), reading the list after each pair, and releases the booking on every way out; an edit refused because another user holds the device counts as `[edit refused]`, any other answer but 200 fails the run |
| InventoryBrowser | 5 | List devices, get device detail, list templates, download one of the driver packages the default seed uploads (`SEEDED_DRIVER_NAMES`) |
| ACLChecker | 2 | Single and batch permission checks |
| LoginLimitProbe | exactly 1 user | After 15 s, floods wrong-password logins from this host until auth's per-source attempt limit answers 429; any answer but 401 or 429 fails the run |
| OversizedBodySender | exactly 1 user | Never signs in; sends bodies one byte over `MAX_REQUEST_BODY_BYTES` to one route of every service, with a Content-Length or chunked; any answer but the 413 `body_too_large` fails the run |
| LargeCanvasSaver | exactly 1 user | Signs in as the admin and saves one canvas over the default body limit (about 1.3 MiB) to `PUT /api/cabling/topologies/{id}`, a large-JSON route (issue #1484); any answer but 200 fails the run |

## Logins and the per-source attempt limit

Every locust user signs in from this host, and auth counts every password
attempt against the source address it comes from (60 at once by default,
refilling one a second; `AUTH_LOGIN_MAX_ATTEMPTS`, `AUTH_LOGIN_WINDOW_SECONDS`).
So a user that meets a 429 at sign-in waits the `Retry-After` and tries again;
that 429 is recorded as `/api/auth/login [429 attempt limit]`, a success, so the
`/api/auth/login` row holds only logins auth judged. With the default 20 users
none is expected. `LoginLimitProbe` then shows the limit under load: its flood is
cut to the allowance with 429s that cost auth nothing, while the other users'
requests carry on in the same report. Because it empties the host's allowance, a
suite started right after `make test-load` may meet a 429 until it refills.

## Stats row names

A request whose path carries an id, or whose query parameters change per call, takes
a fixed `name=` (for example `/api/inventory/devices/[id]`), so it is one stats row in
every run and can be budgeted; `tests/unit/test_load_p95_budgets.py` checks it.

## Key Metrics

- **Auth endpoint throughput**: bcrypt hashing is CPU-bound and runs on auth's
  hashing threads (`AUTH_PASSWORD_HASH_THREADS`); watch for login latency. A 503
  on login means every hashing thread was busy for 5 seconds
- **Reservation creation**: advisory lock contention under concurrent writes
- **Calendar query latency**: grows with reservation count in the time window
- **Error rate**: should stay below 1% under normal load

## Environment Variables

- `SEED_EMAIL` / `SEED_PASSWORD`: admin credentials (default: seed script values)
- `SEED_USER_EMAIL` / `SEED_USER_PASSWORD`: regular user credentials
- `HERD_BASE_URL`: stack URL; `make test-load` drops a trailing `/api` (default under make: the gateway URL `make gateway-url` prints, from `HERD_GATEWAY_BIND`; otherwise https://localhost)
