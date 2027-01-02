"""Locust load test definitions for HERD.

Twelve user classes, selected by default (SlowDriverCaller, DevicePlanner,
AssistantCrowd, and ImportRehearser run alone, each under a make target of its own):
- ReservationUser: creates, lists, queries calendar, releases reservations
- ReservationEditor: exactly one user that books three devices, edits the booking's
  device set and end time several times, and releases it (issue #2230)
- InventoryBrowser: browses devices, templates, and the topologies list, and
  downloads a driver package (issue #1416: downloads run on inventory's storage
  threads beside the device reads)
- BulkExporter: exports devices, templates, and topologies; dry-runs a device import
- ACLChecker: batch checks permissions
- RoutedTopologyValidator: repeatedly validates one topology carrying Layer 3
  routing intent (ADR 0014, issue #34 phase 3), a safe no-op when the seeded
  pool has no Layer 3 Switch device
- NotificationUser: polls notifications, updates channel/event preferences,
  and edits its own profile name (issue #1252), restoring it at the end
- BulkConnectionAdmin: posts small POST /connections/bulk batches, then deletes
  what it created
- DeviceConfigUser: writes and reads config versions, the driver config schema,
  and the apply-job list on one device of its own, deleted at the end

- LoginLimitProbe: exactly one user that, once every other user has signed in,
  sends wrong-password logins from this host until auth's per-source attempt
  limit (IAM-LOGIN-7) answers 429, and fails the run on any other answer
- OversizedBodySender: exactly one user, never signed in, that sends bodies one
  byte over MAX_REQUEST_BODY_BYTES to one route of every service, with a
  Content-Length or chunked, and fails the run on any answer but the 413
  (OPS-VALID-9)
- LargeCanvasSaver: exactly one user that saves one canvas over the default
  body limit to a large-JSON route (PUT /api/cabling/topologies/{id}, issue
  #1484) beside OversizedBodySender, and fails the run on any answer but 200

Every user signs in once, at start, and every one does so from this host, which
auth sees as one source address with one attempt allowance (60 at once by
default, refilling one a second). `_login` therefore treats a 429 as the limit
working, not as a failure: it records it under its own name, waits the
`Retry-After`, and tries again, so the login figures under `/api/auth/login`
stay those of real password checks.

A thirteenth, OidcLoginUser (ADR 0016 phase 5b), signs in through the OIDC test
provider; it is abstract unless HERD_LOAD_OIDC=1 and runs only in the
Makefile's _gate-oidc-stack-tests phase, against a stack in OIDC mode (see its
section at the end of this file).

Note on the outbound notification channels and expiry reminder (ROADMAP #40):
the dispatch side is a NATS consumer with no synchronous request surface, so it
cannot be driven directly by an HTTP load tool. Throughput there is bounded by
NATS JetStream redelivery and the per-message DB writes, and is covered by the
unit dedupe tests rather than load. What this load class exercises is the
user-facing surface the feature added: the notification list/unread-count read
path (polled by the bell on an interval, so the hottest read in the service) and
the preferences read/write proxy that the /settings channel toggles drive.
"""

import functools
import io
import json
import logging
import os
import random
import sys
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gevent
import p95_budgets
import urllib3
from locust import HttpUser, between, constant, events, task
from locust.clients import HttpSession

# locust puts this directory on the path, not the repo root the shared guard is under.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests._stack_aim import refuse_half_aimed_load  # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logger = logging.getLogger(__name__)


def _load_repo_env() -> None:
    """Populate os.environ from the repo-root .env, matching docker-compose.

    docker-compose auto-loads .env when bringing up the stack, but locust
    invoked directly does not. Without this, the seeded admin (from .env
    SUPERADMIN_*) and the credentials this locustfile tries to log in
    with can disagree. Existing env vars win so callers can still
    override per-run.
    """
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_repo_env()


# First of this file's listeners, and before any user starts: `init` for the --host a
# run is started with, `test_start` for one typed into the web UI.
@events.init.add_listener
@events.test_start.add_listener
def _refuse_half_aimed_load(environment, **kwargs):
    """Refuse a run whose addresses name different stacks (tests/_stack_aim.py)."""
    refuse_half_aimed_load(environment.host)


# Credentials. Fall back through SEED_* (set by seed_devices.py and the
# Makefile _everything-seed target) to SUPERADMIN_* (what the stack
# actually seeded) to a generic default.
ADMIN_EMAIL = os.getenv("SEED_EMAIL") or os.getenv("SUPERADMIN_EMAIL", "admin@example.com")
ADMIN_PASSWORD = os.getenv("SEED_PASSWORD") or os.getenv("SUPERADMIN_PASSWORD", "admin123!")
USER_EMAIL = os.getenv("SEED_USER_EMAIL", "user1@herd.dev")
USER_PASSWORD = os.getenv("SEED_USER_PASSWORD", "user1user1xx")


# A login auth refused for the per-source attempt limit (IAM-LOGIN-7) is
# recorded under this name, apart from the logins it judged.
LOGIN_LIMITED_NAME = "/api/auth/login [429 attempt limit]"
LOGIN_ATTEMPTS = 20
LOGIN_RETRY_AFTER_CAP_SECONDS = 30


def _retry_after_seconds(resp) -> int | None:
    """The whole seconds a 429's Retry-After states, or None when it states none."""
    raw = (resp.headers.get("Retry-After") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _login_limited(resp) -> int | None:
    """For a 429 with a whole-second Retry-After: record it under
    LOGIN_LIMITED_NAME as a success (the limit doing its job) and return the
    wait. Anything else: None, and the response is judged as usual."""
    if resp.status_code != 429:
        return None
    wait = _retry_after_seconds(resp)
    if wait is None:
        resp.failure("429 without a whole-second Retry-After")
        return None
    resp.request_meta["name"] = LOGIN_LIMITED_NAME
    resp.success()
    return wait


# How long a stopped task may take to finish, and then to release after it is cut off.
STOP_WAIT_SECONDS = 10


def finish_when_stopped(body):
    """Let a task that books something end by itself when locust stops its user.

    Locust stops a user by raising GreenletExit wherever it waits, so a task stopped
    between a create and its release, or while the create's answer is on its way, would
    leave the reservation booked. This runs the task body in a greenlet of its own, which
    the stop does not reach: `stopping` is set, the body runs to its end (a long one
    looks at `stopping` and ends early), and only then does the user stop. A body still
    running STOP_WAIT_SECONDS after the stop, because a request got no answer, is logged
    as an error and cut off, so that it cannot hold the run open, and has as long again
    for the release its `finally` sends. What it does not cover: a killed locust process,
    a create whose 201 never arrived, and a release that gets no answer in that time."""

    @functools.wraps(body)
    def run(self):
        work = gevent.spawn(body, self)
        try:
            work.get()
        except gevent.GreenletExit:
            self.stopping = True
            work.join(timeout=STOP_WAIT_SECONDS)
            if not work.ready():
                logger.error(
                    "%s did not end %s s after locust stopped it: a request got no answer, and "
                    "what it booked may still be booked",
                    body.__name__,
                    STOP_WAIT_SECONDS,
                )
                work.kill(timeout=STOP_WAIT_SECONDS)
            raise

    return run


class HerdUser(HttpUser):
    """Base class with login-on-start and TLS bypass."""

    abstract = True
    # Set by finish_when_stopped once locust stops this user.
    stopping = False

    def _login(self, email: str, password: str) -> None:
        self.access_token = None
        self.headers = {}
        for _ in range(LOGIN_ATTEMPTS):
            with self.client.post(
                "/api/auth/login",
                json={"email": email, "password": password},
                verify=False,
                catch_response=True,
            ) as resp:
                wait = _login_limited(resp)
                if wait is None:
                    if resp.status_code == 200:
                        tokens = resp.json()
                        self.access_token = tokens["access_token"]
                        self.headers = {"Authorization": f"Bearer {self.access_token}"}
                    return
            gevent.sleep(min(wait, LOGIN_RETRY_AFTER_CAP_SECONDS))

    def _auth_get(self, path: str, **kwargs):
        return self.client.get(path, headers=self.headers, verify=False, **kwargs)

    def _auth_post(self, path: str, **kwargs):
        return self.client.post(path, headers=self.headers, verify=False, **kwargs)

    def _auth_put(self, path: str, **kwargs):
        return self.client.put(path, headers=self.headers, verify=False, **kwargs)

    def _auth_delete(self, path: str, **kwargs):
        return self.client.delete(path, headers=self.headers, verify=False, **kwargs)

    def _auth_patch(self, path: str, **kwargs):
        return self.client.patch(path, headers=self.headers, verify=False, **kwargs)

    def _read_reservation_list(self):
        self._auth_get("/api/reservations/")


class ReservationUser(HerdUser):
    """Simulates users creating and managing reservations."""

    weight = 3
    wait_time = between(1, 3)

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        self._device_ids = []
        self._reservation_ids = []
        # Cache available device IDs
        resp = self._auth_get("/api/inventory/devices")
        if resp.status_code == 200:
            devices = resp.json()["items"]
            self._device_ids = [
                d["id"] for d in devices if d["status"] == "AVAILABLE" and d.get("exclusive", True)
            ]
            # Every listed device, whatever its status, for the availability task; the
            # route takes at most 200 ids.
            self._listed_device_ids = [d["id"] for d in devices][:200]
        else:
            self._listed_device_ids = []
        # Reservations whose activity the read task asks for (issue #1944), from one
        # admin list at start; the seed's reservations are among them.
        self._activity_ids = []
        # The topologies of that page, whose names the list reads in one request
        # (issue #2140).
        self._page_topology_ids = []
        resp = self._auth_get(
            "/api/reservations/",
            params={"all": "true", "limit": 50},
            name="/api/reservations/ [all, start]",
        )
        if resp.status_code == 200:
            items = resp.json()["items"]
            self._activity_ids = [r["id"] for r in items]
            self._page_topology_ids = sorted(
                {r["topology_id"] for r in items if r.get("topology_id")}
            )

    @task(3)
    def list_reservations(self):
        self._read_reservation_list()

    @task(3)
    def read_topology_names_of_a_page(self):
        # The Reservations list's Topology column (issue #2140): the names of a
        # page's topologies, by the repeated id filter, in one request.
        if not self._page_topology_ids:
            return
        self._auth_get(
            "/api/cabling/topologies",
            params=[("id", i) for i in self._page_topology_ids]
            + [("limit", len(self._page_topology_ids))],
            name="/api/cabling/topologies [ids of a page]",
        )

    @task(2)
    def query_calendar(self):
        now = datetime.now(timezone.utc)
        self._auth_get(
            "/api/reservations/calendar",
            params={
                "range_start": (now - timedelta(hours=12)).isoformat(),
                "range_end": (now + timedelta(hours=12)).isoformat(),
            },
            # One stats row, not one per time window (issue #1305).
            name="/api/reservations/calendar",
        )

    @task(2)
    def check_availability(self):
        """Ask whether every listed device is free over the coming week (issue #1939):
        at most two statements for the whole set, whatever the number of devices, the
        conflict predicate and then, for the busy devices only, their holding windows
        over the week widened by the duration cap on each side (RES-CONFLICT-7), never
        a run of bookings past that span."""
        if not self._listed_device_ids:
            return
        now = datetime.now(timezone.utc)
        self._auth_post(
            "/api/reservations/availability",
            json={
                "device_ids": self._listed_device_ids,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(days=7)).isoformat(),
            },
            # One stats row, not one per time window (issue #1305).
            name="/api/reservations/availability",
        )

    @task(1)
    def read_activity(self):
        """Read one reservation's activity through HERD (issue #1944): the ledger read
        is one query for one reservation, under the concurrent load of the others."""
        if not self._activity_ids:
            return
        self._auth_get(
            f"/api/reservations/{random.choice(self._activity_ids)}/activity",
            name="/api/reservations/[id]/activity",
        )

    @task(1)
    def list_a_page_of_500_with_activity(self):
        """The admin list at its largest page (issue #1946): its activity figures are
        one ledger read for the whole page, never one per row."""
        self._auth_get(
            "/api/reservations/",
            params={"all": "true", "limit": 500},
            name="/api/reservations/ [all, 500]",
        )

    @task(1)
    def read_a_year_of_utilization(self):
        """The utilization report over the last year (issue #1946): its activity
        section reads the window's ledger in one grouped statement."""
        now = datetime.now(timezone.utc)
        self._auth_get(
            "/api/reservations/reports/utilization",
            params={
                "start": (now - timedelta(days=365)).isoformat(),
                "end": now.isoformat(),
            },
            name="/api/reservations/reports/utilization [year]",
        )

    @task(1)
    @finish_when_stopped
    def create_and_release(self):
        if not self._device_ids:
            return
        # Spread bookings across devices rather than hammering the first one, so
        # this measures real throughput instead of self-inflicted contention on a
        # single exclusive device.
        device_id = random.choice(self._device_ids)
        now = datetime.now(timezone.utc)
        with self._auth_post(
            "/api/reservations/",
            name="/api/reservations/ [create]",
            catch_response=True,
            json={
                "device_ids": [device_id],
                "purpose": f"load-test-{uuid.uuid4().hex[:8]}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(minutes=5)).isoformat(),
                # Issue #646 phase 1: exercise the classification write path
                # under load too, not just the unclassified default.
                "purpose_category": "qa_regression",
            },
        ) as resp:
            # 409 (time-window conflict) and 422 (availability precheck) are the
            # legitimate, expected outcomes when concurrent virtual users contend
            # for the same exclusive device: the reservations service returns
            # either, depending on which guard wins the race (see
            # tests/integration/test_reservation_lifecycle.py, which asserts the
            # second booking lands in (409, 422)). Count them as load, not
            # failures; only an unexpected status is a real problem.
            if resp.status_code in (201, 409, 422):
                resp.success()
            else:
                resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
                return
            if resp.status_code != 201:
                return
            res_id = resp.json()["id"]
        self._auth_put(
            f"/api/reservations/{res_id}/release",
            name="/api/reservations/[id]/release",
        )

    @task(1)
    @finish_when_stopped
    def create_and_release_several(self):
        """Book and release three devices at once (issue #1351): the create's hold
        and the release are each one all-or-nothing inventory batch of three
        devices, so this puts many-device batches, and the row locks they take, under
        the load of concurrent users whose device sets overlap (most of their
        competing creates answer 409 or 422). It does not detect a deadlock between
        batches: inventory would answer 500 to the batch Postgres aborted, reservations
        would retry it, and the create would still answer 201. The live suite
        `services/inventory/tests/test_device_status_batch_live_pg.py` pins the id-order
        locking."""
        if len(self._device_ids) < 3:
            return
        device_ids = random.sample(self._device_ids, 3)
        now = datetime.now(timezone.utc)
        with self._auth_post(
            "/api/reservations/",
            name="/api/reservations/ [create several]",
            catch_response=True,
            json={
                "device_ids": device_ids,
                "purpose": f"load-test-{uuid.uuid4().hex[:8]}",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(minutes=5)).isoformat(),
            },
        ) as resp:
            # The same expected contention outcomes as create_and_release.
            if resp.status_code in (201, 409, 422):
                resp.success()
            else:
                resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
                return
            if resp.status_code != 201:
                return
            res_id = resp.json()["id"]
        self._auth_put(
            f"/api/reservations/{res_id}/release",
            name="/api/reservations/[id]/release",
        )


