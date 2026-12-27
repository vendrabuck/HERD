"""A seed that prints `Done.` has its whole population; any failed request fails it (#1753).

The invariant: `python -m seedtools full` prints `Done.` and exits 0 only when every
row it claims was created or found, and a request it could not complete makes it
exit 1 with one line on stderr naming the phase, how much was left undone, the
method, the route, and the status, and never the response's body. A rerun after a
stop at any point completes the population and changes nothing on a complete one.
A planned connection is not sent when cabling's device-group boundary would refuse
it (its two devices are in device groups that share none) or when one of its ports
carries a connection outside the plan (the seed's own choice: cabling does not
refuse a second connection on a port); a rerun says so in a WARNING line and under
`Done.`, and exits 0.

Every run here is a small population: the module-scoped `small_catalog` fixture
shrinks the seed's catalog and its batch and page sizes, so a run is a few hundred
requests, each batched loop runs more than one batch on at least one of its
calls, and each paged listing reads more than one page once it holds more than
a page. What each test pins
does not depend on the population's size; the tests about the full population
(its digest, the `Done.` counts) are in `tests/unit/test_seed_full_run.py`.

Two guards cover the requests:

- The response audit (`Audit`). A test-time hook on the seed's client records every
  response it receives and the seed's own frames that sent it; `pool.on_judged`
  records each judgment (`pool.expect`, `pool.send_with_retry`, `pool.best_effort`).
  Over four runs (`Audited`): a fresh run with the FRR demo and the NOS lab on, a
  rerun of it on a population damaged so that every repair path runs, and on the
  fresh population `manual` (the manual's sample data) twice, once to book and once
  after `_damage_manual` gives it a release, a cancel, and a repair, the audit fails
  when a
  response reached the seed and no judge saw it, when the seed read a response's
  status, or anything httpx derives from it, before a judge saw it (every member
  of `httpx.Response` that reads the status is watched, and
  `test_the_audit_watches_every_status_derived_member` fails when httpx grows
  one the audit does not watch), when a judge accepted a status that is neither a
  success (2xx) nor 409, when `best_effort` judged a route `pool.BEST_EFFORT_ROUTES`
  does not list (or a listed one went unjudged), and when a request site in
  `seedtools` (a `client.<method>(` or `send_with_retry(` call) ran in none of the
  four. It covers every request the four runs send, at every call site, not one per
  kind.
- The walk. Every kind of request (method and route) a clean run with the labs off
  sends, and the one only a rerun sends, is failed in turn, its first request
  alone answered 500, through `cli.main`, and the run must exit 1 naming the phase
  that kind is first sent in. `test_the_walk_covers_every_request_kind_a_run_sends`
  fails when the seed sends a kind the walk does not list, or the walk lists one
  the seed no longer sends. The walk does not cover the FRR and NOS labs' kinds;
  the audit does.

No test here sleeps, and no timing is judged by a clock: a user-pool failure is
judged by what `cli.main` returns once `run_full` has joined the pool's thread, and
the fake answers a reservation with no dynamic request ACTIVE at once, so the FRR
demo's wait returns on its first poll. The `manual` runs replace the provisioning
wait's sleep, and read the clock only to date the bookings they make.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import io
import json
import re
import sys
import textwrap
import threading
from pathlib import Path

import httpx
import pytest

from seedtools import cabling, catalog, cli, groups, inventory, manual, pool, topologies, users
from seedtools import client as seed_client
from seedtools import drivers as seed_drivers
from seedtools.pool import SeedRequestError, failure_line, route_of

from .seed_fake_stack import FakeStack

BASE = seed_client.BASE
API_ROOT = httpx.URL(BASE).path.rstrip("/")
SEEDTOOLS = Path(cabling.__file__).resolve().parent
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@pytest.fixture(scope="module", autouse=True)
def small_catalog():
    """The one place this module shrinks the seed: 25 DUTs (PA devices and
    clients), 6 L1 and 6 L2 edge switches (2 a lab) with 2 hubs each, 2 isolated
    devices, 3 admins (2 in Lab Admins) and 6 users, 3 valid and 2 invalid
    topologies; and batches and pages of a handful (a listing page of 3), so each
    batched loop runs more than one batch on at least one of its calls in a run,
    and each paged listing (`fetch_all_items`, `users._all_accounts`) reads more
    than one page once it holds more than a page: the device and user listings on
    every run; the connection and topology listings and `_all_accounts` on a
    rerun; and the device-group listing on a rerun that reads the membership (five
    groups by then)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(catalog, "NUM_ADMINS", 3)
        patch.setattr(catalog, "NUM_USERS", 6)
        seed_users = catalog.generate_users()
        for module in (cli, users):
            patch.setattr(module, "SEED_USERS", seed_users)
        for name, value in {
            "DEVICES": catalog.DEVICES[::40],
            "NUM_ADMINS": 3,
            "NUM_USERS": 6,
            "NUM_LAB_ADMINS": 2,
            "L1_SWITCHES_PER_LAB": 2,
            "NUM_EDGE_SWITCHES": 6,
            "L2_SWITCHES_PER_LAB": 2,
            "NUM_L2_SWITCHES": 6,
            "NUM_ISOLATED_DEMO_DEVICES": 2,
        }.items():
            patch.setattr(cli, name, value)
        patch.setattr(topologies, "VALID_TOPOLOGY_TARGET", 3)
        patch.setattr(topologies, "INVALID_TOPOLOGY_TARGET", 2)
        patch.setattr(cabling, "BULK_BATCH", 7)
        patch.setattr(inventory, "PORTS_BULK_MAX", 16)
        patch.setattr(groups, "MEMBERSHIP_BATCH", 4)
        patch.setattr(seed_client, "PAGE_SIZE", 3)
        patch.setattr(users, "ACCOUNTS_PAGE", 4)
        patch.setattr(pool, "_sleep", lambda seconds: None)
        yield


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(pool, "_sleep", lambda seconds: None)


def _seed_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("seed-")]


def _connect_to(stack: FakeStack, audit: Audit | None = None):
    """`cli.connect` for the fake: the same login, on the fake's client."""

    def connect() -> httpx.Client:
        client = stack.client()
        if audit is not None:
            client.event_hooks = {"request": [], "response": [audit.received]}
        client.headers["Authorization"] = f"Bearer {seed_client.login(client)}"
        return client

    return connect


def _connect_account_to(stack: FakeStack, audit: Audit | None = None):
    """`cli.connect_account` for the fake: the same sign-in, on the fake's client. An
    account is looked up in the (shrunk) catalog, then in the manual's own accounts,
    then among the fake's users by name (the story's accounts past the shrunk
    catalog, `FakeStack.add_story_population`); the fake does not check passwords."""

    def connect_account(username: str) -> httpx.Client:
        accounts = (*cli.SEED_USERS, *manual.MANUAL_ACCOUNTS)
        account = next((a for a in accounts if a["username"] == username), None)
        if account is None:
            account = {"email": stack.users[username]["email"], "password": "unchecked"}
        client = stack.client()
        if audit is not None:
            client.event_hooks = {"request": [], "response": [audit.received]}
        token = seed_client.login_as(client, account["email"], account["password"], username)
        client.headers["Authorization"] = f"Bearer {token}"
        return client

    return connect_account


def _main(
    stack: FakeStack, patch, argv: list[str] | None = None, audit: Audit | None = None
) -> tuple[int, str, str]:
    """`python -m seedtools <argv>` (`full` by default) against `stack`: (exit code,
    stdout, stderr)."""
    patch.setattr(cli, "connect", _connect_to(stack, audit))
    patch.setattr(cli, "connect_account", _connect_account_to(stack, audit))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv or ["full"])
    return code, out.getvalue(), err.getvalue()


def _fail_first(stack: FakeStack, method: str, route: str) -> None:
    """Answer the first request of this kind with a 500, and only that one, so
    every other request of the kind (another call site's) still succeeds."""
    lock = threading.Lock()
    failed: list[bool] = []

    def fail_once(request: httpx.Request):
        path = request.url.path.removeprefix(API_ROOT)
        if request.method == method and re.fullmatch(route, path):
            with lock:
                if not failed:
                    failed.append(True)
                    return httpx.Response(500, json={"detail": "injected failure"})
        return None

    stack.on_request = fail_once


def _kinds(requests: list[tuple[str, str]]) -> set[str]:
    return {route_of(method, path) for method, path in requests}


# Every kind of request a clean run on an empty stack sends, as (method, route with
# `[^/]+` for an id, the phase its first request is sent in).
FRESH_RUN_KINDS = [
    ("POST", "/auth/login", "Login"),
    ("POST", "/inventory/drivers", "Drivers"),
    ("POST", "/inventory/templates", "Templates"),
    ("POST", "/inventory/devices", "DUT Devices"),
    ("POST", "/auth/register", "Users"),
    ("PUT", "/auth/users/[^/]+/role", "Users"),
    ("GET", "/inventory/devices/[^/]+/ports", "DUT Ports"),
    ("POST", "/inventory/devices/[^/]+/ports/bulk", "DUT Ports"),
    ("GET", "/cabling/connections", "L1 Cabling Connections"),
    ("GET", "/inventory/device-groups", "L1 Cabling Connections"),
    ("GET", "/inventory/device-groups/[^/]+", "L1 Cabling Connections"),
    ("POST", "/cabling/connections/bulk", "L1 Cabling Connections"),
    ("GET", "/cabling/topologies", "Lab Topologies"),
    ("GET", "/inventory/devices", "Lab Topologies"),
    ("POST", "/cabling/topologies", "Lab Topologies"),
    ("PUT", "/cabling/topologies/[^/]+", "Lab Topologies"),
    ("POST", "/cabling/topologies/[^/]+/validate", "Lab Topologies"),
    ("POST", "/inventory/device-groups", "Device Groups"),
    ("POST", "/inventory/device-groups/[^/]+/devices/bulk", "Device Groups"),
    ("POST", "/auth/groups", "User Groups"),
    ("GET", "/auth/users", "Group Members"),
    ("POST", "/auth/groups/[^/]+/members", "Group Members"),
    ("GET", "/auth/groups", "Remove from Not Grouped"),
    ("POST", "/auth/groups/[^/]+/members/bulk-remove", "Remove from Not Grouped"),
    ("POST", "/inventory/device-groups/[^/]+/devices/bulk-remove", "Remove from No Pool"),
    ("POST", "/inventory/device-groups/[^/]+/permissions/bulk", "Device Group Permissions"),
    ("GET", "/inventory/drivers", "ACL Test Fixtures"),
    ("GET", "/inventory/templates", "ACL Test Fixtures"),
]

# The kinds only a rerun on a seeded stack sends.
RERUN_ONLY_KINDS = [
    ("GET", "/cabling/topologies/[^/]+", "Lab Topologies"),
]


def _matches(kind: str, method: str, route: str) -> bool:
    """Whether `kind` (`route_of` a request the fake recorded, which drops the API
    root) is the table row's method and route."""
    sent_method, sent_path = kind.split(" ", 1)
    pattern = route.replace("[^/]+", r"\{id\}")
    return sent_method == method and re.fullmatch(pattern, sent_path) is not None


class Runs:
    """One clean run through `cli.main`, and a rerun on a copy of what it seeded.

    The clean run also records the body of each port create, in order, so a test
    can stop a run at a given one."""

    def __init__(self) -> None:
        with pytest.MonkeyPatch.context() as patch:
            self.stack = FakeStack()
            self.port_creates: list[dict] = []

            def record_port_creates(request):
                if request.url.path.endswith("/ports/bulk"):
                    self.port_creates.append(json.loads(request.content))
                return None

            self.stack.on_request = record_port_creates
            self.code, self.out, self.err = _main(self.stack, patch)
            self.stack.on_request = None
            self.fresh = _kinds(self.stack.requests)
            rerun = self.stack.clone()
            self.rerun_code, self.rerun_out, _ = _main(rerun, patch)
            self.rerun = _kinds(rerun.requests)
            self.rerun_requests = rerun.requests
            self.rerun_state = rerun.state()


@pytest.fixture(scope="module")
def runs(small_catalog) -> Runs:
    return Runs()


def test_a_clean_run_and_a_rerun_exit_0_and_print_the_same_done(runs):
    assert (runs.code, runs.rerun_code) == (0, 0)
    assert runs.err == ""
    done = [line for line in runs.out.splitlines() if line.startswith("Done.")]
    assert len(done) == 1
    assert done == [line for line in runs.rerun_out.splitlines() if line.startswith("Done.")]
    assert "Not created:" not in runs.out + runs.rerun_out


def test_the_walk_covers_every_request_kind_a_run_sends(runs):
    """Each kind a run sends matches exactly one row of its table, and each row
    matches a kind the run sends."""
    fresh_table = [(m, r) for m, r, _ in FRESH_RUN_KINDS]
    rerun_table = fresh_table + [(m, r) for m, r, _ in RERUN_ONLY_KINDS]
    for sent, table, where in (
        (runs.fresh, fresh_table, "FRESH_RUN_KINDS"),
        (runs.rerun, rerun_table, "RERUN_ONLY_KINDS"),
    ):
        for kind in sent:
            rows = sum(_matches(kind, m, r) for m, r in table)
            assert rows == 1, (
                f"{kind} matches {rows} rows of the walk's tables: add it to {where} "
                "with the phase its first request is sent in (one row per kind)"
            )
    for method, route in fresh_table:
        assert any(_matches(kind, method, route) for kind in runs.fresh), (
            f"{method} {route}: a clean run no longer sends it; remove it from FRESH_RUN_KINDS"
        )
    for method, route, _ in RERUN_ONLY_KINDS:
        assert any(_matches(k, method, route) for k in runs.rerun - runs.fresh), (
            f"{method} {route}: only a rerun sent it before, no longer; move or remove it "
            "in RERUN_ONLY_KINDS"
        )


def _assert_failed_in(code: int, out: str, err: str, phase: str, method: str, route: str):
    assert code == 1
    assert "Done." not in out
    line = err.strip().splitlines()[-1]
    expected = (
        rf"Seed failed in phase '{re.escape(phase)}': 1 request not completed; "
        rf"{method} {API_ROOT}{route} answered 500"
    )
    assert re.fullmatch(expected, line), line
    # The fake answers every injected failure with this body; no output carries it.
    assert "injected failure" not in out + err
    assert not _seed_threads()


@pytest.mark.parametrize(
    ("method", "route", "phase"),
    FRESH_RUN_KINDS,
    ids=[f"{m} {r}" for m, r, _ in FRESH_RUN_KINDS],
)
def test_a_failed_request_of_each_kind_fails_the_run_naming_its_phase(
    method, route, phase, monkeypatch
):
    stack = FakeStack()
    _fail_first(stack, method, route)
    code, out, err = _main(stack, monkeypatch)
    _assert_failed_in(code, out, err, phase, method, route)


@pytest.mark.parametrize(
    ("method", "route", "phase"),
    RERUN_ONLY_KINDS,
    ids=[f"{m} {r}" for m, r, _ in RERUN_ONLY_KINDS],
)
def test_a_failed_request_only_a_rerun_sends_fails_it_naming_its_phase(
    method, route, phase, runs, monkeypatch
):
    stack = runs.stack.clone()
    _fail_first(stack, method, route)
    code, out, err = _main(stack, monkeypatch)
    _assert_failed_in(code, out, err, phase, method, route)


# -- the response audit: every response is judged, at every site -------------------


# Every member of httpx.Response that reads the status, directly or through
# another such member: `test_the_audit_watches_every_status_derived_member` holds
# this equal to what `_status_derived_members` finds in the installed httpx.
STATUS_DERIVED_MEMBERS = (
    "__repr__",
    "has_redirect_location",
    "is_client_error",
    "is_error",
    "is_informational",
    "is_redirect",
    "is_server_error",
    "is_success",
    "raise_for_status",
    "reason_phrase",
)


def _status_derived_members() -> set[str]:
    """The members of the installed httpx.Response whose code reads
    `self.status_code`, or reads another member that does (to a fixpoint)."""
    reads: dict[str, set[str]] = {}
    for name, member in vars(httpx.Response).items():
        code = member.fget if isinstance(member, property) else member
        if not inspect.isfunction(code):
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(code)))
        reads[name] = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        }
    derived = {"status_code"}
    while True:
        more = {name for name, names in reads.items() if names & derived} - derived
        if not more:
            return derived - {"status_code"}
        derived |= more


class _AuditedResponse(httpx.Response):
    """A response whose status reads are watched: the seed reading the status, or
    anything httpx derives from it (STATUS_DERIVED_MEMBERS), before a judge saw
    the response is recorded (`Audit.early_reads`), against the seedtools frame
    that asked. A read from httpx's own code is not the seed's."""

    @property
    def status_code(self) -> int:
        self.__dict__["_audit"].status_read(self, sys._getframe(1))
        return self.__dict__["status_code"]

    @status_code.setter
    def status_code(self, value: int) -> None:
        self.__dict__["status_code"] = value


def _watched(name: str):
    base = vars(httpx.Response)[name]
    if isinstance(base, property):

        def getter(self):
            self.__dict__["_audit"].status_read(self, sys._getframe(1))
            return base.fget(self)

        return property(getter)

    def method(self, *args, **kwargs):
        self.__dict__["_audit"].status_read(self, sys._getframe(1))
        return base(self, *args, **kwargs)

    return method


for _name in STATUS_DERIVED_MEMBERS:
    setattr(_AuditedResponse, _name, _watched(_name))


def _seed_frames(frame) -> list[tuple[str, int]]:
    """The (module, line) of each seedtools frame from `frame` outward."""
    found = []
    while frame is not None:
        path = Path(frame.f_code.co_filename)
        if path.parent == SEEDTOOLS:
            found.append((path.name, frame.f_lineno))
        frame = frame.f_back
    return found