# An edit refused because its device is held is recorded under this name, apart from the
# edits that were made: it answers before the write, so it is quicker than an edit.
EDIT_REFUSED_NAME = "/api/reservations/[id] [edit refused]"

# How `PATCH /api/reservations/{id}` starts its refusal of a device another booking
# holds, by status: 409 for a booking in the window (RES-PATCH-4, RES-PATCH-9), 400 when
# the device is not AVAILABLE now, which an ACTIVE reservation needs (RES-PATCH-9).
_HELD_DEVICE_REFUSALS = {
    409: "Time conflict: devices ",
    400: "The following devices are not available: ",
}


def _refused_for_a_held_device(resp) -> bool:
    start = _HELD_DEVICE_REFUSALS.get(resp.status_code)
    if start is None:
        return False
    try:
        detail = resp.json()["detail"]
    except (ValueError, KeyError, TypeError):
        return False
    return isinstance(detail, str) and detail.startswith(start)


class ReservationEditor(HerdUser):
    """One user that books, edits, and releases reservations (issue #2230).

    Each task books three devices, makes EDIT_ROUNDS rounds of edits, and releases the
    booking on every way out: an exception in an edit, and a stop in the middle of the
    task (`finish_when_stopped`). A round is two edits and one list read:

    - `[edit devices]` swaps one device for another, so every such edit does the same
      work: the checks, the locks, the commit, one hold, one release in inventory, and
      two calls to cabling: the number of the new device set before the commit, and a
      prune after it, which finds no fork because the booking has no topology;
    - `[edit end time]` moves the end one minute later;
    - the reservations list, which the page reads again after a save.

    The booking is ACTIVE from the start, so its edits hold and release real devices. An
    edit must answer 200 with the reservation as edited. A refusal because another user
    holds the device (`_refused_for_a_held_device`) is no failure and goes under
    EDIT_REFUSED_NAME, so the two edit rows time only edits that were made; any other
    answer is a failure. Few are refused: the other users book from the first page of
    the device list, and this one takes its devices from past it when there are any.

    It is always exactly one user, not a task of ReservationUser, because a row's p95 is
    judged only in a run with at least 21 requests of it (tests/load/p95_budgets.py): one
    user on one loop makes about the same number of edits in each run, while a randomly
    picked task does not."""

    fixed_count = 1
    wait_time = between(1, 2)

    EDIT_ROUNDS = 4
    ROUND_PAUSE_SECONDS = 0.4
    OTHERS_BOOK_FROM_FIRST = 100

    def on_start(self):
        self._pool = []
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        resp = self._auth_get("/api/inventory/devices", params={"limit": 500})
        if resp.status_code != 200:
            return
        devices = resp.json()["items"]
        self._pool = self._bookable(devices[self.OTHERS_BOOK_FROM_FIRST :])
        if len(self._pool) < 4:
            self._pool = self._bookable(devices)

    @staticmethod
    def _bookable(devices: list) -> list:
        """The ids of the free exclusive physical devices, but not a DeviceConfigUser's:
        its on_stop cancels a reservation that holds its device."""
        return [
            d["id"]
            for d in devices
            if d["status"] == "AVAILABLE"
            and d.get("exclusive", True)
            and d["topology_type"] == "PHYSICAL"
            and not d["name"].startswith("load-cfg-")
        ]

    @task
    @finish_when_stopped
    def book_edit_and_release(self):
        if len(self._pool) < 4:
            return
        held = random.sample(self._pool, 3)
        now = datetime.now(timezone.utc)
        end = now + timedelta(minutes=5)
        with self._auth_post(
            "/api/reservations/",
            name="/api/reservations/ [create several]",
            catch_response=True,
            json={
                "device_ids": held,
                "purpose": f"load-test-{uuid.uuid4().hex[:8]}",
                "start_time": now.isoformat(),
                "end_time": end.isoformat(),
            },
        ) as resp:
            # The same expected contention outcomes as ReservationUser's creates.
            if resp.status_code in (201, 409, 422):
                resp.success()
            else:
                resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
                return
            if resp.status_code != 201:
                return
            res_id = resp.json()["id"]
        try:
            for _ in range(self.EDIT_ROUNDS):
                if self.stopping:
                    return
                held = self._swap_a_device(res_id, held)
                end = self._extend(res_id, end)
                self._read_reservation_list()
                gevent.sleep(self.ROUND_PAUSE_SECONDS)
        finally:
            self._auth_put(
                f"/api/reservations/{res_id}/release",
                name="/api/reservations/[id]/release",
            )

    def _swap_a_device(self, res_id: str, held: list) -> list:
        """One edit of the device set; the devices the reservation then holds."""
        added = random.choice([d for d in self._pool if d not in held])
        wanted = [*held[1:], added]
        with self._auth_patch(
            f"/api/reservations/{res_id}",
            name="/api/reservations/[id] [edit devices]",
            catch_response=True,
            json={"device_ids": wanted},
        ) as resp:
            made = self._judge_edit(resp, lambda row: set(row["device_ids"]) == set(wanted))
        return wanted if made else held

    def _extend(self, res_id: str, end: datetime) -> datetime:
        """One edit to a later end time; the reservation's end after it."""
        later = end + timedelta(minutes=1)
        with self._auth_patch(
            f"/api/reservations/{res_id}",
            name="/api/reservations/[id] [edit end time]",
            catch_response=True,
            json={"end_time": later.isoformat()},
        ) as resp:
            made = self._judge_edit(
                resp, lambda row: datetime.fromisoformat(row["end_time"]) == later
            )
        return later if made else end

    @staticmethod
    def _judge_edit(resp, shows_the_edit) -> bool:
        """Record one edit's answer; whether the edit was made."""
        if resp.status_code == 200:
            if shows_the_edit(resp.json()):
                resp.success()
                return True
            resp.failure("200, but the answer does not show the edit")
        elif _refused_for_a_held_device(resp):
            resp.request_meta["name"] = EDIT_REFUSED_NAME
            resp.success()
        else:
            resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
        return False


# The driver packages the default seed uploads through the API (seedtools/cli.py),
# so each one's archive is stored. A package another suite left listed may have
# no archive (its download answers 500), so the download task picks only these.
SEEDED_DRIVER_NAMES = frozenset(
    {
        "Network OS Management",
        "Endpoint Management",
        "L1 Switch Driver",
        "L2 Switch Driver",
        "Cisco 6509 L2 Driver",
    }
)


class InventoryBrowser(HerdUser):
    """Simulates users browsing inventory."""

    weight = 5
    wait_time = between(1, 2)

    # A budgeted row's p95 is judged only in a run with 21 requests of it or more, and
    # five runs in a row with fewer fail the unit tests (tests/load/p95_budgets.py). The
    # default 20 users hold five of these since ReservationEditor took a place (issue
    # #2230), so the weights of get_device_detail and list_topologies carry their rows.

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        self._device_ids = []
        resp = self._auth_get("/api/inventory/devices")
        if resp.status_code == 200:
            self._device_ids = [d["id"] for d in resp.json()["items"]]
        self._driver_ids = []
        resp = self._auth_get("/api/inventory/drivers", params={"limit": 500})
        if resp.status_code == 200:
            self._driver_ids = [
                d["id"] for d in resp.json()["items"] if d["name"] in SEEDED_DRIVER_NAMES
            ]

    @task(5)
    def list_devices(self):
        self._auth_get("/api/inventory/devices")

    @task(4)
    def get_device_detail(self):
        if self._device_ids:
            device_id = self._device_ids[0]
            self._auth_get(
                f"/api/inventory/devices/{device_id}", name="/api/inventory/devices/[id]"
            )

    @task(2)
    def list_templates(self):
        self._auth_get("/api/inventory/templates")

    @task(1)
    def download_driver(self):
        # Any signed-in user may download a package (INV-DRV-17). Concurrent
        # downloads share inventory's four storage threads (INV-DRV-22), so the
        # device reads above show whether they stay flat while downloads run. Only
        # the seed's own packages are picked (SEEDED_DRIVER_NAMES), so a 500 here
        # is a real storage failure.
        if self._driver_ids:
            self._auth_get(
                f"/api/inventory/drivers/{random.choice(self._driver_ids)}/download",
                name="/api/inventory/drivers/[id]/download",
            )

    @task(4)
    def list_topologies(self):
        # The Topologies page is the landing page after login; its default view.
        self._auth_get("/api/cabling/topologies", params={"limit": 50})

    @task(1)
    def search_topologies(self):
        # The list controls (issue #958): a filtered, counted, text-sorted query.
        self._auth_get(
            "/api/cabling/topologies",
            params={
                "search": random.choice(["lab", "demo", "topo", "x"]),
                "owner": random.choice(["all", "mine"]),
                "sort_by": random.choice(["name", "owner_name", "created_at", "updated_at"]),
                "sort_dir": random.choice(["asc", "desc"]),
                "limit": 50,
            },
            # One stats row for every parameter combination.
            name="/api/cabling/topologies [search, owner, sort]",
        )


class BulkExporter(HerdUser):
    """Simulates operators exporting inventory and topologies.

    Export is the read-heavy half of bulk import/export and the path most
    likely to be hit repeatedly during a migration. Import is intentionally not
    load-tested here: it writes rows and would pollute the stack's data set on
    every iteration. The exports below serialize the full device, template, and
    topology sets, so they are a useful stress signal for the serialization
    path under concurrency.
    """

    weight = 1
    wait_time = between(2, 5)

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)

    @task(3)
    def export_devices_json(self):
        self._auth_get("/api/inventory/devices/export", params={"format": "json"})

    @task(2)
    def export_devices_csv(self):
        self._auth_get("/api/inventory/devices/export", params={"format": "csv"})

    @task(2)
    def export_templates_json(self):
        self._auth_get("/api/inventory/templates/export", params={"format": "json"})

    @task(2)
    def export_topologies_json(self):
        self._auth_get("/api/cabling/topologies/export", params={"format": "json"})

    @task(1)
    def dry_run_device_import(self):
        # Dry-run writes nothing, so it is safe to repeat under load while still
        # exercising the parse, validate, and reference-resolution path.
        body = (
            '[{"name": "load-dry", "template_name": "no-such-template", '
            '"topology_type": "PHYSICAL", "status": "AVAILABLE", "field_data": {}}]'
        )
        self._auth_post(
            "/api/inventory/devices/import",
            params={"format": "json", "dry_run": "true"},
            files={"file": ("d.json", body, "application/json")},
        )