class Audit:
    """Every response one or more seed runs received, and every judgment."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.responses: list[tuple[httpx.Response, list[tuple[str, int]]]] = []
        self.judged: dict[int, tuple[frozenset[int], str]] = {}
        self.early_reads: list[str] = []
        self.sites: set[tuple[str, int]] = set()

    def received(self, response: httpx.Response) -> None:
        """The client's response hook: runs inside the seed's request call."""
        frames = _seed_frames(sys._getframe(1))
        response.__dict__["_audit"] = self
        response.__class__ = _AuditedResponse
        with self.lock:
            self.responses.append((response, frames))
            self.sites.update(frames)

    def judging(self, response: httpx.Response, accept: frozenset[int], judge: str) -> None:
        """`pool.on_judged`."""
        with self.lock:
            self.judged[id(response)] = (accept, judge)

    def status_read(self, response: httpx.Response, frame) -> None:
        if Path(frame.f_code.co_filename).parent != SEEDTOOLS:
            return  # httpx's own reads, and the tests'
        with self.lock:
            if id(response) not in self.judged:
                self.early_reads.append(f"{_describe(response)} at {_seed_frames(frame)[0]}")


def _describe(response: httpx.Response) -> str:
    path = response.request.url.path.removeprefix(API_ROOT)
    return route_of(response.request.method, path)


class Audited:
    """A fresh run with the FRR demo and the NOS lab on, then a rerun of it on a
    population damaged so that every repair path runs, under one Audit. The
    damage is all of a kind the rerun must repair, so it must end with the fresh
    run's population again. Then, on the fresh population, `manual` (the manual's
    sample data) runs twice under the same Audit: once to book, and once after
    `_damage_manual`, so its release, cancel, and repair paths run too."""

    def __init__(self) -> None:
        self.audit = Audit()
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("SEED_FRR", "1")
            patch.setenv("SEED_NOS", "1")
            patch.setattr(pool, "on_judged", self.audit.judging)
            stack = FakeStack()
            self.fresh = _main(stack, patch, audit=self.audit)
            self.fresh_state = stack.state()
            self.damaged = stack.clone()
            self.damage = _damage(self.damaged)
            self.rerun = _main(self.damaged, patch, audit=self.audit)
            self.rerun_state = self.damaged.state()
            patch.setattr(manual, "_sleep", lambda seconds: None)
            stack.add_story_population()
            stack.now = manual.utc_now()
            self.manual_fresh = _main(stack, patch, ["manual"], audit=self.audit)
            self.manual_damage = _damage_manual(stack)
            self.manual_rerun = _main(stack, patch, ["manual"], audit=self.audit)


def _device_id(stack: FakeStack, name: str) -> str:
    return next(d["id"] for d in stack.devices.values() if d["name"] == name)


def _damage(stack: FakeStack) -> list[str]:
    """Undo one row of each kind a rerun repairs; returns what was undone."""
    stack.users["admin2"]["role"] = "user"
    topology = next(iter(stack.topologies.values()))
    topology["canvas_data"] = {"nodes": [], "edges": []}
    stack.ports[_device_id(stack, "L1-Edge-01")].remove("0/5/7")
    stack.ports[_device_id(stack, "nos-lab-srl")].remove("ethernet-1/2")
    hubs = {_device_id(stack, "L1-Hub-01"), _device_id(stack, "L1-Hub-02")}
    stack.connections = [
        c for c in stack.connections if {c["device_a_id"], c["device_b_id"]} != hubs
    ]
    frr = {_device_id(stack, "frr-r1"), _device_id(stack, "frr-r2")}
    stack.connections = [
        c for c in stack.connections if {c["device_a_id"], c["device_b_id"]} != frr
    ]
    stack.groups["Lab Admins"]["members"].pop()
    stack.device_groups["Lab Bravo"]["devices"].discard(_device_id(stack, "L2-Edge-03"))
    (reservation,) = stack.reservations.values()
    reservation["topology_id"] = None
    stack.templates["L1-Switch-256"]["icon"] = None
    return [
        "a seed admin's role",
        "a topology's canvas",
        "an L1 switch's port",
        "a NOS lab port",
        "the L1 hub-to-hub cable",
        "the FRR cable",
        "a Lab Admins member",
        "a Lab Bravo device",
        "the FRR reservation's topology",
        "a seeded template's icon",
    ]


def _damage_manual(stack: FakeStack) -> list[str]:
    """Give `manual`'s rerun a release, a cancel, and a repair to make, and the
    fork-story a booking whose fork history is not the story's."""
    (booked,) = stack.reservations_with_purpose(manual.PURPOSE)
    booked["purpose_category"] = None
    near_end = dict(booked, id=stack.new_id(), end_time=manual.utc_now().isoformat())
    stale = dict(booked, id=stack.new_id(), status="PENDING_PROVISION")
    stack.reservations.update({near_end["id"]: near_end, stale["id"]: stale})
    (drill,) = stack.reservations_with_purpose(manual.FORK_PURPOSE)
    fork = stack.forks[drill["id"]]
    fork["versions"].append(dict(fork["versions"][-1], id=stack.new_id(), version_number=4))
    stack.templates[manual.DYNAMIC_TEMPLATE_NAME]["icon"] = None
    # held-port: a stopped run's provisional topology, and a holder that ended, so the
    # rerun finishes the topology and books all three trunk bookings again.
    (add_on,) = (t for t in stack.topologies.values() if t["name"] == manual.TRUNK_SAVE.topology)
    add_on["name"] = manual.provisional_name(manual.TRUNK_SAVE.topology)
    add_on["canvas_data"] = {"nodes": [], "edges": []}
    (holder,) = stack.reservations_with_purpose(manual.TRUNK_HOLD.purpose)
    holder["status"] = "COMPLETED"
    return [
        "the sample's purpose category",
        "a sample ending now",
        "a stale sample booking",
        "a fourth version on the drill's fork",
        "the sample template's icon",
        "a trunk topology left provisional",
        "the trunk holder ended",
    ]


@pytest.fixture(scope="module")
def audited(small_catalog) -> Audited:
    return Audited()


def test_the_audited_runs_finish_and_the_rerun_repairs_every_damaged_row(audited):
    runs = (audited.fresh, audited.rerun, audited.manual_fresh, audited.manual_rerun)
    assert [code for code, _out, _err in runs] == [0, 0, 0, 0], [err for *_, err in runs]
    assert "reservation-detail: created reservation" in audited.manual_fresh[1]
    manual_rerun = audited.manual_rerun[1]
    assert "reservation-detail: reused reservation" in manual_rerun, audited.manual_damage
    for line in ("Released reservation", "Cancelled reservation", "Set the purpose category"):
        assert line in manual_rerun, line
    assert "Cancelled stale reservation" in audited.rerun[1]
    assert "Restored the admin role on 1 existing seed admin(s)" in audited.rerun[1]
    assert audited.rerun_state == audited.fresh_state, audited.damage


def test_every_response_the_seed_receives_is_judged(audited):
    """Each response went to `expect`, `send_with_retry`, or `best_effort`."""
    unjudged = sorted(
        {
            f"{_describe(response)} at {frames[0]}"
            for response, frames in audited.audit.responses
            if id(response) not in audited.audit.judged
        }
    )
    assert not unjudged, (
        "no judge saw these responses: pass each to pool.expect (or send_with_retry), "
        f"or to pool.best_effort with its route in pool.BEST_EFFORT_ROUTES: {unjudged}"
    )
    assert len(audited.audit.responses) > 1000


def test_no_status_is_read_before_a_judge_sees_the_response(audited):
    early = sorted(set(audited.audit.early_reads))
    assert not early, (
        "the seed read these statuses before a judge saw the response: judge it first "
        f"(pool.expect, send_with_retry, or best_effort): {early}"
    )


def test_the_audit_watches_every_status_derived_member():
    """If httpx grows a member that reads the status, the audit must watch it."""
    assert _status_derived_members() == set(STATUS_DERIVED_MEMBERS), (
        "httpx.Response's status-derived members changed: make STATUS_DERIVED_MEMBERS "
        "equal to _status_derived_members()"
    )


def test_the_audit_sees_a_status_read_through_each_status_derived_member():
    """Each watched member, asked from a seedtools frame before a judge saw the
    response, is recorded as an early read; asked after the judge, it is not."""
    audit = Audit()
    names = ("status_code", *STATUS_DERIVED_MEMBERS)
    for name in names:
        response = httpx.Response(200, request=httpx.Request("GET", f"{BASE}/x/{name}"))
        # Held, as `Audit.received` holds each, so no later response reuses its id.
        audit.responses.append((response, []))
        response.__dict__["_audit"] = audit
        response.__class__ = _AuditedResponse
        if name == "__repr__":
            line = "repr(response)"
        elif name == "raise_for_status":
            line = "response.raise_for_status()"
        else:
            line = f"response.{name}"
        # Code compiled under a seedtools file name reads as the seed's own.
        seed_line = compile(line, str(SEEDTOOLS / "audit_probe.py"), "exec")
        exec(seed_line, {"response": response})
        audit.judging(response, frozenset({200}), "expect")
        exec(seed_line, {"response": response})
    assert [read.split(" at ")[0] for read in audit.early_reads] == [f"GET /x/{n}" for n in names]


def test_every_judge_accepts_only_success_statuses_and_409(audited):
    widened = sorted(
        {
            f"{_describe(response)} at {frames[0]}: {judge} accepts {sorted(accept)}"
            for response, frames in audited.audit.responses
            for accept, judge in [audited.audit.judged.get(id(response), (frozenset(), ""))]
            if any(not (200 <= status < 300 or status == 409) for status in accept)
        }
    )
    assert not widened, (
        "a judge was told to accept a failure: accept the route's success status, "
        f"and 409 only where it means the row exists: {widened}"
    )


def test_best_effort_judges_exactly_the_listed_routes(audited):
    judged_best_effort = {
        _describe(response)
        for response, _frames in audited.audit.responses
        if audited.audit.judged.get(id(response), (None, ""))[1] == "best_effort"
    }
    assert judged_best_effort == set(pool.BEST_EFFORT_ROUTES), (
        "pool.best_effort judged a route pool.BEST_EFFORT_ROUTES does not list, or a "
        "listed route was never judged by it: list it there and in seedtools/cli.py's "
        "docstring, or judge it with pool.expect"
    )


def test_the_cli_docstring_lists_the_best_effort_routes_table():
    listed = re.findall(r"^\s+- `((?:GET|POST|PUT|DELETE) /\S*)`$", cli.__doc__, re.M)
    assert listed == list(pool.BEST_EFFORT_ROUTES), (
        "seedtools/cli.py's docstring must list pool.BEST_EFFORT_ROUTES, in its order"
    )


def _request_sites() -> list[tuple[str, int, int, str]]:
    """Every request call site in seedtools: a `client.<method>(` call or a
    `send_with_retry(` call, as (module, first line, last line, source).

    Its limit: a call on any other name than `client` (for example
    `story.admin.get(`) is not seen as a request site; seedtools binds the httpx
    client to a local `client` before it sends, so every site today is seen."""
    verbs = {"get", "post", "put", "patch", "delete", "request"}
    sites = []
    for path in sorted(SEEDTOOLS.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            client_call = (
                isinstance(func, ast.Attribute)
                and func.attr in verbs
                and isinstance(func.value, ast.Name)
                and func.value.id == "client"
            )
            retry_call = isinstance(func, ast.Name) and func.id == "send_with_retry"
            if client_call or retry_call:
                text = ast.get_source_segment(source, node).splitlines()[0]
                sites.append((path.name, node.lineno, node.end_lineno, text))
    return sites


def test_every_request_site_in_seedtools_runs_in_the_audited_runs(audited):
    """The audit judges what the runs send; a site no run reaches would go unseen."""
    sites = _request_sites()
    assert len(sites) > 30
    seen = audited.audit.sites
    unreached = [
        f"{module}:{first} {text}"
        for module, first, last, text in sites
        if not any(m == module and first <= line <= last for m, line in seen)
    ]
    assert not unreached, (
        "no audited run sends a request from these sites: extend the runs in Audited "
        f"(or the damage in _damage) until one does: {unreached}"
    )


# -- best effort: a failed reservation request warns and the seed finishes ----------


@pytest.mark.parametrize(
    ("method", "route", "consequence"),
    [
        ("GET", "/reservations/", "not checking for a live reservation to reuse"),
        ("DELETE", "/reservations/[^/]+", "the stale reservation stays live"),
        ("POST", "/reservations/", "reservation not created"),
        ("GET", "/reservations/[^/]+", "not waiting for the reservation to go ACTIVE"),
    ],
    ids=["list", "cancel", "create", "poll"],
)
def test_a_failed_best_effort_request_warns_and_the_seed_finishes(
    method, route, consequence, monkeypatch
):
    stack = FakeStack()
    assert _main(stack, monkeypatch, ["frr"])[0] == 0
    # A live reservation over frr-r1 bound to no topology: the next run cancels it.
    (reservation,) = stack.reservations.values()
    reservation["topology_id"] = None
    _fail_first(stack, method, route)
    code, out, err = _main(stack, monkeypatch, ["frr"])
    assert (code, err) == (0, "")
    warnings = [line for line in out.splitlines() if "WARNING" in line]
    path = re.escape(API_ROOT) + route.replace("[^/]+", _ID.pattern)
    assert len(warnings) == 1 and re.fullmatch(
        rf"  WARNING: {method} {path} answered 500; {re.escape(consequence)}", warnings[0]
    ), warnings
    assert "injected failure" not in out


# -- a rerun skips the rows the boundary refuses or a foreign cable holds, says so -----


def _seeded(runs: Runs) -> FakeStack:
    return runs.stack.clone()


def _fabric(cable: dict) -> str:
    """L1 for a cable to an L1 switch port (`0/<slot>/<port>`), else L2."""
    return "L1" if "/" in cable["port_b"] else "L2"


def _cable(stack: FakeStack, *, shared: bool, fabric: str = "L1") -> dict:
    """The first seeded cable of `fabric` whose two devices are grouped and do
    (or do not) share a device group."""
    for cable in stack.connections:
        a = stack.device_group_names(cable["device_a_id"])
        b = stack.device_group_names(cable["device_b_id"])
        if _fabric(cable) == fabric and a and b and bool(a & b) == shared:
            return cable
    raise AssertionError("the seeded stack holds no such cable")


def _fabric_label(cable: dict) -> str:
    return f"{_fabric(cable)} connections"


def _move_a_port(stack: FakeStack, cable: dict) -> dict:
    """A user moves `cable`'s DUT end to another port: the planned row goes
    missing, and its switch port carries the user's cable."""
    moved = {**cable, "id": stack._id(), "port_a": "eth30"}
    stack.connections[stack.connections.index(cable)] = moved
    return moved


def _done(out: str) -> tuple[int, str]:
    """The `Done.` line's connection count, and the line after it."""
    lines = out.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("Done."))
    count = int(re.search(r"(\d+) connections,", lines[at]).group(1))
    return count, lines[at + 1]


def _bulk_creates(stack: FakeStack) -> int:
    return sum(1 for m, p in stack.requests if (m, p) == ("POST", "/cabling/connections/bulk"))


@pytest.mark.parametrize("fabric", ["L1", "L2"])
def test_a_rerun_skips_a_deleted_cross_group_cable_says_so_and_exits_0(fabric, runs, monkeypatch):
    stack = _seeded(runs)
    cable = _cable(stack, shared=False, fabric=fabric)
    stack.connections.remove(cable)
    stack.requests.clear()
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    label = _fabric_label(cable)
    assert f"  WARNING: {label}: 1 planned row(s) not sent: {cabling.NO_SHARED_GROUP}" in out
    assert _done(out) == (
        _done(runs.out)[0] - 1,
        f"Not created: 1 planned connection(s): 1 because {cabling.NO_SHARED_GROUP}.",
    )
    assert _bulk_creates(stack) == 0
    assert len(stack.connections) == len(runs.stack.connections) - 1


def test_a_rerun_recreates_a_deleted_same_group_cable(runs, monkeypatch):
    stack = _seeded(runs)
    stack.connections.remove(_cable(stack, shared=True))
    code, out, _err = _main(stack, monkeypatch)
    assert code == 0
    assert "WARNING" not in out and "Not created:" not in out
    assert stack.state() == runs.rerun_state
    assert _bulk_creates(stack) == 1


def test_a_rerun_recreates_a_cable_whose_port_another_seeded_cable_shares(runs, monkeypatch):
    """A PA device's eth6 is in both fabrics' plans: its L2 cable is no "other
    connection" for its deleted L1 cable, so the L1 one is created again."""
    stack = _seeded(runs)
    l2_ends = {(c["device_a_id"], c["port_a"]) for c in stack.connections if "/" not in c["port_b"]}
    cable = next(
        c
        for c in stack.connections
        if c["port_a"] == "eth6"
        and "/" in c["port_b"]
        and (c["device_a_id"], "eth6") in l2_ends
        and stack.device_group_names(c["device_a_id"]) & stack.device_group_names(c["device_b_id"])
    )
    stack.connections.remove(cable)
    code, out, _err = _main(stack, monkeypatch)
    assert code == 0
    assert "WARNING" not in out and "Not created:" not in out
    assert stack.state() == runs.rerun_state


def test_a_rerun_cables_no_second_link_beside_a_user_s_and_counts_it(runs, monkeypatch):
    """A user moved one seeded cable's DUT end to another port: the planned row is
    missing and one of its ports carries the user's cable."""
    stack = _seeded(runs)
    cable = _cable(stack, shared=True)
    moved = _move_a_port(stack, cable)
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    label = _fabric_label(cable)
    assert f"  WARNING: {label}: 1 planned row(s) not sent: {cabling.PORT_IN_USE}" in out
    assert _done(out) == (
        _done(runs.out)[0] - 1,
        f"Not created: 1 planned connection(s): 1 because {cabling.PORT_IN_USE}.",
    )
    end = (cable["device_b_id"], cable["port_b"])
    on_that_port = [
        c
        for c in stack.connections
        if end in {(c["device_a_id"], c["port_a"]), (c["device_b_id"], c["port_b"])}
    ]
    assert on_that_port == [moved]
    assert _bulk_creates(stack) == 0


def test_not_created_sums_both_fabrics_skips_by_reason(runs, monkeypatch):
    """One cross-group row deleted from each fabric, and one L2 row whose port a
    user's cable took: `Done.` counts three fewer, and the line after it sums the
    two fabrics' skips per reason."""
    stack = _seeded(runs)
    for fabric in ("L1", "L2"):
        stack.connections.remove(_cable(stack, shared=False, fabric=fabric))
    _move_a_port(stack, _cable(stack, shared=True, fabric="L2"))
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    for label, reason in (
        ("L1", cabling.NO_SHARED_GROUP),
        ("L2", cabling.NO_SHARED_GROUP),
        ("L2", cabling.PORT_IN_USE),
    ):
        assert f"  WARNING: {label} connections: 1 planned row(s) not sent: {reason}" in out
    assert _done(out) == (
        _done(runs.out)[0] - 3,
        f"Not created: 3 planned connection(s): 2 because {cabling.NO_SHARED_GROUP}; "
        f"1 because {cabling.PORT_IN_USE}.",
    )
    assert _bulk_creates(stack) == 0


def test_a_rerun_recreates_a_cable_whose_devices_share_only_no_pool(runs, monkeypatch):
    """No Pool is a device group like any other for the boundary: two devices in
    different labs that are both in No Pool too share a group, so their deleted
    cable is created again (the seed predicts it, and the fake allows it)."""
    stack = _seeded(runs)
    cable = _cable(stack, shared=False)
    stack.connections.remove(cable)
    stack.device_groups["No Pool"]["devices"].update({cable["device_a_id"], cable["device_b_id"]})
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    assert "WARNING" not in out and "Not created:" not in out
    assert _bulk_creates(stack) == 1
    assert len(stack.connections) == len(runs.stack.connections)


def test_the_membership_read_holds_every_group_on_every_page():
    """Nine groups and No Pool, read three a page (`small_catalog`): every
    device's groups, No Pool included."""
    stack = FakeStack()
    devices = [stack._id() for _ in range(9)]
    for i, device in enumerate(devices):
        group = {"id": stack._id(), "devices": {device}, "permissions": set()}
        stack.device_groups[f"Group {i}"] = group
    stack.device_groups["No Pool"]["devices"].add(devices[8])
    membership = cabling.device_group_membership(stack.client())
    ids = {n: g["id"] for n, g in stack.device_groups.items()}
    expected = {d: {ids[f"Group {i}"]} for i, d in enumerate(devices)}
    expected[devices[8]].add(ids["No Pool"])
    assert membership == expected
    pages = [p for m, p in stack.requests if p == "/inventory/device-groups"]
    assert len(pages) == 4


def test_a_rejection_the_seed_did_not_predict_still_fails_the_rerun(runs, monkeypatch):
    stack = _seeded(runs)
    cable = _cable(stack, shared=True)
    stack.connections.remove(cable)
    stack.refuse_row = lambda row: "refused" if row["port_b"] == cable["port_b"] else None
    code, out, err = _main(stack, monkeypatch)
    assert code == 1 and "Done." not in out
    assert re.fullmatch(
        rf"Seed failed in phase '(L1|L2) Cabling Connections': 1 row not completed; "
        rf"POST {API_ROOT}/cabling/connections/bulk answered 200: 1 of 1 row\(s\) .*",
        err.strip(),
    ), err


def test_the_membership_is_read_only_when_a_fabric_has_a_row_it_might_send(runs, monkeypatch):
    """A rerun on a complete population reads no device-group membership; a fresh
    run reads it once for both fabrics, after the connection listing."""
    detail = re.compile(r"/inventory/device-groups/[^/]+")
    assert not [p for m, p in runs.rerun_requests if m == "GET" and detail.fullmatch(p)]
    reads = [p for m, p in runs.stack.requests if m == "GET" and detail.fullmatch(p)]
    groups_listed = [p for m, p in runs.stack.requests if p == "/inventory/device-groups"]
    # A fresh stack's one group is No Pool: one listing, one read.
    assert len(reads) == 1 and len(groups_listed) >= 1
    first = [p for _m, p in runs.stack.requests]
    assert first.index("/cabling/connections") < first.index(reads[0])


def test_the_fake_refuses_a_cross_group_row_only_while_the_boundary_is_on():
    stack = FakeStack()
    a, b, c = (stack._id() for _ in range(3))
    stack.device_groups["Lab A"] = {"id": stack._id(), "devices": {a, c}, "permissions": set()}
    stack.device_groups["Lab B"] = {"id": stack._id(), "devices": {b}, "permissions": set()}
    no_pool = stack.device_groups["No Pool"]["devices"]
    no_pool.update({"np1", "np2"})
    stack.device_groups["Lab B"]["devices"].add("np2")
    rows = [
        _row(a, "eth1", b, "eth1"),
        _row(a, "eth2", c, "eth2"),
        _row(a, "eth3", "x", "e"),
        _row("np1", "eth1", "np2", "eth1"),
        _row("np1", "eth2", b, "eth2"),
    ]
    report = stack.client().post(f"{BASE}/cabling/connections/bulk", json={"items": rows}).json()
    assert [r["status"] for r in report["rows"]] == [
        "rejected",
        "created",
        "created",
        "created",
        "rejected",
    ]
    stack.enforce_device_group_boundaries = False
    report = stack.client().post(f"{BASE}/cabling/connections/bulk", json={"items": rows}).json()
    assert report["rejected"] == 0