class RoutedTopologyValidator(HerdUser):
    """Exercises the L3 routing-intent validate pass under load (ADR 0014's
    Testing section promise; issue #34 phase 3 is when a slow validate first has
    a driven consequence, since execution now actually applies what validate
    approved).

    on_start looks for an existing Layer 3 Switch device among the seeded device
    pool and, if found, creates ONE small persistent topology wiring a DUT to it
    with one `data.l3` route (the shape validate parses, batch-fetches inventory
    for, and judges on every call), then every task iteration re-validates that
    same topology. If no Layer 3 Switch device is present (a stack seeded without
    `SEED_FRR=1`), the task is a safe no-op: this class deliberately never
    creates its own driver/template/device, since doing that per simulated user
    would pollute the stack the way BulkExporter's docstring warns import would.
    The route need not resolve `valid: true` to be useful load: an unconfigured
    or unattached switch still exercises the same inventory batch-fetch and
    per-route judgement path, just landing a different `invalid_routes` reason.
    """

    weight = 1
    wait_time = between(2, 5)

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        self._topology_id = None

        resp = self._auth_get("/api/inventory/devices", params={"limit": 200})
        if resp.status_code != 200:
            return
        items = resp.json().get("items", [])
        switch = next((d for d in items if d.get("connection_type") == "Layer 3 Switch"), None)
        if switch is None:
            return
        dut = next((d for d in items if d["id"] != switch["id"]), None)
        if dut is None:
            return

        canvas = {
            "nodes": [
                {"id": "nDut", "data": {"device": {"id": dut["id"]}}},
                {
                    "id": "nSwitch",
                    "data": {
                        "device": {"id": switch["id"]},
                        "l3": {
                            "routes": [
                                {
                                    "destination": "10.250.0.0/24",
                                    "next_hop": "10.250.0.1",
                                    "interface": "eth0",
                                }
                            ]
                        },
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "nDut",
                    "target": "nSwitch",
                    "data": {"layer": "L1", "isProposal": False},
                }
            ],
        }
        create = self._auth_post(
            "/api/cabling/topologies", json={"name": f"load-l3-validate-{uuid.uuid4().hex[:8]}"}
        )
        if create.status_code != 201:
            return
        self._topology_id = create.json()["id"]
        self._auth_put(
            f"/api/cabling/topologies/{self._topology_id}",
            json={"canvas_data": canvas},
            name="/api/cabling/topologies/[id] [routed canvas]",
        )

    def on_stop(self):
        if self._topology_id:
            self._auth_delete(
                f"/api/cabling/topologies/{self._topology_id}", name="/api/cabling/topologies/[id]"
            )

    @task
    def validate_routed_topology(self):
        if not self._topology_id:
            return
        self._auth_post(
            f"/api/cabling/topologies/{self._topology_id}/validate",
            name="/api/cabling/topologies/[id]/validate",
        )


class NotificationUser(HerdUser):
    """Simulates the notification read path and preference updates.

    The bell polls unread-count and the list on an interval, so those reads are
    the hottest in the notifications service; the preferences proxy is the write
    path the /settings channel toggles drive. Outbound channels default off, so
    flipping them here only round-trips the preference, no transport fires.
    """

    weight = 2
    wait_time = between(1, 3)

    # The profile task (issue #1252) alternates the shared load account's
    # full_name between its original value and this marker. Several instances
    # share one account, so an instance that starts while another holds the
    # marker takes the username (the default name) as the original instead.
    LOAD_PROFILE_NAME = "HERD load test profile"

    def on_start(self):
        self._login(USER_EMAIL, USER_PASSWORD)
        self._toggle = False
        self._profile_flip = False
        self._original_full_name = None
        resp = self._auth_get("/api/auth/me")
        if resp.status_code == 200:
            me = resp.json()
            name = me.get("full_name")
            self._original_full_name = (
                me.get("username") if not name or name == self.LOAD_PROFILE_NAME else name
            )

    def on_stop(self):
        if self._original_full_name:
            self._auth_patch("/api/auth/me/profile", json={"full_name": self._original_full_name})

    @task(8)
    def unread_count(self):
        self._auth_get("/api/notifications/notifications/unread-count")

    @task(3)
    def list_notifications(self):
        self._auth_get(
            "/api/notifications/notifications",
            params={"limit": 50, "offset": 0},
        )

    @task(1)
    def update_preferences(self):
        # Alternate the email channel opt-in so each call is a real write.
        self._toggle = not self._toggle
        self._auth_put(
            "/api/notifications/notifications/preferences",
            json={
                "channels": {
                    "in_app": True,
                    "email": self._toggle,
                    "chat": False,
                    "webhook": False,
                },
                "events": {"reservation.expiring_soon": True},
            },
        )

    @task(1)
    def update_profile(self):
        # The Settings page's profile write: read /me, then PATCH the caller's
        # own profile, alternating between two names so each call is a real
        # write. A single-row update, so this smokes the path, not capacity.
        if not self._original_full_name:
            return
        self._auth_get("/api/auth/me")
        self._profile_flip = not self._profile_flip
        name = self.LOAD_PROFILE_NAME if self._profile_flip else self._original_full_name
        self._auth_patch("/api/auth/me/profile", json={"full_name": name})


class ACLChecker(HerdUser):
    """Simulates ACL permission checks."""

    weight = 2
    wait_time = between(1, 3)

    def on_start(self):
        self._login(USER_EMAIL, USER_PASSWORD)
        self._user_id = None
        self._device_ids = []

        # Get user ID
        resp = self._auth_get("/api/auth/me")
        if resp.status_code == 200:
            self._user_id = resp.json()["id"]

        # Cache device IDs
        resp = self._auth_get("/api/inventory/devices")
        if resp.status_code == 200:
            self._device_ids = [d["id"] for d in resp.json()["items"][:4]]

    # Over half of this class's requests: its row is budgeted, and the tasks added beside
    # it had brought it down to 16 requests in a nightly (issue #2230).
    @task(7)
    def batch_check(self):
        if not self._user_id or not self._device_ids:
            return
        self._auth_post(
            "/api/acl/check/batch",
            json={
                "user_id": self._user_id,
                "resource_type": "device",
                "resource_ids": self._device_ids,
                "permission": "view",
            },
        )

    @task(2)
    def read_device_names(self):
        # The one batch read a regular user's reservation screen sends for the
        # device names its DUT-only list lacks (issue #2141, RES-VIEW-5); the
        # visibility resolution and the read by id are what the server does for it.
        if not self._device_ids:
            return
        self._auth_post(
            "/api/inventory/devices/batch",
            json={"device_ids": self._device_ids},
            name="/api/inventory/devices/batch [names a page lacks]",
        )

    @task(2)
    def read_device_cables(self):
        """One device's cables with the name at each end (issue #2154, TOPO-CONN-15), as
        a regular user: what the device page, an expanded Inventory row, and a
        reservation's Inventory tab send once each. Cabling resolves the caller's
        visibility and asks inventory for the names in one batch read."""
        if not self._device_ids:
            return
        self._auth_get(
            f"/api/cabling/connections?device_id={random.choice(self._device_ids)}&limit=500",
            name="/api/cabling/connections [one device's cables]",
        )

    @task(2)
    def single_check(self):
        if not self._user_id or not self._device_ids:
            return
        self._auth_post(
            "/api/acl/check",
            json={
                "user_id": self._user_id,
                "resource_type": "device",
                "resource_id": self._device_ids[0],
                "permission": "view",
            },
        )


class BulkConnectionAdmin(HerdUser):
    """Exercises POST /connections/bulk, the admin-only bulk cable-create path.

    Every iteration posts a small batch (2-5 pairs) built from a cached pool
    of seeded device ids, then deletes every row the batch actually created
    (one DELETE /connections/{id} per row) so the stack's connection count
    stays flat instead of growing without bound across a run. Port names are
    generated fresh per call (cabling has no port-existence check and rows
    are not deduplicated, see services/cabling/app/services/connection_service.py),
    so this never collides with real cabling nor with a previous iteration's
    rows still in flight.

    The endpoint validates every row before inserting anything and always
    returns 200 with a per-row report; a rejected row (e.g. the self-loop
    guard, or a 503 batch-wide abort if inventory's device-group check is
    momentarily unreachable) is a legitimate outcome under concurrency, not a
    load-test failure, matching create_and_release's treatment of 409/422
    above. Only a transport error or an unexpected status is a real problem.
    """

    weight = 1
    wait_time = between(2, 5)

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        self._device_ids = []
        resp = self._auth_get("/api/inventory/devices", params={"limit": 50})
        if resp.status_code == 200:
            self._device_ids = [d["id"] for d in resp.json()["items"]]

    @task
    def bulk_create_and_cleanup(self):
        if len(self._device_ids) < 2:
            return
        batch_size = random.randint(2, 5)
        items = []
        for _ in range(batch_size):
            device_a, device_b = random.sample(self._device_ids, 2)
            suffix = uuid.uuid4().hex[:8]
            items.append(
                {
                    "device_a_id": device_a,
                    "port_a": f"load-{suffix}-a",
                    "device_b_id": device_b,
                    "port_b": f"load-{suffix}-b",
                    "connection_type": "ethernet",
                }
            )
        with self._auth_post(
            "/api/cabling/connections/bulk",
            name="/api/cabling/connections/bulk",
            catch_response=True,
            json={"items": items},
        ) as resp:
            # 503 is the documented batch-wide fail-closed outcome when
            # inventory's device-group boundary check is momentarily
            # unreachable (see create_connections_bulk's docstring); count it
            # as load, not failure, same as the 409/422 contention above.
            if resp.status_code not in (200, 503):
                resp.failure(f"unexpected {resp.status_code}: {resp.text[:200]}")
                return
            if resp.status_code != 200:
                resp.success()
                return
            body = resp.json()
            if not {"created", "rejected", "rows"} <= body.keys():
                resp.failure(f"malformed ConnectionBulkReport: {body}")
                return
            if body["created"] + body["rejected"] != len(items):
                resp.failure(
                    f"created+rejected ({body['created']}+{body['rejected']}) "
                    f"!= submitted ({len(items)})"
                )
                return
            resp.success()
            created_ids = [
                row["connection_id"] for row in body["rows"] if row["status"] == "created"
            ]
        for connection_id in created_ids:
            self._auth_delete(
                f"/api/cabling/connections/{connection_id}",
                name="/api/cabling/connections/[id]",
            )


class DeviceConfigUser(HerdUser):
    """Exercises the device-configuration read and write paths (issue #1100).

    on_start picks a `Management` device template (the only connection type whose
    versions are pushed, CFG-GATE-1) whose driver's config schema, read through
    inventory's proxy, comes from the registry (`source` `registry`, CFG-SCHEMA-9):
    the version bodies below use the registry's vocabulary, and a driver that
    publishes its own schema replaces it (CFG-SCHEMA-6; frr_mgmt accepts only
    `commands`), so such a template is skipped. Templates are tried in the order the
    template list answers, newest first. It then creates ONE device of its own from
    that template, filling the template's required fields with inert placeholders (a
    documentation address, 192.0.2.10, for an `ip` field); on_stop deletes it, which
    removes every version this user wrote (CFG-VER-15). Seeded devices are never
    written to. The tasks list and create config versions on that device (each create
    validates the config against the schema, CFG-VER-3), read one back, diff the two
    newest, read the driver's config schema, and list the device's apply jobs. It
    never applies or schedules: a push would reach execution and a driver, which is
    not what this load measures.

    With no such template, nothing is created and every task does nothing. A refused
    device create is recorded as a locust failure on
    `/api/inventory/devices [config load device]` (so the run exits 1), and every task
    then does nothing. The device is AVAILABLE, so a `ReservationUser` can book it; a
    delete refused with 409 `device_in_use` cancels the reservations the answer lists
    and tries once more, and a delete that still fails is a locust failure and a
    logged warning naming the device. A run killed before on_stop leaves its
    `load-cfg-` device behind; delete it by name.
    """

    weight = 1
    wait_time = between(1, 3)

    def on_start(self):
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        self._device_id = None
        self._driver_id = None
        self._version_ids = []

        resp = self._auth_get(
            "/api/inventory/templates",
            params={"limit": 200},
            name="/api/inventory/templates [config load template pick]",
        )
        if resp.status_code != 200:
            return
        template = None
        for candidate in resp.json().get("items", []):
            if not (
                candidate.get("template_type") == "device"
                and candidate.get("connection_type") == "Management"
                and candidate.get("driver_id")
            ):
                continue
            schema = self._auth_get(
                f"/api/inventory/drivers/{candidate['driver_id']}/config-schema",
                name="/api/inventory/drivers/[id]/config-schema [config load template pick]",
            )
            if schema.status_code == 200 and schema.json().get("source") == "registry":
                template = candidate
                break
        if template is None:
            return
        create = self._auth_post(
            "/api/inventory/devices",
            name="/api/inventory/devices [config load device]",
            json={
                "name": f"load-cfg-{uuid.uuid4().hex[:8]}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": self._placeholder_fields(template),
            },
        )
        if create.status_code != 201:
            return
        self._device_id = create.json()["id"]
        self._driver_id = template["driver_id"]

    @staticmethod
    def _placeholder_fields(template: dict) -> dict:
        """Inert values for the template's required fields; nothing ever connects."""
        values = {}
        for section in template.get("sections") or []:
            for field in section.get("fields") or []:
                if not field.get("required"):
                    continue
                kind = field.get("type")
                if field.get("options"):
                    values[field["key"]] = field["options"][0]
                elif kind == "number":
                    values[field["key"]] = 1
                elif kind == "boolean":
                    values[field["key"]] = False
                elif field["key"] == "ip":
                    values[field["key"]] = "192.0.2.10"
                else:
                    values[field["key"]] = "load"
        return values

    def on_stop(self):
        if not self._device_id:
            return
        path = f"/api/inventory/devices/{self._device_id}"
        name = "/api/inventory/devices/[id] [config load device]"
        with self._auth_delete(path, name=name, catch_response=True) as resp:
            blocking = self._blocking_reservation_ids(resp)
            if resp.status_code == 204:
                return
            if blocking is None:
                resp.failure(f"device delete answered {resp.status_code}: {resp.text[:200]}")
                logger.warning(
                    "DeviceConfigUser could not delete its device %s: HTTP %s",
                    self._device_id,
                    resp.status_code,
                )
                return
            # A ReservationUser booked this AVAILABLE device; not a load failure.
            resp.success()
        for reservation_id in blocking:
            self._auth_delete(
                f"/api/reservations/{reservation_id}",
                name="/api/reservations/[id] [config load device release]",
            )
        with self._auth_delete(path, name=name, catch_response=True) as retry:
            if retry.status_code != 204:
                retry.failure(f"device delete answered {retry.status_code}: {retry.text[:200]}")
                logger.warning(
                    "DeviceConfigUser could not delete its device %s after cancelling "
                    "reservations %s: HTTP %s; delete it by hand",
                    self._device_id,
                    blocking,
                    retry.status_code,
                )

    @staticmethod
    def _blocking_reservation_ids(resp) -> list | None:
        """The reservation ids of a 409 `device_in_use` answer, else None."""
        if resp.status_code != 409:
            return None
        try:
            detail = resp.json().get("detail")
        except ValueError:
            return None
        if not isinstance(detail, dict) or detail.get("error") != "device_in_use":
            return None
        ids = detail.get("reservation_ids")
        if not isinstance(ids, list) or not ids:
            return None
        return [str(i) for i in ids]

    @task(4)
    def list_versions(self):
        if not self._device_id:
            return
        self._auth_get(
            f"/api/inventory/devices/{self._device_id}/config-versions",
            name="/api/inventory/devices/[id]/config-versions",
        )

    @task(2)
    def create_version(self):
        if not self._device_id:
            return
        resp = self._auth_post(
            f"/api/inventory/devices/{self._device_id}/config-versions",
            name="/api/inventory/devices/[id]/config-versions [create]",
            # The registry's Management vocabulary (CFG-SCHEMA-1).
            json={
                "config": {
                    "hostname": f"load-{uuid.uuid4().hex[:8]}",
                    "vlan": random.randint(1, 4094),
                },
                "description": "load test",
            },
        )
        if resp.status_code == 201:
            self._version_ids.append(resp.json()["id"])

    @task(2)
    def read_version(self):
        if not self._device_id or not self._version_ids:
            return
        self._auth_get(
            f"/api/inventory/devices/{self._device_id}/config-versions/"
            f"{random.choice(self._version_ids)}",
            name="/api/inventory/devices/[id]/config-versions/[vid]",
        )

    @task(1)
    def diff_versions(self):
        if not self._device_id or len(self._version_ids) < 2:
            return
        self._auth_get(
            f"/api/inventory/devices/{self._device_id}/config-versions/diff",
            name="/api/inventory/devices/[id]/config-versions/diff",
            params={"from": self._version_ids[-2], "to": self._version_ids[-1]},
        )

    @task(2)
    def read_config_schema(self):
        if not self._driver_id:
            return
        self._auth_get(
            f"/api/inventory/drivers/{self._driver_id}/config-schema",
            name="/api/inventory/drivers/[id]/config-schema",
        )

    @task(2)
    def list_apply_jobs(self):
        if not self._device_id:
            return
        self._auth_get(
            f"/api/inventory/devices/{self._device_id}/apply-jobs",
            name="/api/inventory/devices/[id]/apply-jobs",
        )


class LoginLimitProbe(HerdUser):
    """One user that floods wrong-password logins from this host (IAM-LOGIN-7).

    It waits LOGIN_PROBE_DELAY_SECONDS first, so every other user (spawned at
    `make test-load`'s 5 a second) has signed in, then sends logins for an
    unknown account until auth answers 429, and keeps going for
    LOGIN_PROBE_LIMITED_SECONDS. Every answer must be the 401 a judged attempt
    gets or a 429 with a whole-second Retry-After; anything else, a 5xx or a 503
    from the hashing pool included, is a failure, and locust then exits 1.

    What it shows: a single source flooding the login is cut to its allowance
    with refusals that cost auth nothing, and the other users' requests, in the
    same report, carry on beside it. After it stops, the host's allowance
    refills over the rest of the run (a minute with the defaults), so a test
    suite started right after `make test-load` may still meet a 429 for a short
    while.
    """

    fixed_count = 1
    wait_time = constant(0.05)

    LOGIN_PROBE_DELAY_SECONDS = 15
    LOGIN_PROBE_LIMITED_SECONDS = 5

    def on_start(self):
        gevent.sleep(self.LOGIN_PROBE_DELAY_SECONDS)
        self._limited_since = None
        self._done = False

    @task
    def flood(self):
        if self._done:
            return
        with self.client.post(
            "/api/auth/login",
            json={"email": f"load-probe-{uuid.uuid4().hex[:12]}@herd.dev", "password": "wrong"},
            verify=False,
            catch_response=True,
        ) as resp:
            if _login_limited(resp) is not None:
                if self._limited_since is None:
                    self._limited_since = time.monotonic()
                elif time.monotonic() - self._limited_since > self.LOGIN_PROBE_LIMITED_SECONDS:
                    self._done = True
            elif resp.status_code == 401:
                resp.success()
            else:
                resp.failure(f"HTTP {resp.status_code}, expected 401 or 429")


# The request body limit every service applies (issue #1466, OPS-VALID-9); a run
# against a stack with another MAX_REQUEST_BODY_BYTES reads it from the environment
# or the repo-root .env, like the stack does.
MAX_REQUEST_BODY_BYTES = int(os.getenv("MAX_REQUEST_BODY_BYTES") or 256 * 1024)

# One JSON route per service, through the gateway, none of them a route that takes a
# larger body (OPS-VALID-10; the AI commit does since issue #1484): each would parse its
# body before its authentication runs.
OVERSIZED_BODY_ROUTES = (
    ("POST", "/api/acl/grants"),
    ("POST", "/api/ai/templates/suggest-identity"),
    ("POST", "/api/auth/groups"),
    ("POST", "/api/cabling/topologies"),
    ("PUT", "/api/config/settings"),
    ("POST", "/api/execution/device-check"),
    ("POST", "/api/inventory/devices"),
    ("PUT", "/api/notifications/notifications/preferences"),
    ("PATCH", "/api/reservations/00000000-0000-0000-0000-000000000000"),
    ("POST", "/api/secrets/secrets"),
    ("PUT", "/api/user-profile/preferences"),
    ("POST", "/api/v1/webhooks"),
)


class OversizedBodySender(HerdUser):
    """One user that sends request bodies one byte over the limit, beside the others.

    It never signs in, so it costs no login attempts. Each task sends a body of
    MAX_REQUEST_BODY_BYTES + 1 bytes that is not JSON to one route of every
    service in turn, half the time with a Content-Length (refused before the
    service reads a byte) and half the time chunked (refused when the count passes
    the limit). Every answer must be 413 with the one `body_too_large` item naming
    the limit; any other answer (a 401, which would mean authentication ran first,
    a 422, which would mean the body was parsed, a 5xx, a timeout) is a recorded
    failure and the run exits 1.

    What it shows: each refusal costs the service a few chunks of reading, not a
    parse, so the other users' latencies in the same report stay where they are
    without it (compare a run that names the other classes on the command line,
    leaving this one out).
    """

    fixed_count = 1
    wait_time = between(1, 2)

    _body = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    _expected = {
        "detail": [
            {
                "type": "body_too_large",
                "loc": ["body"],
                "msg": f"Request body is larger than {MAX_REQUEST_BODY_BYTES} bytes",
            }
        ]
    }

    def on_start(self):
        self._next = 0

    def _chunks(self):
        step = 256 * 1024
        for start in range(0, len(self._body), step):
            yield self._body[start : start + step]

    @task
    def send_oversized_body(self):
        method, path = OVERSIZED_BODY_ROUTES[self._next % len(OVERSIZED_BODY_ROUTES)]
        chunked = (self._next // len(OVERSIZED_BODY_ROUTES)) % 2 == 1
        self._next += 1
        name = f"{path} [413 over the body limit{', chunked' if chunked else ''}]"
        with self.client.request(
            method,
            path,
            data=self._chunks() if chunked else self._body,
            headers={"content-type": "application/json"},
            verify=False,
            name=name,
            catch_response=True,
        ) as resp:
            if resp.status_code != 413:
                resp.failure(f"HTTP {resp.status_code}, expected 413")
                return
            try:
                body = resp.json()
            except ValueError:
                resp.failure("413 without a JSON body")
                return
            if body != self._expected:
                resp.failure("413 body is not the one body_too_large item")
            else:
                resp.success()


# What a large-JSON route adds to the limit (herd_common.validation_errors
# LARGE_JSON_BODY_BYTES, issue #1484); the canvas saves below sit between the two.
LARGE_JSON_BODY_BYTES = 4 * 1024 * 1024
LARGE_CANVAS_BYTES = MAX_REQUEST_BODY_BYTES + LARGE_JSON_BODY_BYTES // 4


# The body's `expected_revision` (TOPO-EDIT-7, issue #1813) is a right-aligned number
# in a field this wide (JSON allows the leading blanks), so each save names the
# revision the last answer gave without changing the body's size.
_REVISION_WIDTH = 10


def _large_canvas(size: int) -> bytes:
    """A canvas PUT body of exactly `size` bytes: network element nodes (stored as sent)
    whose descriptive attrs carry realistic text, the last one padded to the size, and
    a blank `expected_revision` field that `_naming_revision` fills in."""

    def node(i: int) -> dict:
        return {
            "id": f"n-{i}",
            "type": "networkElementNode",
            "position": {"x": 40 * (i % 50), "y": 40 * (i // 50)},
            "data": {
                "element": {
                    "id": str(uuid.UUID(int=i)),
                    "element_type": "vlan_segment",
                    "label": f"VLAN {100 + i}",
                    "attrs": {"description": "lab segment " * 40},
                }
            },
        }

    def encode(nodes: list) -> str:
        canvas = json.dumps({"canvas_data": {"nodes": nodes, "edges": []}}, separators=(",", ":"))
        return canvas[:-1] + ',"expected_revision":' + " " * _REVISION_WIDTH + "}"

    per_node = len(json.dumps(node(10_000), separators=(",", ":"))) + 1
    nodes = [node(i) for i in range(max(size // per_node - 1, 1))]
    while len(encode(nodes)) > size:
        nodes.pop()
    nodes[-1]["data"]["element"]["attrs"]["description"] += "x" * (size - len(encode(nodes)))
    body = encode(nodes).encode()
    assert len(body) == size
    return body


def _naming_revision(body: bytes, revision: int) -> bytes:
    """`body` with its blank `expected_revision` field set to `revision`, same size."""
    return body[: -(_REVISION_WIDTH + 1)] + f"{revision:>{_REVISION_WIDTH}}".encode() + b"}"


def _refused_save_revision(resp) -> int | None:
    """The `current_revision` of a save's 409 `topology_changed` (TOPO-EDIT-7), or None
    for any other answer. Only a whole number from 0 that fits `_REVISION_WIDTH` is
    taken, so the next body keeps its size."""
    if resp.status_code != 409:
        return None
    try:
        detail = resp.json()["detail"]
        revision = detail["current_revision"] if detail["error"] == "topology_changed" else None
    except (ValueError, KeyError, TypeError):
        return None
    if type(revision) is not int or not 0 <= revision < 10**_REVISION_WIDTH:
        return None
    return revision


class LargeCanvasSaver(HerdUser):
    """Saves a canvas larger than the default limit to a large-JSON route, beside
    OversizedBodySender (issue #1484).

    on_start signs in once and creates one topology; each task saves the same canvas,
    MAX_REQUEST_BODY_BYTES plus a quarter of the large-JSON allowance (1310720 bytes at
    the defaults), to
    `PUT /api/cabling/topologies/{id}`, naming the revision the last answer gave
    (TOPO-EDIT-7). Every save must answer 200; a 413 means the
    route lost its mark, and anything else fails the run too. A 409 `topology_changed`
    (a save cabling stored whose answer was lost) is a failure too, and its
    `current_revision` is named by the next save, so one lost answer fails one request
    rather than every later one. The canvas does not
    change between saves, so after the first save no version row is written: the load
    is the parse and the compare, not storage. on_stop deletes the topology.

    What it sends: network element nodes (`networkElementNode`, about 700 bytes each
    with their descriptive `attrs`, about 1,880 of them) and no edges, which cabling
    stores as sent and which need no seeded device. It is not the editor's device-node
    shape (`services/cabling/tests/test_request_body_limit.py` pins that one); the
    body limit judges bytes, not shape, so the save costs the same parse.

    What it shows: its latency next to OversizedBodySender's refusals, and, in a run
    that leaves the sender out (name the other classes on the command line), how much
    those refusals cost a legitimate large save.
    """

    fixed_count = 1
    wait_time = between(2, 4)

    _body = _large_canvas(LARGE_CANVAS_BYTES)

    def on_start(self):
        self._topology_id = None
        self._revision = 0
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        if not self.access_token:
            return
        resp = self._auth_post(
            "/api/cabling/topologies", json={"name": f"load-large-canvas-{uuid.uuid4().hex[:8]}"}
        )
        if resp.status_code == 201:
            self._topology_id = resp.json()["id"]
            self._revision = resp.json()["revision"]

    def on_stop(self):
        if self._topology_id:
            self._auth_delete(
                f"/api/cabling/topologies/{self._topology_id}", name="/api/cabling/topologies/[id]"
            )

    @task
    def save_large_canvas(self):
        if not self._topology_id:
            return
        # Each save names the revision the last answer gave (TOPO-EDIT-7): this user
        # is the topology's only writer, so a 409 here is a failure like any other,
        # whose current_revision the next save names.
        with self.client.put(
            f"/api/cabling/topologies/{self._topology_id}",
            data=_naming_revision(self._body, self._revision),
            headers={**self.headers, "content-type": "application/json"},
            verify=False,
            name="/api/cabling/topologies/[id] [large canvas save]",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                self._revision = resp.json()["revision"]
                resp.success()
            else:
                refused_at = _refused_save_revision(resp)
                if refused_at is not None:
                    self._revision = refused_at
                resp.failure(f"HTTP {resp.status_code}, expected 200 for a large canvas save")


# --- slow driver calls (issue #2386) ---------------------------------------------
#
# A run of its own, `make test-load-slow-drivers`, and never part of the default mix: its
# one user keeps execution's worker threads busy for the whole run, which would move the
# times the p95 budgets of `make test-load` were derived from. Its rows therefore have no
# budget; `_slow_drivers_quitting` judges the one that matters against a fixed limit.

SLOW_DRIVERS_SELECTOR_ENV = "HERD_LOAD_SLOW_DRIVERS"
SLOW_DRIVERS_LOAD = os.getenv(SLOW_DRIVERS_SELECTOR_ENV) == "1"
# More at once than execution's pool holds (DB_POOL_SIZE 5 + DB_MAX_OVERFLOW 10).
SLOW_CALLS_AT_ONCE = 30
SLOW_CALL_SECONDS = 2
SLOW_SETUP_ROW = "/api/inventory [slow driver setup]"
SLOW_CALL_ROW = "/api/execution/execute [slow driver call]"
BESIDE_SLOW_CALLS_ROW = "/api/execution/runs [beside slow driver calls]"
# Under the length of one call, which a list that waited for a connection would take.
BESIDE_SLOW_CALLS_P95_MS = 1000

_SLOW_DRIVER = f"""import time


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {{"success": True}}

    def logout(self):
        return {{"success": True}}

    def status(self):
        time.sleep({SLOW_CALL_SECONDS})
        return {{"reachable": True}}

    def backup(self):
        return {{"success": True}}

    def configure(self, **config):
        return {{"success": True}}
""".encode()


def _slow_driver_package() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(_SLOW_DRIVER)
        tf.addfile(info, io.BytesIO(_SLOW_DRIVER))
    return buf.getvalue()


class SlowDriverCaller(HerdUser):
    """Sends SLOW_CALLS_AT_ONCE `status` calls at once to one device of its own, whose
    driver takes SLOW_CALL_SECONDS to answer, and lists runs until all have answered.

    Abstract unless HERD_LOAD_SLOW_DRIVERS=1 (see the section comment above). on_start
    creates the driver, a template, and the device; on_stop deletes them. A call that does
    not end `SUCCESS` fails the run: its result was lost.
    """

    abstract = not SLOW_DRIVERS_LOAD
    fixed_count = 1
    wait_time = constant(0)

    def _create(self, path: str, **kwargs) -> str | None:
        resp = self._auth_post(path, name=SLOW_SETUP_ROW, **kwargs)
        return resp.json()["id"] if resp.status_code == 201 else None

    def on_start(self):
        self._made = []
        self._device_id = None
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        suffix = uuid.uuid4().hex[:8]
        driver_id = self._create(
            "/api/inventory/drivers",
            files={"file": ("slow.tar.gz", _slow_driver_package(), "application/gzip")},
            data={"name": f"load-slow-{suffix}", "connection_type": "Management"},
        )
        if driver_id is None:
            return
        self._made.append(f"/api/inventory/drivers/{driver_id}")
        field = {"key": "model", "label": "Model", "type": "string"}
        template_id = self._create(
            "/api/inventory/templates",
            json={
                "name": f"load-slow-tpl-{suffix}",
                "template_type": "device",
                "driver_id": driver_id,
                "vendor": "Load",
                "model": "Slow",
                "sections": [{"name": "General", "fields": [field]}],
            },
        )
        if template_id is None:
            return
        self._made.append(f"/api/inventory/templates/{template_id}")
        self._device_id = self._create(
            "/api/inventory/devices",
            json={
                "name": f"load-slow-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "load"},
            },
        )
        if self._device_id is not None:
            self._made.append(f"/api/inventory/devices/{self._device_id}")

    def on_stop(self):
        for path in reversed(self._made):
            self._auth_delete(path, name=SLOW_SETUP_ROW)

    def _slow_call(self):
        with self._auth_post(
            "/api/execution/execute",
            name=SLOW_CALL_ROW,
            catch_response=True,
            json={
                "device_id": self._device_id,
                "action": "status",
                "user_id": str(uuid.uuid4()),
            },
        ) as resp:
            if resp.status_code == 201 and resp.json()["status"] == "SUCCESS":
                resp.success()
            else:
                resp.failure(f"HTTP {resp.status_code}, expected 201 SUCCESS: {resp.text[:200]}")

    @task
    @finish_when_stopped
    def list_runs_beside_slow_calls(self):
        if self._device_id is None:
            gevent.sleep(1)
            return
        calls = [gevent.spawn(self._slow_call) for _ in range(SLOW_CALLS_AT_ONCE)]
        while not all(call.ready() for call in calls):
            self._auth_get(
                "/api/execution/runs",
                params={"device_id": self._device_id},
                name=BESIDE_SLOW_CALLS_ROW,
            )
            gevent.sleep(0.2)


def slow_drivers_problem(stats) -> str | None:
    """Why a slow-driver run failed beyond its request failures, or None."""
    calls, lists = stats.get(SLOW_CALL_ROW, "POST"), stats.get(BESIDE_SLOW_CALLS_ROW, "GET")
    if calls.num_requests < SLOW_CALLS_AT_ONCE or not lists.num_requests:
        return f"{calls.num_requests} slow calls and {lists.num_requests} run lists: none judged"
    p95 = lists.get_response_time_percentile(0.95)
    if p95 > BESIDE_SLOW_CALLS_P95_MS:
        return (
            f"{BESIDE_SLOW_CALLS_ROW}: p95 {p95:.0f} ms over {lists.num_requests} requests, "
            f"limit {BESIDE_SLOW_CALLS_P95_MS} ms"
        )
    return None


@events.quitting.add_listener
def _slow_drivers_quitting(environment, **kwargs):
    if not SLOW_DRIVERS_LOAD:
        return
    problem = slow_drivers_problem(environment.stats)
    if problem is not None:
        logger.error("Slow driver load failed: %s", problem)
        environment.process_exit_code = 1


# --- device plans (issues #2592, #2608, and #2622) ------------------------------------
#
# A run of its own, `make test-load-device-plans`, for the reason of the section above: each
# round creates and deletes 1100 devices, which would move the times the p95 budgets of
# `make test-load` were derived from. Its rows have no budget; `_device_plans_quitting`
# judges them against fixed limits. It needs a stack on the AI mock, whose
# `herd-ai-mock:slow` directive holds an answer back; the tables bring their own mapping, so
# no model is asked for them.

DEVICE_PLANS_SELECTOR_ENV = "HERD_LOAD_DEVICE_PLANS"
DEVICE_PLANS_LOAD = os.getenv(DEVICE_PLANS_SELECTOR_ENV) == "1"
# More at once than ai-orchestrator's pool holds (DB_POOL_SIZE 5 + DB_MAX_OVERFLOW 10).
SLOW_DRAFTS_AT_ONCE = 30
SLOW_DRAFT_SECONDS = 3
PLANNED_DEVICES = 50
PLANS_PATH = "/api/ai/admin/plans"
PLAN_SETUP_ROW = "/api/inventory [device plan setup]"
SLOW_DRAFT_ROW = "/api/ai/admin/plans [slow draft]"
BESIDE_DRAFTS_ROW = "/api/ai/quota [beside slow drafts]"
DRAFT_50_ROW = "/api/ai/admin/plans [50 devices]"
CONFIRM_50_ROW = "/api/ai/admin/plans/[id]/confirm [50 devices]"
BESIDE_CONFIRM_ROW = "/api/inventory/devices [beside a plan confirm]"
TABLE_DEVICES = 500
TABLE_PATH = f"{PLANS_PATH}/table"
# As many plans as the longest page of the list holds, each of TABLE_DEVICES rows.
LISTED_PLANS = 100
LIST_READS = 30
DRAFT_500_ROW = "/api/ai/admin/plans/table [500 devices]"
CONFIRM_500_ROW = "/api/ai/admin/plans/[id]/confirm [500 devices]"
BESIDE_TABLE_ROW = "/api/inventory/devices [beside a table of 500]"
LIST_100_ROW = "/api/ai/admin/plans [100 plans of 500 devices]"
TEMPLATE_PATH = f"{PLANS_PATH}/template"
# As many as a proposal holds at the most (AI-NEW-3).
TEMPLATE_SECTIONS, TEMPLATE_FIELDS = 10, 60
PLAN_TEMPLATE_ROW = "/api/ai/admin/plans/template [60 fields]"
CONFIRM_TEMPLATE_ROW = "/api/ai/admin/plans/[id]/confirm [a template]"
# Devices on a template of TEMPLATE_FIELDS fields that the same plan creates: the two steps of
# the confirm, with the read of the template between them.
ON_PLANNED_50_ROW = "/api/ai/admin/plans/[id]/devices [50 devices]"
CONFIRM_BOTH_50_ROW = "/api/ai/admin/plans/[id]/confirm [a template and 50 devices]"
ON_PLANNED_500_ROW = "/api/ai/admin/plans/table [500 devices on a planned template]"
CONFIRM_BOTH_500_ROW = "/api/ai/admin/plans/[id]/confirm [a template and 500 devices]"
# PLANNED_GROUPS new groups for those devices, which a plan can hold at most, and the confirm of
# all three parts: twelve requests to inventory that write, one after the other.
PLANNED_GROUPS = 5
PLAN_GROUPS_ROW = "/api/ai/admin/plans/[id]/groups [5 groups of 500 devices]"
CONFIRM_ALL_ROW = "/api/ai/admin/plans/[id]/confirm [a template, 500 devices, and 5 groups]"
# (method, row): the p95 the run fails above, in ms.
DEVICE_PLAN_LIMITS_MS = {
    ("GET", BESIDE_DRAFTS_ROW): 1000,
    ("POST", CONFIRM_50_ROW): 5000,
    ("GET", BESIDE_CONFIRM_ROW): 1000,
    ("POST", DRAFT_500_ROW): 30000,
    ("POST", CONFIRM_500_ROW): 30000,
    ("GET", BESIDE_TABLE_ROW): 1000,
    ("GET", LIST_100_ROW): 1000,
    # Found: 56 and 80 ms (2027-01-01).
    ("POST", PLAN_TEMPLATE_ROW): 300,
    ("POST", CONFIRM_TEMPLATE_ROW): 300,
    # Found: 639, 3487, and 5154 ms (2027-01-02).
    ("POST", CONFIRM_BOTH_50_ROW): 2500,
    ("POST", ON_PLANNED_500_ROW): 13000,
    ("POST", CONFIRM_BOTH_500_ROW): 18000,
    # Found: 2700 and 5663 ms (2027-01-02).
    ("POST", PLAN_GROUPS_ROW): 9500,
    ("POST", CONFIRM_ALL_ROW): 20000,
}


class DevicePlanner(HerdUser):
    """Sends SLOW_DRAFTS_AT_ONCE drafts whose model answers after SLOW_DRAFT_SECONDS and
    reads the caller's quota until all are done; then drafts PLANNED_DEVICES devices and
    confirms them, listing devices meanwhile, and deletes them; then the same with
    TABLE_DEVICES devices from a table, listing devices beside the draft too; then plans a new
    template of TEMPLATE_FIELDS fields, confirms it beside the same lists, and deletes it; then
    both kinds of devices again, each on such a template that the same confirm creates; then a
    table on such a template once more, with PLANNED_GROUPS new groups for its devices.

    Abstract unless HERD_LOAD_DEVICE_PLANS=1 (see the section comment above). on_start
    creates a driver and a template with no password field, which on_stop deletes, and
    LISTED_PLANS plans of a table, whose list it then reads; nobody confirms those, so
    ai-orchestrator deletes them after a day.
    """

    abstract = not DEVICE_PLANS_LOAD
    fixed_count = 1
    wait_time = constant(0)

    def on_start(self):
        self._made = []
        self._template_id = self._driver_id = None
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        suffix = uuid.uuid4().hex[:8]
        driver = self._auth_post(
            "/api/inventory/drivers",
            name=PLAN_SETUP_ROW,
            files={"file": ("plans.tar.gz", _slow_driver_package(), "application/gzip")},
            data={"name": f"load-plans-{suffix}", "connection_type": "Management"},
        )
        if driver.status_code != 201:
            return
        self._driver_id = driver.json()["id"]
        self._made.append(f"/api/inventory/drivers/{self._driver_id}")
        field = {"key": "ip", "label": "IP", "type": "string", "required": True}
        template = self._auth_post(
            "/api/inventory/templates",
            name=PLAN_SETUP_ROW,
            json={
                "name": f"load-plans-tpl-{suffix}",
                "template_type": "device",
                "driver_id": driver.json()["id"],
                "vendor": "Load",
                "model": "Plan",
                "sections": [{"name": "General", "fields": [field]}],
            },
        )
        if template.status_code == 201:
            self._template_id = template.json()["id"]
            self._made.append(f"/api/inventory/templates/{self._template_id}")
            self._read_a_long_list()

    def _read_a_long_list(self):
        for n in range(LISTED_PLANS):
            table = self._table(f"load-list-{uuid.uuid4().hex[:8]}-{n}")
            self._auth_post(TABLE_PATH, name=PLAN_SETUP_ROW, **table)
        for _ in range(LIST_READS):
            with self._auth_get(
                PLANS_PATH, name=LIST_100_ROW, params={"limit": LISTED_PLANS}, catch_response=True
            ) as resp:
                items = resp.json()["items"] if resp.status_code == 200 else []
                if [item["devices"] for item in items] == [TABLE_DEVICES] * LISTED_PLANS:
                    resp.success()
                else:
                    resp.failure(f"HTTP {resp.status_code}, expected {LISTED_PLANS} long plans")

    def on_stop(self):
        if self._template_id:
            self._delete_devices()
        for path in reversed(self._made):
            self._auth_delete(path, name=PLAN_SETUP_ROW)

    def _delete_devices(self, template_id: str | None = None):
        params = {"template_id": template_id or self._template_id, "limit": 500}
        listed = self._auth_get("/api/inventory/devices", params=params, name=PLAN_SETUP_ROW)
        for device in listed.json()["items"] if listed.status_code == 200 else []:
            self._auth_delete(f"/api/inventory/devices/{device['id']}", name=PLAN_SETUP_ROW)

    def _drafting(self, text: str) -> dict:
        return {"template_id": self._template_id, "topology_type": "PHYSICAL", "text": text}

    @staticmethod
    def _planned(resp) -> dict | None:
        """The plan, or None; one in which inventory refused a row is a failure."""
        if resp.status_code == 201 and resp.json()["refused"] == 0:
            resp.success()
            return resp.json()
        resp.failure(f"HTTP {resp.status_code}, expected 201 with no refused row")
        return None

    def _slow_draft(self, name: str):
        body = self._drafting(f"{name} 192.0.2.1\nherd-ai-mock:slow {SLOW_DRAFT_SECONDS}")
        with self._auth_post(
            PLANS_PATH, name=SLOW_DRAFT_ROW, json=body, catch_response=True
        ) as resp:
            self._planned(resp)

    def _long_draft(self, text: str) -> dict | None:
        body = self._drafting(text)
        with self._auth_post(PLANS_PATH, name=DRAFT_50_ROW, json=body, catch_response=True) as resp:
            return self._planned(resp)

    def _table(self, name: str, base: dict | None = None) -> dict:
        """The form of a table of TABLE_DEVICES devices that brings its own mapping, for the
        stored template or for the one the plan `base` creates."""
        lines = [f"{name}-{n},192.0.{n // 250}.{n % 250}" for n in range(TABLE_DEVICES)]
        mapping = {"name_column": 1, "fields": [{"column": 2, "field": "ip"}]}
        return {
            "files": {"file": ("devices.csv", "\n".join(["name,ip", *lines]), "text/csv")},
            "data": {
                **({"plan_id": base["id"]} if base else {"template_id": self._template_id}),
                "topology_type": "PHYSICAL",
                "header_line": "1",
                "mapping": json.dumps(mapping),
            },
        }

    def _table_draft(self, name: str) -> dict | None:
        table = self._table(name)
        with self._auth_post(TABLE_PATH, name=DRAFT_500_ROW, catch_response=True, **table) as resp:
            return self._planned(resp)

    @staticmethod
    def _until_done(read, work, *args):
        """What `work(*args)` answers, with `read` sent again and again until it does."""
        working = gevent.spawn(work, *args)
        while not working.ready():
            read()
            gevent.sleep(0.1)
        return working.value

    def _list_beside_the_confirm(self):
        self._auth_get("/api/inventory/devices", name=BESIDE_CONFIRM_ROW)

    def _list_beside_the_table(self):
        self._auth_get("/api/inventory/devices", name=BESIDE_TABLE_ROW)

    @staticmethod
    def _created(resp, plan: dict):
        if resp.status_code == 200 and resp.json()["outcomes"] == {"created": plan["devices"]}:
            resp.success()
        else:
            resp.failure(f"HTTP {resp.status_code}, expected {plan['devices']} created")

    def _confirm(self, plan: dict):
        path, body = f"{PLANS_PATH}/{plan['id']}/confirm", {"fingerprint": plan["fingerprint"]}
        with self._auth_post(path, name=CONFIRM_50_ROW, json=body, catch_response=True) as resp:
            self._created(resp, plan)

    def _confirm_table(self, plan: dict):
        path, body = f"{PLANS_PATH}/{plan['id']}/confirm", {"fingerprint": plan["fingerprint"]}
        with self._auth_post(path, name=CONFIRM_500_ROW, json=body, catch_response=True) as resp:
            self._created(resp, plan)

    @task
    @finish_when_stopped
    def plan_devices(self):
        if self._template_id is None:
            gevent.sleep(1)
            return
        run = uuid.uuid4().hex[:8]
        drafts = [
            gevent.spawn(self._slow_draft, f"load-{run}-s{n}") for n in range(SLOW_DRAFTS_AT_ONCE)
        ]
        while not all(draft.ready() for draft in drafts):
            self._auth_get("/api/ai/quota", name=BESIDE_DRAFTS_ROW)
            gevent.sleep(0.1)
        lines = [f"load-{run}-d{n} 192.0.2.{n}" for n in range(PLANNED_DEVICES)]
        plan = self._long_draft("\n".join(lines))
        if plan is None:
            return
        self._until_done(self._list_beside_the_confirm, self._confirm, plan)
        self._delete_devices()
        plan = self._until_done(self._list_beside_the_table, self._table_draft, f"load-{run}-t")
        if plan is not None:
            self._until_done(self._list_beside_the_table, self._confirm_table, plan)
        self._delete_devices()
        plan = self._plan_template(f"load-{run}-template")
        if plan is not None:
            self._until_done(self._list_beside_the_confirm, self._confirm_template, plan)
        lines = [f"load-{run}-e{n} 192.0.2.{n}" for n in range(PLANNED_DEVICES)]
        self._create_both(f"load-{run}-both-50", self._draft_on, lines, self._confirm_both_50)
        name = f"load-{run}-both-500"
        self._create_both(name, self._table_on, f"load-{run}-u", self._confirm_both_500)
        name = f"load-{run}-groups"
        self._create_both(name, self._grouped_table_on, f"load-{run}-g", self._confirm_all)

    def _create_both(self, name: str, draft, devices, confirm):
        """Plan a template and then `devices` on it, confirm both at once, and delete them."""
        base = self._plan_template(name, has_address=True)
        plan = base and self._until_done(self._list_beside_the_table, draft, base, devices)
        template_id = plan and self._until_done(self._list_beside_the_table, confirm, plan)
        if template_id:
            self._delete_devices(template_id)
            self._auth_delete(f"/api/inventory/templates/{template_id}", name=PLAN_SETUP_ROW)

    def _draft_on(self, base: dict, lines: list[str]) -> dict | None:
        path = f"{PLANS_PATH}/{base['id']}/devices"
        body = {"topology_type": "PHYSICAL", "text": "\n".join(lines)}
        with self._auth_post(path, name=ON_PLANNED_50_ROW, json=body, catch_response=True) as resp:
            return self._planned(resp)

    def _table_on(self, base: dict, name: str) -> dict | None:
        table = self._table(name, base)
        with self._auth_post(
            TABLE_PATH, name=ON_PLANNED_500_ROW, catch_response=True, **table
        ) as resp:
            return self._planned(resp)

    def _confirm_both_50(self, plan: dict) -> str | None:
        """Confirm the template and its devices. The id of the template it created."""
        path, body = f"{PLANS_PATH}/{plan['id']}/confirm", self._all_of(plan)
        with self._auth_post(
            path, name=CONFIRM_BOTH_50_ROW, json=body, catch_response=True
        ) as resp:
            return self._created_both(resp, plan)

    def _confirm_both_500(self, plan: dict) -> str | None:
        path, body = f"{PLANS_PATH}/{plan['id']}/confirm", self._all_of(plan)
        with self._auth_post(
            path, name=CONFIRM_BOTH_500_ROW, json=body, catch_response=True
        ) as resp:
            return self._created_both(resp, plan)

    def _grouped_table_on(self, base: dict, name: str) -> dict | None:
        """The table, and its devices shared out to PLANNED_GROUPS groups."""
        plan = self._table_on(base, name)
        if plan is None:
            return None
        size = TABLE_DEVICES // PLANNED_GROUPS
        groups = [
            {"name": f"{name}-{n}", "devices": list(range(n * size + 1, (n + 1) * size + 1))}
            for n in range(PLANNED_GROUPS)
        ]
        path = f"{PLANS_PATH}/{plan['id']}/groups"
        with self._auth_post(
            path, name=PLAN_GROUPS_ROW, json={"groups": groups}, catch_response=True
        ) as resp:
            return self._planned(resp)

    def _confirm_all(self, plan: dict) -> str | None:
        """Confirm the three parts, and delete the groups it created."""
        path, body = f"{PLANS_PATH}/{plan['id']}/confirm", self._all_of(plan)
        with self._auth_post(path, name=CONFIRM_ALL_ROW, json=body, catch_response=True) as resp:
            template_id = self._created_both(resp, plan)
            groups = resp.json().get("new_groups", []) if template_id else []
            members = [member["result"] for group in groups for member in group["members"]]
            if template_id and members != ["created"] * plan["devices"]:
                resp.failure(f"{members.count('created')} devices put in a group")
        for group in groups:
            if group["group_id"]:
                made = f"/api/inventory/device-groups/{group['group_id']}"
                self._auth_delete(made, name=PLAN_SETUP_ROW)
        return template_id

    @staticmethod
    def _all_of(plan: dict) -> dict:
        writes = {"template": 1, "devices": plan["devices"], "groups": plan.get("groups", 0)}
        return {"fingerprint": plan["fingerprint"], "writes": writes}

    def _created_both(self, resp, plan: dict) -> str | None:
        self._created(resp, plan)
        return resp.json()["new_template"]["template_id"] if resp.status_code == 200 else None

    def _plan_template(self, name: str, has_address: bool = False) -> dict | None:
        fields = [
            {"key": f"k{n}", "label": f"Field {n}", "type": "number", "default": n, "secret": False}
            for n in range(TEMPLATE_FIELDS)
        ]
        if has_address:
            address = {"key": "ip", "label": "IP", "type": "string", "required": True}
            fields[0] = {**address, "secret": False}
        size = TEMPLATE_FIELDS // TEMPLATE_SECTIONS
        sections = [
            {"name": f"Section {n}", "fields": fields[n * size : (n + 1) * size]}
            for n in range(TEMPLATE_SECTIONS)
        ]
        body = {"name": name, "driver_id": self._driver_id, "vendor": "Load", "model": "Plan"}
        body["sections"] = sections
        with self._auth_post(
            TEMPLATE_PATH, name=PLAN_TEMPLATE_ROW, json=body, catch_response=True
        ) as resp:
            return self._planned(resp)

    def _confirm_template(self, plan: dict):
        """Confirm it, and delete the template it created."""
        path = f"{PLANS_PATH}/{plan['id']}/confirm"
        body = {"fingerprint": plan["fingerprint"]}
        body["writes"] = {"template": 1, "devices": 0, "groups": 0}
        with self._auth_post(
            path, name=CONFIRM_TEMPLATE_ROW, json=body, catch_response=True
        ) as resp:
            made = resp.json().get("new_template") if resp.status_code == 200 else None
            if made and made["result"] == "created" and made["template_id"]:
                resp.success()
            else:
                resp.failure(f"HTTP {resp.status_code}, expected a template created and read back")
                return
        made_path = f"/api/inventory/templates/{made['template_id']}"
        self._auth_delete(made_path, name=PLAN_SETUP_ROW)


def device_plans_problem(stats) -> str | None:
    """Why a device plan run failed beyond its request failures, or None."""
    if stats.get(SLOW_DRAFT_ROW, "POST").num_requests < SLOW_DRAFTS_AT_ONCE:
        return f"fewer than {SLOW_DRAFTS_AT_ONCE} slow drafts: none judged"
    for (method, row), limit in DEVICE_PLAN_LIMITS_MS.items():
        entry = stats.get(row, method)
        if not entry.num_requests:
            return f"{row}: no request, none judged"
        p95 = entry.get_response_time_percentile(0.95)
        if p95 > limit:
            return f"{row}: p95 {p95:.0f} ms over {entry.num_requests} requests, limit {limit} ms"
    return None


@events.quitting.add_listener
def _device_plans_quitting(environment, **kwargs):
    if not DEVICE_PLANS_LOAD:
        return
    problem = device_plans_problem(environment.stats)
    if problem is not None:
        logger.error("Device plan load failed: %s", problem)
        environment.process_exit_code = 1


# --- assistant turns (issue #2557) ---------------------------------------------------
#
# A run of its own, `make test-load-assistant-turns`, for the reason of the section above.
# Its rows have no budget; `_assistant_turns_quitting` judges the quota reads against a
# fixed limit. It needs a stack on the AI mock, whose `herd-ai-mock:slow` directive holds
# an answer back.

ASSISTANT_TURNS_SELECTOR_ENV = "HERD_LOAD_ASSISTANT_TURNS"
ASSISTANT_TURNS_LOAD = os.getenv(ASSISTANT_TURNS_SELECTOR_ENV) == "1"
# More at once than ai-orchestrator's pool holds (DB_POOL_SIZE 5 + DB_MAX_OVERFLOW 10), of
# as many persons as it takes at the most turns one person may have running.
TURNS_PER_PERSON = 3
SLOW_TURN_PERSONS = 10
SLOW_TURNS_AT_ONCE = TURNS_PER_PERSON * SLOW_TURN_PERSONS
SLOW_TURN_SECONDS = 5
SLOW_TURN_PASSWORD = "load-turns-password"
TURN_SETUP_ROW = "/api [assistant turn setup]"
SLOW_TURN_ROW = "/api/ai/reservations/[id]/assistant [slow answer]"
BESIDE_TURNS_ROW = "/api/ai/quota [beside slow turns]"
# Of the slowest read, not the p95: the reads come one after the other, so one that waits
# for a connection keeps the next from being sent, and few of them are slow.
BESIDE_TURNS_MAX_MS = 2500


class AssistantCrowd(HerdUser):
    """SLOW_TURN_PERSONS persons, each with a reservation, ask TURNS_PER_PERSON questions
    each at once, the answers of which take SLOW_TURN_SECONDS, and the caller's quota is
    read until all are answered. The first round starts the conversations, and each round
    after it continues them.

    Abstract unless HERD_LOAD_ASSISTANT_TURNS=1 (see the section comment above). on_start
    registers the persons as administrators, who see every device, or finds them from the
    run before, and books one device for them, one hour after the other; on_stop cancels
    the bookings.
    """

    abstract = not ASSISTANT_TURNS_LOAD
    fixed_count = 1
    wait_time = constant(0)

    def on_start(self):
        # (headers, reservation id) of each person, and the conversation of each question.
        self._persons = []
        self._conversations = {}
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        listed = self._auth_get("/api/inventory/devices", name=TURN_SETUP_ROW)
        devices = listed.json()["items"] if listed.status_code == 200 else []
        if not devices:
            logger.error("Assistant turns: no device to book; seed the stack first")
            return
        first_hour = datetime.now(timezone.utc) + timedelta(days=10, hours=uuid.uuid4().int % 240)
        for number in range(SLOW_TURN_PERSONS):
            headers = self._person(number)
            start = first_hour + timedelta(hours=number)
            booked = self.client.post(
                "/api/reservations/",
                headers=headers,
                verify=False,
                name=TURN_SETUP_ROW,
                json={
                    "device_ids": [devices[0]["id"]],
                    "purpose": "assistant turn load",
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(hours=1)).isoformat(),
                },
            )
            if booked.status_code == 201:
                self._persons.append((headers, booked.json()["id"]))

    def _person(self, number: int) -> dict:
        """The headers of one person's sign-in."""
        name = f"load-turns-{number}"
        mine = self.headers
        with self._auth_post(
            "/api/auth/register",
            name=TURN_SETUP_ROW,
            json={
                "email": f"{name}@example.com",
                "username": name,
                "password": SLOW_TURN_PASSWORD,
            },
            catch_response=True,
        ) as made:
            made.success() if made.status_code in (201, 409) else made.failure(made.text[:200])
        if made.status_code == 201:
            self._auth_put(
                f"/api/auth/users/{made.json()['id']}/role",
                name=TURN_SETUP_ROW,
                json={"role": "admin"},
            )
        self._login(f"{name}@example.com", SLOW_TURN_PASSWORD)
        headers, self.headers = self.headers, mine
        return headers

    def on_stop(self):
        for headers, reservation in self._persons:
            self.client.delete(
                f"/api/reservations/{reservation}",
                headers=headers,
                verify=False,
                name=TURN_SETUP_ROW,
            )

    def _slow_turn(self, number: int):
        headers, reservation = self._persons[number // TURNS_PER_PERSON]
        with self.client.post(
            f"/api/ai/reservations/{reservation}/assistant",
            headers=headers,
            verify=False,
            name=SLOW_TURN_ROW,
            json={
                "question": f"herd-ai-mock:slow {SLOW_TURN_SECONDS}",
                "conversation_id": self._conversations.get(number),
            },
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}, expected 200: {resp.text[:200]}")
                return
            resp.success()
            self._conversations[number] = resp.json()["conversation_id"]

    @task
    @finish_when_stopped
    def read_the_quota_beside_slow_turns(self):
        if len(self._persons) < SLOW_TURN_PERSONS:
            gevent.sleep(1)
            return
        turns = [gevent.spawn(self._slow_turn, n) for n in range(SLOW_TURNS_AT_ONCE)]
        while not all(turn.ready() for turn in turns):
            self._auth_get("/api/ai/quota", name=BESIDE_TURNS_ROW)
            gevent.sleep(0.1)


def assistant_turns_problem(stats) -> str | None:
    """Why an assistant turn run failed beyond its request failures, or None."""
    turns, reads = stats.get(SLOW_TURN_ROW, "POST"), stats.get(BESIDE_TURNS_ROW, "GET")
    if turns.num_requests < SLOW_TURNS_AT_ONCE or not reads.num_requests:
        return f"{turns.num_requests} slow turns and {reads.num_requests} reads: none judged"
    slowest = reads.max_response_time
    if slowest > BESIDE_TURNS_MAX_MS:
        return (
            f"{BESIDE_TURNS_ROW}: slowest {slowest:.0f} ms of {reads.num_requests} requests, "
            f"limit {BESIDE_TURNS_MAX_MS} ms"
        )
    return None


@events.quitting.add_listener
def _assistant_turns_quitting(environment, **kwargs):
    if not ASSISTANT_TURNS_LOAD:
        return
    problem = assistant_turns_problem(environment.stats)
    if problem is not None:
        logger.error("Assistant turn load failed: %s", problem)
        environment.process_exit_code = 1


# --- import rehearsals (issue #2610) -----------------------------------------------
#
# A run of its own, `make test-load-import-rehearsals`, for the reason of the sections
# above. A rehearsal holds one transaction from its first row to its last, so what other
# requests feel meanwhile is judged beside it. Its rows have no budget in the table;
# `_import_rehearsals_quitting` judges both against fixed limits.

IMPORT_REHEARSALS_SELECTOR_ENV = "HERD_LOAD_IMPORT_REHEARSALS"
IMPORT_REHEARSALS_LOAD = os.getenv(IMPORT_REHEARSALS_SELECTOR_ENV) == "1"
REHEARSED_DEVICES = 50
REHEARSED_NAMES = f"load-{uuid.uuid4().hex[:8]}"
REHEARSAL_SETUP_ROW = "/api/inventory [import rehearsal setup]"
REHEARSAL_ROW = "/api/inventory/import/rehearsal [50 devices]"
BESIDE_REHEARSAL_ROW = "/api/inventory/devices [beside a rehearsal]"
# (method, row): the p95 the run fails above, in ms.
# The rehearsal's is about twice the 570 ms of the slower of two runs on a 32-core host.
IMPORT_REHEARSAL_LIMITS_MS = {("POST", REHEARSAL_ROW): 1200, ("GET", BESIDE_REHEARSAL_ROW): 1000}


class ImportRehearser(HerdUser):
    """Rehearses one new template with REHEARSED_DEVICES devices on it, listing devices
    meanwhile, and then reads that none of them is stored.

    Abstract unless HERD_LOAD_IMPORT_REHEARSALS=1 (see the section comment above). Every
    user rehearses the same names, each time in another order: rehearsals take turns
    (#2600), so each still reports `create` for every row.
    on_start creates the driver the template names; on_stop deletes it.
    """

    abstract = not IMPORT_REHEARSALS_LOAD
    wait_time = constant(0)

    def on_start(self):
        self._driver = None
        self._login(ADMIN_EMAIL, ADMIN_PASSWORD)
        name = f"load-rehearsal-{uuid.uuid4().hex[:8]}"
        made = self._auth_post(
            "/api/inventory/drivers",
            name=REHEARSAL_SETUP_ROW,
            files={"file": ("rehearsal.tar.gz", _slow_driver_package(), "application/gzip")},
            data={"name": name, "connection_type": "Management"},
        )
        if made.status_code == 201:
            self._driver = made.json()

    def on_stop(self):
        if self._driver:
            self._auth_delete(
                f"/api/inventory/drivers/{self._driver['id']}", name=REHEARSAL_SETUP_ROW
            )

    def _document(self, run: str) -> str:
        field = {"key": "ip", "label": "IP", "type": "string", "required": True}
        template = {
            "name": f"{run}-template",
            "driver_name": self._driver["name"],
            "vendor": "Load",
            "model": "Rehearsal",
            "sections": [{"name": "General", "fields": [field]}],
        }
        devices = [
            {
                "name": f"{run}-{n}",
                "template_name": template["name"],
                "topology_type": "PHYSICAL",
                "field_data": {"ip": f"192.0.2.{n}"},
            }
            for n in random.sample(range(REHEARSED_DEVICES), REHEARSED_DEVICES)
        ]
        return json.dumps({"templates": [template], "devices": devices})

    def _rehearse(self, run: str):
        with self._auth_post(
            "/api/inventory/import/rehearsal",
            name=REHEARSAL_ROW,
            files={"file": ("rehearsal.json", self._document(run), "application/json")},
            catch_response=True,
        ) as resp:
            made = resp.status_code == 200 and [
                resp.json()[part]["created"] for part in ("templates", "devices")
            ]
            if made == [1, REHEARSED_DEVICES]:
                resp.success()
            else:
                resp.failure(f"HTTP {resp.status_code}, expected every row to create: {made}")

    @task
    @finish_when_stopped
    def rehearse_an_import(self):
        if self._driver is None:
            gevent.sleep(1)
            return
        rehearsal = gevent.spawn(self._rehearse, REHEARSED_NAMES)
        while not rehearsal.ready():
            self._auth_get("/api/inventory/devices", name=BESIDE_REHEARSAL_ROW)
            gevent.sleep(0.1)
        with self._auth_get(
            "/api/inventory/devices",
            params={"search": REHEARSED_NAMES},
            name=REHEARSAL_SETUP_ROW,
            catch_response=True,
        ) as resp:
            if resp.status_code == 200 and resp.json()["total"] == 0:
                resp.success()
            else:
                resp.failure(f"HTTP {resp.status_code}, expected no stored device")


def import_rehearsals_problem(stats) -> str | None:
    """Why an import rehearsal run failed beyond its request failures, or None."""
    for (method, row), limit in IMPORT_REHEARSAL_LIMITS_MS.items():
        entry = stats.get(row, method)
        if not entry.num_requests:
            return f"{row}: no request, none judged"
        p95 = entry.get_response_time_percentile(0.95)
        if p95 > limit:
            return f"{row}: p95 {p95:.0f} ms over {entry.num_requests} requests, limit {limit} ms"
    return None


@events.quitting.add_listener
def _import_rehearsals_quitting(environment, **kwargs):
    if not IMPORT_REHEARSALS_LOAD:
        return
    problem = import_rehearsals_problem(environment.stats)
    if problem is not None:
        logger.error("Import rehearsal load failed: %s", problem)
        environment.process_exit_code = 1


# --- p95 latency budgets (issue #1305) ------------------------------------------
#
# `make test-load` passes `--p95-budgets p95_budgets.json`; then, when locust quits,
# every row of that table is judged against the p95 locust kept for the whole run
# (tests/load/p95_budgets.py has the rules and derives the table). A row over its
# budget, or a budgeted row that recorded no requests, logs an error naming it and
# sets the exit code to 1, as does one with 5 to 20 requests and a median over its
# budget; any other budgeted row with 1 to 20 requests, which is not judged, and a
# row with no budget are logged and pass. The verdict, every row with its requests,
# p95, and budget, is also written next to the `--csv` files as
# `<prefix>_p95_budgets.txt` when the run has a `--csv` prefix. Without the option
# (the OIDC sign-in run, `make test-load-ui`, a hand-run locust) nothing is judged.
# Request failures fail the run as before, whatever the budgets say: this
# listener only ever sets the exit code to 1, never to 0.
P95_BUDGETS_OPTION = "--p95-budgets"


@events.init_command_line_parser.add_listener
def _p95_budgets_option(parser, **kwargs):
    parser.add_argument(
        P95_BUDGETS_OPTION,
        default="",
        include_in_web_ui=False,
        help="Judge each row's p95 against this budget table when locust quits (issue #1305)",
    )


@events.quitting.add_listener
def _p95_budgets_quitting(environment, **kwargs):
    options = environment.parsed_options
    path = getattr(options, "p95_budgets", "") if options is not None else ""
    if not path:
        return
    try:
        table = p95_budgets.load_table(Path(path))
    except (OSError, ValueError) as exc:
        logger.error("p95 budgets: cannot read the table %s: %s", path, exc)
        environment.process_exit_code = 1
        return
    verdict = p95_budgets.evaluate(table, p95_budgets.observed(environment.stats.entries))
    for line in verdict.failure_lines():
        logger.error(line)
    for line in verdict.note_lines():
        logger.info(line)
    logger.info(verdict.summary())
    csv_prefix = getattr(options, "csv_prefix", None)
    if csv_prefix:
        report = Path(f"{csv_prefix}_p95_budgets.txt")
        try:
            report.write_text(verdict.table())
        except OSError as exc:
            logger.error("p95 budgets: cannot write %s: %s", report, exc)
    if verdict.failed:
        environment.process_exit_code = 1


# --- Single sign-on (ADR 0016 phase 5b, D12 level 4) ---------------------------
#
# OidcLoginUser drives the whole OpenID Connect redirect chain over HTTP: the
# begin route, Dex's own login form (infra/oidc-test), the callback, the
# handoff exchange, then a refresh and `GET /me` with the new token. It needs a
# stack whose auth runs in OIDC mode against the lab, which only the Makefile's
# _gate-oidc-stack-tests phase provides, so the class is abstract (never
# selected) unless HERD_LOAD_OIDC=1, and that phase also names it on the
# command line (`locust -f locustfile.py OidcLoginUser`), so the password-login
# classes above never run against an OIDC-mode stack.
#
# What a run asserts: every request answers exactly what the chain expects
# (any other status, a 5xx included, is a locust failure, as is no answer within
# OIDC_ANSWER_SECONDS, and any failure or task exception makes locust exit 1; a
# request the time limit stops before that is not judged), and the flow table stays
# bounded. Rows
# are pruned only once they expired more than an hour ago (PRUNE_AFTER in
# services/auth/app/services/oidc_flow_service.py), so a short run cannot wait
# for its own rows to qualify; instead, after one sequential warm-up sign-in
# each as alice and carol, the two OIDC_LOAD_USERS (so concurrent first logins
# never race to provision the same account), test_start plants
# EXPIRED_FLOW_ROWS rows that expired two hours ago, and at the end every one
# of them must be gone (each begin prunes up to 500) and the rows created since
# the run started must be one per begin (`flow_table_problems`, which says why a
# begin is counted both when it is sent and when it is answered). Accounts
# federated with the lab's issuer, and any planted row left, are deleted when
# locust quits (nothing is deleted before the run).

# The environment this class reads; the gate phase sets exactly these, which
# tests/unit/test_oidc_stack_gate_wiring.py pins by reading these constants.
OIDC_LOAD_SELECTOR_ENV = "HERD_LOAD_OIDC"
OIDC_TEST_HOST_ENV = "HERD_TEST_OIDC_HOST"
OIDC_TEST_PORT_ENV = "HERD_TEST_OIDC_PORT"

OIDC_LOAD = os.getenv(OIDC_LOAD_SELECTOR_ENV) == "1"
OIDC_TEST_HOST = os.getenv(OIDC_TEST_HOST_ENV, "127.0.0.1")
OIDC_TEST_PORT = int(os.getenv(OIDC_TEST_PORT_ENV, "5556"))
OIDC_ISSUER = "http://oidc-test:5556/dex"
OIDC_PASSWORD = "oidc-test-password"
OIDC_LOAD_USERS = ("alice@oidc.example.com", "carol@oidc.example.com")
# A request the time limit stops is reported by nobody, so without a bound of its own
# a begin that hangs would end the run as one merely out. Gate runs answer in under 1 s.
OIDC_ANSWER_SECONDS = 10
EXPIRED_FLOW_ROWS = 1000
EXPIRED_STATE_PREFIX = "oidc-load-expired-"
REPO_ROOT = Path(__file__).resolve().parents[2]

_oidc_run = {"sent": 0, "answered": 0, "started_at": None, "rows_before": 0, "problem": None}


def _psql(sql: str) -> str:
    """One statement in the stack's Postgres through `docker compose exec`
    (COMPOSE_PROJECT_NAME picks the project); its tuples-only output."""
    import subprocess

    cmd = [
        "docker",
        "compose",
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        os.getenv("POSTGRES_USER", "herd"),
        "-d",
        os.getenv("POSTGRES_DB", "herd"),
        "-tA",
        "-c",
        sql,
    ]
    result = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"psql failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def _dex_url(url: str) -> str:
    """`url` with the issuer's host and port replaced by the lab's published address."""
    prefix = "http://oidc-test:5556"
    if url.startswith(prefix):
        return f"http://{OIDC_TEST_HOST}:{OIDC_TEST_PORT}" + url[len(prefix) :]
    return url


def _expect(client, method, url, name, statuses, check=None, **kwargs):
    """One request; the response when its status is in `statuses` and `check`
    (which returns a problem string or None) finds nothing, else None after
    marking it a locust failure."""
    with client.request(
        method,
        url,
        name=name,
        catch_response=True,
        allow_redirects=False,
        verify=False,
        timeout=OIDC_ANSWER_SECONDS,
        **kwargs,
    ) as resp:
        if resp.status_code not in statuses:
            resp.failure(f"HTTP {resp.status_code}, expected {sorted(statuses)}")
            return None
        problem = check(resp) if check else None
        if problem:
            resp.failure(problem)
            return None
        resp.success()
        return resp


def _oidc_sign_in(client, email: str) -> bool:
    """The full chain as `email` on `client` (one cookie jar, one browser)."""
    import re
    from html import unescape
    from urllib.parse import parse_qs, urljoin, urlsplit

    def to_issuer(resp):
        location = resp.headers.get("location", "")
        return None if location.startswith(f"{OIDC_ISSUER}/auth?") else f"Location {location!r}"

    _oidc_run["sent"] += 1
    begin = _expect(client, "GET", "/api/auth/oidc/login", "/api/auth/oidc/login", {302}, to_issuer)
    if begin is None:
        return False
    _oidc_run["answered"] += 1
    authorization_url = begin.headers["location"]
    redirect_uri = parse_qs(urlsplit(authorization_url).query)["redirect_uri"][0]

    url, resp, posted = _dex_url(authorization_url), None, False
    for _ in range(10):
        resp = _expect(client, "GET", url, "dex: authorization", {200, 302, 303})
        if resp is None:
            return False
        if resp.status_code == 200:
            # A page after the form post (Dex's "invalid credentials" page, say),
            # or a page with no form, is a broken chain: raised, so locust
            # counts it as a task exception and exits 1.
            if posted:
                raise AssertionError(f"Dex answered a page after the login post at {url}")
            form = re.search(r'<form[^>]*action="([^"]*)"', resp.text)
            if form is None:
                raise AssertionError(f"no login form at {url}")
            resp = _expect(
                client,
                "POST",
                urljoin(url, unescape(form.group(1))),
                "dex: login form",
                {302, 303},
                data={"login": email, "password": OIDC_PASSWORD},
            )
            if resp is None:
                return False
            posted = True
        location = urljoin(url, resp.headers["location"])
        if location.startswith(redirect_uri + "?"):
            break
        url = _dex_url(location)
    else:
        raise AssertionError("Dex redirected more than ten times")

    def to_completion(resp):
        location = resp.headers.get("location", "")
        return None if location == "/login/sso" else f"Location {location!r}"

    if _expect(client, "GET", location, "/api/auth/oidc/callback", {302}, to_completion) is None:
        return False

    def with_tokens(resp):
        body = resp.json()
        return None if body.get("access_token") and body.get("refresh_token") else "no tokens"

    exchange = _expect(
        client,
        "POST",
        "/api/auth/oidc/exchange",
        "/api/auth/oidc/exchange",
        {200},
        with_tokens,
        json={},
    )
    if exchange is None:
        return False
    refreshed = _expect(
        client,
        "POST",
        "/api/auth/refresh",
        "/api/auth/refresh",
        {200},
        with_tokens,
        json={"refresh_token": exchange.json()["refresh_token"]},
    )
    if refreshed is None:
        return False

    def is_signer(resp):
        return None if resp.json().get("email") == email else "another account"

    me = _expect(
        client,
        "GET",
        "/api/auth/me",
        "/api/auth/me",
        {200},
        is_signer,
        headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
    )
    return me is not None


class OidcLoginUser(HttpUser):
    """Signs in through the OIDC lab, refreshes, and reads `/me`, over and over.

    Abstract unless HERD_LOAD_OIDC=1 (see the section comment above)."""

    abstract = not OIDC_LOAD
    weight = 1
    wait_time = between(0.5, 1.5)

    @task
    def sign_in(self):
        # A fresh cookie jar per sign-in, as a fresh browser.
        self.client.cookies.clear()
        _oidc_sign_in(self.client, random.choice(OIDC_LOAD_USERS))


def flow_table_problems(
    *, sent: int, answered: int, created: int, rows_before: int, total: int, expired_left: int
) -> list[str]:
    """What is wrong with the flow table when the run ends, at whatever moment that is.

    `sent` counts a begin before its request leaves, `answered` once its 302 to the
    issuer is here. Auth commits the row before it answers, and the time limit stops
    the users wherever they wait, so a begin that was out at that moment may or may not
    have its row: `created` is right anywhere from `answered` to `sent`. The two are
    equal when no begin was out, and differ by at most one per user in a run with no
    failed begin. Up to that many missing or extra rows can therefore go unseen in one
    run; a begin that always writes none, or two, cannot."""
    problems = []
    if expired_left:
        problems.append(f"{expired_left} of {EXPIRED_FLOW_ROWS} expired flow rows were not pruned")
    if created < answered:
        problems.append(f"{created} flow rows were created for {answered} answered begins")
    if created > sent:
        problems.append(f"{created} flow rows were created for {sent} begins sent")
    if total > rows_before + sent:
        problems.append(
            f"the flow table holds {total} rows, more than {rows_before} before plus "
            f"{sent} begins sent"
        )
    return problems


def _delete_oidc_load_rows() -> None:
    _psql(
        "DELETE FROM auth.users WHERE id IN (SELECT user_id FROM auth.federated_identities "
        f"WHERE issuer = '{OIDC_ISSUER}')"
    )
    _psql(f"DELETE FROM auth.oidc_login_flows WHERE state_hash LIKE '{EXPIRED_STATE_PREFIX}%'")


@events.test_start.add_listener
def _oidc_test_start(environment, **kwargs):
    if not OIDC_LOAD:
        return
    import requests

    try:
        options = requests.get(
            f"{environment.host}/api/auth/login-options", verify=False, timeout=15
        )
        mode = options.json().get("auth_method") if options.status_code == 200 else None
        if mode != "oidc":
            raise RuntimeError(f"the stack's auth_method is {mode!r}, not 'oidc'")
        _oidc_run["started_at"] = _psql("SELECT now()")
        _oidc_run["rows_before"] = int(_psql("SELECT count(*) FROM auth.oidc_login_flows"))
        warm_up = HttpSession(
            base_url=environment.host, request_event=environment.events.request, user=None
        )
        for email in OIDC_LOAD_USERS:
            if not _oidc_sign_in(warm_up, email):
                raise RuntimeError(f"the warm-up sign-in as {email} failed")
        _psql(
            "INSERT INTO auth.oidc_login_flows (id, state_hash, binding_hash, nonce, "
            "code_verifier, next_path, status, created_at, expires_at) SELECT "
            f"gen_random_uuid(), '{EXPIRED_STATE_PREFIX}' || g, 'oidc-load-expired', 'n', NULL, "
            "'/topology', 'failed', now() - interval '3 hours', now() - interval '2 hours' "
            f"FROM generate_series(1, {EXPIRED_FLOW_ROWS}) AS g"
        )
    except Exception as exc:
        _oidc_run["problem"] = f"OIDC load setup failed: {exc}"
        logger.error(_oidc_run["problem"])
        environment.runner.quit()


@events.quitting.add_listener
def _oidc_quitting(environment, **kwargs):
    if not OIDC_LOAD or _oidc_run["started_at"] is None:
        if OIDC_LOAD and _oidc_run["problem"]:
            environment.process_exit_code = 1
        return
    problems = [_oidc_run["problem"]] if _oidc_run["problem"] else []
    try:
        left = int(
            _psql(
                "SELECT count(*) FROM auth.oidc_login_flows "
                f"WHERE state_hash LIKE '{EXPIRED_STATE_PREFIX}%'"
            )
        )
        created = int(
            _psql(
                "SELECT count(*) FROM auth.oidc_login_flows WHERE created_at >= "
                f"'{_oidc_run['started_at']}'::timestamptz"
            )
        )
        total = int(_psql("SELECT count(*) FROM auth.oidc_login_flows"))
        logger.info(
            "OIDC load: %d begins sent, %d answered, %d flow rows created, %d of %d expired "
            "rows left, %d rows before, %d after",
            _oidc_run["sent"],
            _oidc_run["answered"],
            created,
            left,
            EXPIRED_FLOW_ROWS,
            _oidc_run["rows_before"],
            total,
        )
        problems += flow_table_problems(
            sent=_oidc_run["sent"],
            answered=_oidc_run["answered"],
            created=created,
            rows_before=_oidc_run["rows_before"],
            total=total,
            expired_left=left,
        )
    except Exception as exc:
        problems.append(f"the flow-table check failed: {exc}")
    finally:
        try:
            _delete_oidc_load_rows()
        except Exception as exc:
            problems.append(f"cleanup failed: {exc}")
    for problem in problems:
        logger.error(problem)
    if problems:
        environment.process_exit_code = 1