def test_boundary_refuses_mirrors_the_route_rule():
    membership = {
        "a": {"g1"},
        "b": {"g2"},
        "c": {"g1", "g2"},
        "pool-only": {"no-pool"},
        "a-and-pool": {"g1", "no-pool"},
        "b-and-pool": {"g2", "no-pool"},
    }
    cases = {
        ("a", "b"): True,
        ("a", "c"): False,
        ("b", "c"): False,
        ("a", "ungrouped"): False,
        ("ungrouped", "b"): False,
        # No Pool is a group like any other: sharing it is sharing a group.
        ("a-and-pool", "b-and-pool"): False,
        ("pool-only", "a-and-pool"): False,
        ("pool-only", "b"): True,
    }
    for (x, y), refused in cases.items():
        assert cabling.boundary_refuses(_row(x, "p", y, "q"), membership) is refused, (x, y)


@pytest.mark.parametrize(
    ("setup", "outcome"),
    [
        ("absent", cabling.CREATED),
        ("listed the other way round", cabling.EXISTED),
        ("listed, and a port carries another cable too", cabling.EXISTED),
        ("a port carries another cable", cabling.PORT_IN_USE),
        ("devices in groups sharing none", cabling.NO_SHARED_GROUP),
    ],
)
def test_ensure_connection_sends_only_what_the_boundary_allows_on_free_ports(setup, outcome):
    stack = FakeStack()
    a, b = stack._id(), stack._id()
    if setup == "listed the other way round":
        stack.connections.append({"id": stack._id(), **_row(b, "eth2", a, "eth1")})
    elif setup == "listed, and a port carries another cable too":
        stack.connections.append({"id": stack._id(), **_row(a, "eth1", b, "eth2")})
        stack.connections.append({"id": stack._id(), **_row(b, "eth2", stack._id(), "eth9")})
    elif setup == "a port carries another cable":
        stack.connections.append({"id": stack._id(), **_row(b, "eth2", stack._id(), "eth9")})
    elif setup == "devices in groups sharing none":
        stack.device_groups["G1"] = {"id": stack._id(), "devices": {a}, "permissions": set()}
        stack.device_groups["G2"] = {"id": stack._id(), "devices": {b}, "permissions": set()}
    before = len(stack.connections)
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") == outcome
    assert len(stack.connections) == before + (outcome == cabling.CREATED)


def test_a_seed_account_missing_from_the_listing_fails_the_memberships(monkeypatch):
    """A seed account the user listing does not hold (an existing account under
    another username answers 409 too) fails the phase instead of being skipped."""
    stack = FakeStack()

    def without_user4(request):
        if request.method == "GET" and request.url.path == f"{API_ROOT}/auth/users":
            with stack.lock:
                listed = [u for u in stack.users.values() if u["username"] != "user4"]
            response = FakeStack._page(listed, dict(request.url.params))
            response.request = request
            return response
        return None

    stack.on_request = without_user4
    code, out, err = _main(stack, monkeypatch)
    assert code == 1
    assert "Done." not in out
    assert err.strip().splitlines()[-1] == (
        "Seed failed in phase 'Group Members': 1 request not completed; "
        f"GET {API_ROOT}/auth/users answered 200: no account named 'user4' is listed"
    )
    assert not _seed_threads()


def test_a_refused_login_exits_1_naming_the_login_and_not_the_body(monkeypatch):
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/login", 1, 422)
    code, out, err = _main(stack, monkeypatch)
    assert code == 1
    assert err.strip() == (
        "Seed failed in phase 'Login': 1 request not completed; "
        f"POST {API_ROOT}/auth/login answered 422"
    )
    assert "injected failure" not in out + err


@pytest.mark.parametrize(
    ("command", "phase"),
    [(["acl"], "ACL Test Fixtures"), (["nos"], "NOS test lab")],
)
def test_a_subcommand_s_failure_is_named_by_the_subcommand(command, phase, monkeypatch):
    stack = FakeStack()
    stack.fail_on = ("POST", "/inventory/devices", 1, 500)
    # The acl fixtures need a usable template to reach a device create.
    fields = [{"key": k} for k in inventory.SEED_DEVICE_FIELD_KEYS]
    stack.templates["dut"] = {
        "id": stack._id(),
        "name": "dut",
        "template_type": "device",
        "sections": [{"fields": fields}],
    }
    code, _out, err = _main(stack, monkeypatch, command)
    assert code == 1
    assert err.strip() == (
        f"Seed failed in phase {phase!r}: 1 request not completed; "
        f"POST {API_ROOT}/inventory/devices answered 500"
    )


def test_the_failure_line_counts_what_was_left_undone():
    error = SeedRequestError("POST", "/api/x", 200, "3 of 5 rows rejected", count=7, unit="row")
    error.phase = "L2 Cabling Connections"
    assert failure_line(error) == (
        "Seed failed in phase 'L2 Cabling Connections': 7 rows not completed; "
        "POST /api/x answered 200: 3 of 5 rows rejected"
    )


# -- idempotence: a rerun after a stop completes the population ----------------------


def _second_switch_slot_3(runs: Runs) -> int:
    """The place, among the clean run's port creates, of the first create of the
    second L1 switch's slot 3: a run stopped there leaves that switch with slots
    0 to 2 only."""
    slot_3 = [i for i, body in enumerate(runs.port_creates, 1) if body["name_prefix"] == "0/3/"]
    per_switch = len(slot_3) // (cli.NUM_EDGE_SWITCHES + cli.NUM_HUB_SWITCHES)
    return slot_3[per_switch]


@pytest.mark.parametrize(
    "stop",
    ["a switch's later ports", "a fabric's later batches", "a canvas", "group members"],
)
def test_a_rerun_completes_what_a_stopped_run_left_short(stop, runs, monkeypatch):
    fail_on = {
        "a switch's later ports": (
            "POST",
            "/inventory/devices/[^/]+/ports/bulk",
            _second_switch_slot_3(runs),
            500,
        ),
        "a fabric's later batches": ("POST", "/cabling/connections/bulk", 2, 500),
        "a canvas": ("PUT", "/cabling/topologies/[^/]+", 3, 500),
        "group members": ("POST", "/auth/groups/[^/]+/members", 5, 500),
    }[stop]
    stack = FakeStack()
    stack.fail_on = fail_on
    code, _out, _err = _main(stack, monkeypatch)
    assert code == 1
    assert stack.state() != runs.rerun_state, "the stop left nothing short"
    stack.fail_on = None
    code, out, _err = _main(stack, monkeypatch)
    assert code == 0 and "\nDone. " in out
    assert stack.state() == runs.rerun_state


def test_a_rerun_on_a_complete_population_creates_nothing(runs):
    assert runs.rerun_state == runs.stack.state()
    creates = {
        ("POST", "/cabling/connections/bulk"),
        ("POST", "/cabling/connections"),
        ("POST", "/cabling/topologies"),
        ("PUT", "/cabling/topologies/{id}"),
        ("POST", "/inventory/devices/{id}/ports/bulk"),
    }
    sent = {(m, route_of(m, p).split(" ", 1)[1]) for m, p in runs.rerun_requests}
    assert not creates & sent


def _device_with_ports(stack: FakeStack, names: list[str]) -> str:
    did = stack._id()
    stack.devices[did] = {"id": did, "name": f"dev-{did[-4:]}"}
    stack.ports[did] = list(names)
    return did


def _port_creates(stack: FakeStack) -> list[tuple[str, str]]:
    return [(m, p) for m, p in stack.requests if p.endswith("/ports/bulk")]


def test_ensure_ports_creates_only_the_missing_stretches(monkeypatch):
    monkeypatch.setattr(inventory, "PORTS_BULK_MAX", 200)
    stack = FakeStack()
    did = _device_with_ports(stack, ["eth1", "eth2", "eth3", "eth7", "eth9", "other"])
    sent: list[dict] = []
    stack.on_request = lambda r: sent.append(_json(r)) if r.url.path.endswith("/bulk") else None
    created = inventory.create_ports(stack.client(), did, "tpl", count=10, prefix="eth")
    assert created == 5
    assert [(b["starting_index"], b["instances"]) for b in sent] == [(4, 3), (8, 1), (10, 1)]
    assert sorted(stack.ports[did]) == sorted([f"eth{i}" for i in range(1, 11)] + ["other"])
    stack.requests.clear()
    assert inventory.create_ports(stack.client(), did, "tpl", count=10, prefix="eth") == 0
    assert _port_creates(stack) == []


def test_a_fresh_device_gets_its_ports_in_creates_of_at_most_200(monkeypatch):
    monkeypatch.setattr(inventory, "PORTS_BULK_MAX", 200)
    stack = FakeStack()
    did = _device_with_ports(stack, [])
    sent: list[dict] = []
    stack.on_request = lambda r: sent.append(_json(r)) if r.url.path.endswith("/bulk") else None
    assert inventory.create_ports(stack.client(), did, "tpl", count=450, prefix="eth") == 450
    assert [(b["starting_index"], b["instances"]) for b in sent] == [
        (1, 200),
        (201, 200),
        (401, 50),
    ]


def test_an_l1_switch_missing_one_slot_gets_only_that_slot(monkeypatch):
    monkeypatch.setattr(inventory, "PORTS_BULK_MAX", 200)
    stack = FakeStack()
    have = [f"0/{slot}/{p}" for slot in range(8) if slot != 3 for p in range(1, 33)]
    did = _device_with_ports(stack, have)
    sent: list[dict] = []
    stack.on_request = lambda r: sent.append(_json(r)) if r.url.path.endswith("/bulk") else None
    assert inventory.create_l1_switch_ports(stack.client(), did, "tpl") == 32
    assert [(b["name_prefix"], b["starting_index"], b["instances"]) for b in sent] == [
        ("0/3/", 1, 32)
    ]


def _json(request: httpx.Request) -> dict:
    return json.loads(request.content)


def _row(a: str, pa: str, b: str, pb: str) -> dict:
    return {"device_a_id": a, "port_a": pa, "device_b_id": b, "port_b": pb}


def test_a_fabric_gets_only_its_absent_rows_whichever_way_round_they_are_stored(monkeypatch):
    monkeypatch.setattr(cabling, "BULK_BATCH", 200)
    stack = FakeStack()
    a, b, c = (str(stack._id()) for _ in range(3))
    # The stack holds the first planned row stored the other way round.
    stack.connections.append({"id": stack._id(), **_row(b, "0/0/1", a, "eth1")})
    rows = cabling.l1_connection_rows([a, c], [], [b], [])
    result = cabling.send_missing(
        stack.client(), "L1", rows, cabling.StackCabling(stack.client(), rows)
    )
    assert (result.planned, result.created, result.not_sent) == (12, 11, {})
    assert len(stack.connections) == 12
    stack.requests.clear()
    again = cabling.send_missing(
        stack.client(), "L1", rows, cabling.StackCabling(stack.client(), rows)
    )
    assert (again.planned, again.created) == (12, 0)
    assert [p for m, p in stack.requests if m == "POST"] == []


# -- issue #2246: a connection is sent only when it was confirmed absent ---------------


CONNECTIONS_PATH = f"{API_ROOT}/cabling/connections"


def _delete_between_pages(stack: FakeStack, *deletes: tuple[str | None, dict]) -> None:
    """For each (device id or None, connection) pair, the connection is deleted right
    before the first later page of that device's listing (None: of every connection) is
    answered, so each later row of the listing moves up by one, as on the real route."""
    pending = list(deletes)

    def delete_first(request: httpx.Request) -> None:
        if request.method == "GET" and request.url.path == CONNECTIONS_PATH:
            if int(request.url.params["skip"]) > 0:
                device = request.url.params.get("device_id")
                for due in [d for d in pending if d[0] == device]:
                    pending.remove(due)
                    stack.connections.remove(due[1])

    stack.on_request = delete_first


def _device_reads(stack: FakeStack) -> list[str | None]:
    """Records, from now on, the `device_id` of each first page of a connection listing
    (None for the listing of every connection)."""
    reads: list[str | None] = []

    def record(request: httpx.Request) -> None:
        if request.method == "GET" and request.url.path == CONNECTIONS_PATH:
            if request.url.params["skip"] == "0":
                reads.append(request.url.params.get("device_id"))

    stack.on_request = record
    return reads


def _hold(stack: FakeStack, rows: list[dict]) -> list[dict]:
    held = [{"id": stack._id(), **row} for row in rows]
    stack.connections.extend(held)
    return held


def _seed_fabric(stack: FakeStack, rows: list[dict]) -> cabling.FabricResult:
    client = stack.client()
    return cabling.send_missing(client, "L1", rows, cabling.StackCabling(client, rows))


def _at_index_3(stack: FakeStack, cable: dict) -> dict:
    """Put `cable` first on the second page (of 3) and return the first listed one: a
    delete of that one between the two pages hides `cable` from the walk."""
    stack.connections.remove(cable)
    stack.connections.insert(3, cable)
    return stack.connections[0]


def test_a_planned_cable_the_walk_missed_is_not_sent_again():
    stack = FakeStack()
    a, b, switch = (stack._id() for _ in range(3))
    rows = cabling.l1_connection_rows([a, b], [], [switch], [])
    held = _hold(stack, rows)
    _delete_between_pages(stack, (None, held[0]))
    result = _seed_fabric(stack, rows)
    assert (result.planned, result.created, result.not_sent) == (12, 0, {})
    assert stack.connections == held[1:]
    # The next run finds the deleted one absent, and sends that one alone.
    assert _seed_fabric(stack, rows).created == 1
    assert len(stack.connections) == len(rows)
    assert {cabling.connection_key(c) for c in stack.connections} == {
        cabling.connection_key(r) for r in rows
    }


@pytest.mark.parametrize("end", ["a", "b"])
def test_no_planned_cable_lands_on_the_port_of_a_missed_one_outside_the_plan(end):
    """A user's cable holds one port of an absent planned row, whichever end that is,
    and the walk misses it; the other absent row, whose ports are free, is sent."""
    stack = FakeStack()
    a, b, switch, other = (stack._id() for _ in range(4))
    rows = cabling.l1_connection_rows([a, b], [], [switch], [])
    held = _hold(stack, rows[2:])
    (users,) = _hold(stack, [_row(rows[0][f"device_{end}_id"], rows[0][f"port_{end}"], other, "x")])
    _delete_between_pages(stack, (None, _at_index_3(stack, users)))
    result = _seed_fabric(stack, rows)
    assert (result.created, result.not_sent) == (1, {cabling.PORT_IN_USE: 1})
    keys = [cabling.connection_key(c) for c in stack.connections]
    assert cabling.connection_key(rows[0]) not in keys
    assert keys.count(cabling.connection_key(rows[1])) == 1
    assert len(stack.connections) == len(held) + 1  # one deleted, the user's, one sent


@pytest.mark.parametrize("shared", [True, False], ids=["same group", "cross group"])
def test_a_rerun_whose_walk_misses_a_cable_neither_sends_nor_reports_it(shared, runs, monkeypatch):
    """Through `cli.main`: the missed cable counts as present, also when cabling would
    refuse it now (its devices share no group), so no line calls it not created."""
    stack = _seeded(runs)
    gone = _at_index_3(stack, _cable(stack, shared=shared))
    expected = [c for c in stack.connections if c is not gone]
    _delete_between_pages(stack, (None, gone))
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    assert stack.connections == expected
    assert _bulk_creates(stack) == 0
    assert "WARNING" not in out and "Not created:" not in out
    assert _done(out)[0] == _done(runs.out)[0]


def test_only_a_missing_row_s_devices_are_read_and_each_once():
    """None on an empty stack or for a fabric with no missing row; for missing rows one listing for
    each of their devices, shared by the two fabrics."""
    stack = FakeStack()
    a, b, l1, l2 = (stack._id() for _ in range(4))
    first = cabling.l1_connection_rows([a, b], [], [l1], [])
    second = cabling.l2_connection_rows([a, b], [], [l2], [])

    def run() -> list[str | None]:
        reads = _device_reads(stack)
        client = stack.client()
        both = cabling.StackCabling(client, first + second)
        cabling.send_missing(client, "L1", first, both)
        cabling.send_missing(client, "L2", second, both)
        return reads

    assert run() == [None]
    assert len(stack.connections) == len(first + second)
    assert run() == [None]
    gone = {cabling.connection_key(first[0]), cabling.connection_key(second[0])}
    stack.connections = [c for c in stack.connections if cabling.connection_key(c) not in gone]
    assert run() == [None, a, l1, l2]
    assert len(stack.connections) == len(first + second)


def test_every_run_warns_once_of_planned_cables_listed_more_than_once(runs, monkeypatch):
    """Two planned cables have copies, one of each fabric: one stored twice, one three
    times and one copy the other way round. A user's doubled cable is not counted."""
    stack = _seeded(runs)
    l1, l2 = (_cable(stack, shared=True, fabric=fabric) for fabric in ("L1", "L2"))
    turned = _row(l2["device_b_id"], l2["port_b"], l2["device_a_id"], l2["port_a"])
    users = _row(stack._id(), "x", stack._id(), "y")
    ends = ("device_a_id", "port_a", "device_b_id", "port_b")
    _hold(stack, [{k: c[k] for k in ends} for c in (l1, l2)] + [turned, users, users])
    before = list(stack.connections)
    for _run in range(2):
        code, out, err = _main(stack, monkeypatch)
        assert (code, err) == (0, "")
        assert [line for line in out.splitlines() if "WARNING" in line] == [
            f"  WARNING: 2 planned connection(s) listed more than once; {cabling.COPIES_KEPT}"
        ]
        assert stack.connections == before


def test_copies_only_the_l2_fabric_s_reads_found_are_counted(runs, monkeypatch):
    """The walk misses both copies of an L2 cable (two others are deleted between its
    first two pages), so only the L2 fabric's own reads list them. The L1 fabric has no
    missing row and reads no device."""
    stack = _seeded(runs)
    cable = _cable(stack, shared=True, fabric="L2")
    stack.connections.remove(cable)
    stack.connections[3:3] = [cable, {**cable, "id": stack._id()}]
    gone = stack.connections[:2]
    expected = stack.connections[2:]
    _delete_between_pages(stack, *((None, c) for c in gone))
    code, out, err = _main(stack, monkeypatch)
    assert (code, err) == (0, "")
    assert [line for line in out.splitlines() if "WARNING" in line] == [
        f"  WARNING: 1 planned connection(s) listed more than once; {cabling.COPIES_KEPT}"
    ]
    assert stack.connections == expected


@pytest.mark.parametrize("missed", ["the cable itself", "another cable on its port"])
def test_ensure_connection_sends_nothing_when_its_first_look_missed_a_cable(missed):
    """A lab's single cable between two devices of more than a page (3) of cables. The
    cable itself is listed under both, so it is missed only when both listings move."""
    stack = FakeStack()
    a, b, other = (stack._id() for _ in range(3))
    fill_a = _hold(stack, [_row(a, f"p{i}", other, f"a{i}") for i in range(3)])
    fill_b = _hold(stack, [_row(b, f"p{i}", other, f"b{i}") for i in range(3)])
    if missed == "the cable itself":
        _hold(stack, [_row(b, "eth2", a, "eth1")])
        deletes = [(a, fill_a[0]), (b, fill_b[0])]
        outcome = cabling.EXISTED
    else:
        _hold(stack, [_row(a, "eth1", other, "eth9")])
        deletes = [(a, fill_a[0])]
        outcome = cabling.PORT_IN_USE
    _hold(stack, [_row(d, "last", other, d) for d in (a, b)])
    gone = [cable for _device, cable in deletes]
    expected = [c for c in stack.connections if c not in gone]
    _delete_between_pages(stack, *deletes)
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") == outcome
    assert stack.connections == expected


def test_ensure_connection_warns_of_a_cable_listed_more_than_once(capsys):
    stack = FakeStack()
    a, b = stack._id(), stack._id()
    _hold(stack, [_row(a, "eth1", b, "eth2"), _row(a, "eth3", b, "eth3")])
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") == cabling.EXISTED
    assert capsys.readouterr().out == "", "one copy, read under both devices, is no second one"
    _hold(stack, [_row(b, "eth2", a, "eth1")])
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") == cabling.EXISTED
    assert capsys.readouterr().out == (
        f"  WARNING: the connection {a}:eth1 to {b}:eth2 is listed 2 times; {cabling.COPIES_KEPT}\n"
    )
    assert len(stack.connections) == 3


# -- each helper: a 500 fails with route and status, a 409 does not --------------------


def test_fetch_all_items_fails_on_a_failed_later_page_instead_of_answering_part():
    stack = FakeStack()
    for i in range(7):
        stack.users[f"u{i}"] = {"id": stack._id(), "username": f"u{i}", "email": "", "role": ""}
    stack.fail_on = ("GET", "/auth/users", 2, 500)
    with pytest.raises(SeedRequestError) as raised:
        seed_client.fetch_all_items(stack.client(), f"{BASE}/auth/users", page_size=3)
    assert str(raised.value) == f"GET {API_ROOT}/auth/users answered 500"
    assert [p for m, p in stack.requests] == ["/auth/users", "/auth/users"]


# -- issue #1991: a listing walk asks for at most LISTING_MAX_PAGES pages ---------------

# The bound, written out so a change of the seed's copy fails these tests too.
SEED_LISTING_BOUND = 200
UNENDED = f"GET {API_ROOT}/auth/users answered 200: the listing did not end within 200 pages"


class _ListingHardStop(BaseException):
    """Raised by the fake listing past the bound. Not an Exception, so neither the
    walk nor `send_with_retry` catches it: a walk without its bound fails at once."""


def _listing_client(page_rows, total) -> tuple[httpx.Client, list[httpx.Request]]:
    """A client whose `GET .../auth/users` answers the n-th request (from 0) with
    `page_rows(n, skip, limit)` rows and `total`; request SEED_LISTING_BOUND + 1 raises
    _ListingHardStop."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) > SEED_LISTING_BOUND:
            raise _ListingHardStop(f"request {len(seen)} for the listing")
        skip = int(request.url.params["skip"])
        limit = int(request.url.params["limit"])
        rows = page_rows(len(seen) - 1, skip, limit)
        return httpx.Response(200, json={"items": rows, "total": total})

    return httpx.Client(transport=httpx.MockTransport(handle)), seen


def _same_full_page(page: int, skip: int, limit: int) -> list[dict]:
    return [{"id": f"u{i}"} for i in range(limit)]


def _honest_rows(held: int):
    def page_rows(page: int, skip: int, limit: int) -> list[dict]:
        return [{"id": f"u{i}"} for i in range(skip, min(skip + limit, held))]

    return page_rows


def _walk_users(kind: str, client: httpx.Client) -> list[dict]:
    if kind == "fetch_all_items":
        return seed_client.fetch_all_items(client, f"{BASE}/auth/users", page_size=3)
    return users._all_accounts(client)


def _page_of(kind: str) -> int:
    return 3 if kind == "fetch_all_items" else users.ACCOUNTS_PAGE


LISTING_WALKS = ["fetch_all_items", "_all_accounts"]


def test_the_seeds_listing_bound_is_the_services_page_bound():
    """The seed keeps its own copy of the services' shared page bound (it does not
    import herd_common); the two must stay one number."""
    from herd_common.upstream_body import LIST_WALK_MAX_PAGES

    assert seed_client.LISTING_MAX_PAGES == LIST_WALK_MAX_PAGES == SEED_LISTING_BOUND


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", LISTING_WALKS)
@pytest.mark.parametrize("case", ["never-ends-huge-total", "honest-total-one-page-over-the-bound"])
def test_a_listing_not_ended_within_the_bound_stops_the_seed(kind, case):
    """Issue #1991: a listing that has not ended after 200 pages (the stack answers new
    rows for ever, or its `total` is past what 200 pages hold) gets exactly 200 requests and
    raises SeedRequestError with the fixed line, so the run exits 1 with its failure
    line; it never builds on the rows read. With the bound removed, request 201
    raises _ListingHardStop and the test fails at once."""
    page = _page_of(kind)
    if case == "never-ends-huge-total":
        client, seen = _listing_client(_honest_rows(10**9), 10**9)
    else:
        held = SEED_LISTING_BOUND * page + 1
        client, seen = _listing_client(_honest_rows(held), held)
    with pytest.raises(SeedRequestError) as raised:
        _walk_users(kind, client)
    assert str(raised.value) == UNENDED
    raised.value.phase = "users"
    assert (
        failure_line(raised.value)
        == f"Seed failed in phase 'users': 1 request not completed; {UNENDED}"
    )
    assert [int(r.url.params["skip"]) for r in seen] == [
        n * page for n in range(SEED_LISTING_BOUND)
    ]


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", LISTING_WALKS)
def test_a_listing_that_ends_at_exactly_the_bound_is_read_whole(kind):
    """The control: a listing whose `total` is exactly 200 full pages is read whole in
    200 requests; a bound one page too small refuses it."""
    page = _page_of(kind)
    held = SEED_LISTING_BOUND * page
    client, seen = _listing_client(_honest_rows(held), held)
    assert _walk_users(kind, client) == [{"id": f"u{i}"} for i in range(held)]
    assert len(seen) == SEED_LISTING_BOUND


@pytest.mark.parametrize("kind", LISTING_WALKS)
def test_a_short_page_ends_a_listing_whose_total_claims_more(kind):
    """Issue #1991: a page shorter than the page size ends the walk even when `total`
    claims more rows (the walk used to stop on `total` alone, so a stack whose `total`
    ran ahead of its rows was asked for page after page)."""
    page = _page_of(kind)
    client, seen = _listing_client(_honest_rows(page + 1), 10**9)
    assert _walk_users(kind, client) == [{"id": f"u{i}"} for i in range(page + 1)]
    assert len(seen) == 2


# -- issue #2021: a listing walk counts distinct rows and checks its total --------------

NOTIFICATIONS = f"{API_ROOT}/notifications/notifications"


def _walk_notifications(client: httpx.Client) -> list[dict]:
    return manual._all_notifications(client)


EVERY_WALK = {
    "fetch_all_items": (lambda c: _walk_users("fetch_all_items", c), "/auth/users"),
    "_all_accounts": (users._all_accounts, "/auth/users"),
    "_all_notifications": (_walk_notifications, "/notifications/notifications"),
}
_PAGES = {"_all_notifications": manual.NOTIFICATION_PAGE}


def _size(kind: str) -> int:
    return _PAGES.get(kind) or _page_of(kind)


def _raw_listing_client(answer) -> tuple[httpx.Client, list[int]]:
    """A client answering the listing's n-th request (from 0), asked at offset `start`,
    with `answer(n, start, limit)`: a dict as JSON, bytes as they are. Records the
    offsets; request SEED_LISTING_BOUND + 1 raises _ListingHardStop."""
    starts: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        starts.append(int(params["skip"] if "skip" in params else params["offset"]))
        if len(starts) > SEED_LISTING_BOUND:
            raise _ListingHardStop(f"request {len(starts)} for the listing")
        body = answer(len(starts) - 1, starts[-1], int(params["limit"]))
        if isinstance(body, bytes):
            return httpx.Response(200, content=body)
        return httpx.Response(200, json=body)

    return httpx.Client(transport=httpx.MockTransport(handle)), starts


_ABSENT = object()
UNUSABLE_SEED_TOTALS = {
    "true": True,
    "false": False,
    "minus-one": -1,
    "null": None,
    "string": "500",
    "with-a-fraction": 6.0,
    "absent": _ABSENT,
}


@pytest.mark.parametrize("kind", EVERY_WALK)
@pytest.mark.parametrize("total", UNUSABLE_SEED_TOTALS.values(), ids=UNUSABLE_SEED_TOTALS.keys())
def test_a_listing_page_without_a_usable_total_stops_the_seed(kind, total):
    """A full page whose `total` is a boolean or negative used to end the walk with that
    page as the whole listing, and an absent, null, or string one raised a KeyError or a
    TypeError outside the seed's failure line. Each now fails naming the route."""
    walk, route = EVERY_WALK[kind]

    def answer(page: int, start: int, limit: int) -> dict:
        body: dict = {"items": _honest_rows(2 * limit)(page, start, limit)}
        if total is not _ABSENT:
            body["total"] = total
        return body

    client, starts = _raw_listing_client(answer)
    with pytest.raises(SeedRequestError) as raised:
        walk(client)
    assert str(raised.value) == (
        f"GET {API_ROOT}{route} answered 200: the listing page has no usable total"
    )
    assert starts == [0]


UNREADABLE_LISTING_PAGES = {
    "not-json": b"<html>listing-marker</html>",
    "too-deep": b"[" * 100_000 + b"]" * 100_000,
    "a-list": b"[]",
    "no-items": b'{"total": 1}',
    "items-not-a-list": b'{"items": {"id": "u1"}, "total": 1}',
    "row-not-an-object": b'{"items": ["listing-marker"], "total": 1}',
    "row-without-an-id": b'{"items": [{"name": "listing-marker"}], "total": 1}',
    "row-id-not-a-string": b'{"items": [{"id": ["listing-marker"]}], "total": 1}',
}


@pytest.mark.parametrize("kind", EVERY_WALK)
@pytest.mark.parametrize(
    "body", UNREADABLE_LISTING_PAGES.values(), ids=UNREADABLE_LISTING_PAGES.keys()
)
def test_a_listing_page_that_cannot_be_read_stops_the_seed(kind, body):
    walk, route = EVERY_WALK[kind]
    client, _starts = _raw_listing_client(lambda page, start, limit: body)
    with pytest.raises(SeedRequestError) as raised:
        walk(client)
    assert str(raised.value) == (
        f"GET {API_ROOT}{route} answered 200: the listing page could not be read"
    )


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", EVERY_WALK)
def test_a_stack_that_repeats_its_first_page_stops_the_seed(kind):
    """A stack that ignores the offset and answers page 1 again, with a `total` of two
    pages, used to end the walk with page 1 twice and page 2 never read. The accounts
    walk (oldest first, so a repeat is never honest) fails on the second page; the two
    that may meet a newest-first listing drop repeats, never reach `total`, and fail at
    the page bound."""
    walk, route = EVERY_WALK[kind]
    size = _size(kind)
    client, starts = _raw_listing_client(
        lambda page, start, limit: {"items": _same_full_page(page, start, limit), "total": 2 * size}
    )
    with pytest.raises(SeedRequestError) as raised:
        walk(client)
    if kind == "_all_accounts":
        assert starts == [0, size]
        reason = "the listing repeated a row"
    else:
        assert len(starts) == SEED_LISTING_BOUND
        reason = "the listing did not end within 200 pages"
    assert str(raised.value) == f"GET {API_ROOT}{route} answered 200: {reason}"


@pytest.mark.parametrize("kind", EVERY_WALK)
def test_an_honest_two_page_listing_is_read_whole(kind):
    """The control: an integer `total` ends the walk after the page that reaches it."""
    walk, _route = EVERY_WALK[kind]
    size = _size(kind)
    client, starts = _raw_listing_client(
        lambda page, start, limit: {
            "items": _honest_rows(2 * size)(page, start, limit),
            "total": 2 * size,
        }
    )
    assert walk(client) == [{"id": f"u{i}"} for i in range(2 * size)]
    assert starts == [0, size]


@pytest.mark.parametrize("kind", ["fetch_all_items", "_all_notifications"])
def test_a_row_created_during_a_newest_first_walk_is_dropped_not_doubled(kind):
    """Why those two drop a repeat: on a newest-first listing a row created after page 1
    was read pushes that page's last row onto page 2 again, an honest answer. Every row
    held when the walk began is read once."""
    walk, _route = EVERY_WALK[kind]
    size = _size(kind)
    held = [{"id": f"u{i}"} for i in range(2 * size)]

    def answer(page: int, start: int, limit: int) -> dict:
        now = held if page == 0 else [{"id": "new"}, *held]
        return {"items": now[start : start + limit], "total": len(now)}

    client, starts = _raw_listing_client(answer)
    assert walk(client) == held
    assert starts == [0, size, 2 * size]


def test_the_seeds_total_test_is_the_services_total_test():
    """The seed's copy of `is_page_total` answers every kind of JSON value as the
    services' does (the seed does not import herd_common)."""
    from herd_common.upstream_body import is_page_total

    values = [True, False, None, -1, -(10**30), 0, 1, 500, 10**30, 0.0, 1.0, -1.5]
    values += [float("inf"), float("nan"), "500", "", [], [500], {}, {"total": 1}]
    assert [seed_client.is_page_total(v) for v in values] == [is_page_total(v) for v in values]
    assert [v for v in values if seed_client.is_page_total(v)] == [0, 1, 500, 10**30]


MEMBERSHIP_WRITES = [
    (
        "add_group_member",
        lambda c, s: groups.add_group_member(c, s.groups["Not Grouped"]["id"], "u"),
        "/auth/groups/[^/]+/members",
    ),
    (
        "bulk_remove_from_group",
        lambda c, s: groups.bulk_remove_from_group(c, s.groups["Not Grouped"]["id"], ["u"]),
        "/auth/groups/[^/]+/members/bulk-remove",
    ),
    (
        "bulk_add_devices_to_group",
        lambda c, s: groups.bulk_add_devices_to_group(c, s.device_groups["No Pool"]["id"], ["d"]),
        "/inventory/device-groups/[^/]+/devices/bulk",
    ),
    (
        "bulk_remove_devices_from_group",
        lambda c, s: groups.bulk_remove_devices_from_group(
            c, s.device_groups["No Pool"]["id"], ["d"]
        ),
        "/inventory/device-groups/[^/]+/devices/bulk-remove",
    ),
    (
        "bulk_add_permissions_to_device_group",
        lambda c, s: groups.bulk_add_permissions_to_device_group(
            c, s.device_groups["No Pool"]["id"], ["g"]
        ),
        "/inventory/device-groups/[^/]+/permissions/bulk",
    ),
]


@pytest.mark.parametrize(
    ("label", "call", "route"), MEMBERSHIP_WRITES, ids=[w[0] for w in MEMBERSHIP_WRITES]
)
def test_a_membership_write_answered_500_fails_with_its_route_and_status(label, call, route):
    stack = FakeStack()
    stack.fail_on = ("POST", route, 1, 500)
    with pytest.raises(SeedRequestError) as raised:
        call(stack.client(), stack)
    assert raised.value.status == 500
    assert re.fullmatch(f"POST {API_ROOT}{route} answered 500", str(raised.value)), str(
        raised.value
    )


def test_a_member_add_answered_409_is_a_member_already():
    stack = FakeStack()
    uid = stack.users["admin"]["id"]
    gid = stack.groups["Not Grouped"]["id"]
    stack.groups["Not Grouped"]["members"].append(uid)
    assert groups.add_group_member(stack.client(), gid, uid) is False


def _exists_already(stack: FakeStack, path: str):
    """Answer the create at `path` with 409 while the listing does not hold the row."""

    def conflict(request):
        if request.method == "POST" and request.url.path == f"{API_ROOT}{path}":
            response = httpx.Response(409, json={"detail": "exists"})
            response.request = request
            return response
        return None

    stack.on_request = conflict


# Each get-or-create helper, run on a stack that already holds its row (so the create
# answers 409 and the helper reads the listing next).
GET_OR_CREATE = [
    (
        "template",
        lambda c: inventory.get_or_create_template(c, "T", "device", "d", []),
        "/inventory/templates",
        ("GET", "/inventory/templates"),
        "device template named 'T'",
    ),
    (
        "device",
        lambda c: inventory.get_or_create_device(c, "D", "tpl", "10.0.0.1"),
        "/inventory/devices",
        ("GET", "/inventory/devices"),
        "device named 'D'",
    ),
    (
        "management device",
        lambda c: inventory.get_or_create_management_device(c, "D", "tpl", "h", "l", "p"),
        "/inventory/devices",
        ("GET", "/inventory/devices"),
        "device named 'D'",
    ),
    (
        "group",
        lambda c: groups.get_or_create_group(c, "G", "d"),
        "/auth/groups",
        ("GET", "/auth/groups"),
        "group 'G'",
    ),
    (
        "device group",
        lambda c: groups.get_or_create_device_group(c, "DG", "d"),
        "/inventory/device-groups",
        ("GET", "/inventory/device-groups"),
        "device group 'DG'",
    ),
    (
        "driver",
        lambda c: seed_drivers.get_or_create_driver(c, "Drv", "Management", zip_bytes=b"PK"),
        "/inventory/drivers",
        ("GET", "/inventory/drivers"),
        "driver named 'Drv'",
    ),
    (
        "acl user",
        lambda c: users.register_acl_user(
            c, {"username": "sc", "email": "sc@x", "password": "pw", "role": None}
        ),
        "/auth/register",
        ("GET", "/auth/users"),
        "account named 'sc'",
    ),
]


@pytest.mark.parametrize(
    ("label", "call", "create", "listing", "what"),
    GET_OR_CREATE,
    ids=[g[0] for g in GET_OR_CREATE],
)
def test_a_409_whose_row_is_not_listed_fails_naming_the_create(label, call, create, listing, what):
    stack = FakeStack()
    _exists_already(stack, create)
    with pytest.raises(SeedRequestError) as raised:
        call(stack.client())
    assert str(raised.value) == f"POST {API_ROOT}{create} answered 409: but no {what} is listed"


@pytest.mark.parametrize(
    ("label", "call", "create", "listing", "what"),
    GET_OR_CREATE,
    ids=[g[0] for g in GET_OR_CREATE],
)
def test_a_failed_listing_after_a_409_fails_with_its_route_and_status(
    label, call, create, listing, what
):
    stack = FakeStack()
    _exists_already(stack, create)
    stack.fail_on = (*listing, 1, 500)
    with pytest.raises(SeedRequestError) as raised:
        call(stack.client())
    assert str(raised.value) == f"{listing[0]} {API_ROOT}{listing[1]} answered 500"


@pytest.mark.parametrize(
    ("label", "call", "create", "listing", "what"),
    GET_OR_CREATE,
    ids=[g[0] for g in GET_OR_CREATE],
)
def test_a_create_answered_500_fails_with_its_route_and_status(label, call, create, listing, what):
    stack = FakeStack()
    stack.fail_on = ("POST", create, 1, 500)
    with pytest.raises(SeedRequestError) as raised:
        call(stack.client())
    assert str(raised.value) == f"POST {API_ROOT}{create} answered 500"


def test_the_acl_admin_s_role_write_answered_500_fails_the_seed():
    stack = FakeStack()
    stack.fail_on = ("PUT", "/auth/users/[^/]+/role", 1, 500)
    spec = {"username": "sca", "email": "sca@x", "password": "pw", "role": "admin"}
    with pytest.raises(SeedRequestError) as raised:
        users.register_acl_user(stack.client(), spec)
    assert raised.value.status == 500
    assert str(raised.value).endswith("/role answered 500")


def test_a_topology_without_a_canvas_gets_one_and_one_with_a_canvas_is_kept():
    stack = FakeStack()
    bare, drawn = stack._id(), stack._id()
    stack.topologies[bare] = {
        "id": bare,
        "name": "Bare",
        "canvas_data": {"nodes": [], "edges": []},
        "revision": 4,
    }
    stack.topologies[drawn] = {
        "id": drawn,
        "name": "Drawn",
        "canvas_data": {"nodes": [{}]},
        "revision": 2,
    }
    existing = topologies.list_existing_topology_names(stack.client())
    canvas = {"nodes": [{"id": "n0"}], "edges": []}
    for name in ("Bare", "Drawn"):
        assert topologies.get_or_create_topology(stack.client(), name, canvas, existing) is None
    assert stack.topologies[bare]["canvas_data"] == canvas
    # A stored canvas with no nodes is still a stored canvas: the save named the
    # revision the read answered (TOPO-EDIT-7), so the fake cabling took it.
    assert stack.topologies[bare]["revision"] == 5
    assert stack.topologies[drawn]["canvas_data"] == {"nodes": [{}]}
    assert stack.topologies[drawn]["revision"] == 2
    assert len(stack.topologies) == 2
