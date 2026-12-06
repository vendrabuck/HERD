"""A seed that prints `Done.` has its whole population; any failed request fails it (#1753).

The invariant: `python -m seedtools full` prints `Done.` and exits 0 only when every
row it claims was created or found, and a request it could not complete makes it
exit 1 with one line on stderr naming the phase, how much was left undone, the
method, the route, and the status, and never the response's body. A rerun after a
stop at any point completes the population and changes nothing on a complete one.

The walk below enumerates the space rather than sampling it: every kind of request
(method and route) a clean run sends, and the ones only a rerun sends, is failed in
turn, its first request alone answered 500, through `cli.main` against the
in-memory stack
(`tests/unit/seed_fake_stack.py`), and the run must exit 1 naming the phase.
`test_the_walk_covers_every_request_kind_a_run_sends` fails when the seed starts
sending a kind the walk does not list, or the walk lists one the seed no longer
sends. Failing the first request of a kind stops the run where that kind is first
sent, so the walk costs about one clean run per kind, most of them shorter.

No test here sleeps or reads a clock: a user-pool failure is judged by what
`cli.main` returns once `run_full` has joined the pool's thread.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import threading

import httpx
import pytest

from seedtools import cabling, cli, groups, inventory, pool, topologies, users
from seedtools import client as seed_client
from seedtools import drivers as seed_drivers
from seedtools.pool import SeedRequestError, failure_line, route_of

from .seed_fake_stack import FakeStack

BASE = seed_client.BASE
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(pool, "_sleep", lambda seconds: None)


def _seed_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("seed-")]


def _connect_to(stack: FakeStack):
    """`cli.connect` for the fake: the same login, on the fake's client."""

    def connect() -> httpx.Client:
        client = stack.client()
        client.headers["Authorization"] = f"Bearer {seed_client.login(client)}"
        return client

    return connect


def _main_full(stack: FakeStack, monkeypatch) -> tuple[int, str, str]:
    """`python -m seedtools full` against `stack`: (exit code, stdout, stderr)."""
    monkeypatch.setattr(cli, "connect", _connect_to(stack))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["full"])
    return code, out.getvalue(), err.getvalue()


def _fail_first(stack: FakeStack, method: str, route: str) -> None:
    """Answer the first request of this kind with a 500, and only that one, so
    every other request of the kind (another call site's) still succeeds."""
    lock = threading.Lock()
    failed: list[bool] = []

    def fail_once(request: httpx.Request):
        path = request.url.path.removeprefix("/api")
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
    ("GET", "/inventory/device-groups", "Remove from No Pool"),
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
    """Whether `kind` (`route_of` a request the fake recorded, which drops `/api`)
    is the table row's method and route."""
    sent_method, sent_path = kind.split(" ", 1)
    pattern = route.replace("[^/]+", r"\{id\}")
    return sent_method == method and re.fullmatch(pattern, sent_path) is not None


class Runs:
    """One clean run through `cli.main`, and a rerun on a copy of what it seeded."""

    def __init__(self) -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pool, "_sleep", lambda seconds: None)
            self.stack = FakeStack()
            self.code, self.out, self.err = _main_full(self.stack, patch)
            self.fresh = _kinds(self.stack.requests)
            rerun = self.stack.clone()
            self.rerun_code, self.rerun_out, _ = _main_full(rerun, patch)
            self.rerun = _kinds(rerun.requests)
            self.rerun_requests = rerun.requests
            self.rerun_state = rerun.state()


@pytest.fixture(scope="module")
def runs() -> Runs:
    return Runs()


def test_a_clean_run_and_a_rerun_exit_0_and_print_done(runs):
    assert (runs.code, runs.rerun_code) == (0, 0)
    assert runs.err == ""
    assert "\nDone. 1050 users, 5 drivers, " in runs.out
    # The counts are the confirmed ones, the same on the rerun: 32 L2 switches
    # (30 edges and 2 hubs) with 48 ports each.
    assert "1000 DUT devices + 29 L1 + 32 L2 switches" in runs.out
    assert "7424 L1 ports + 1536 L2 ports, 6936 connections" in runs.out
    done = [line for line in runs.out.splitlines() if line.startswith("Done.")]
    assert done == [line for line in runs.rerun_out.splitlines() if line.startswith("Done.")]


def test_the_walk_covers_every_request_kind_a_run_sends(runs):
    """Each kind a run sends matches exactly one row of its table, and each row
    matches a kind the run sends."""
    fresh_table = [(m, r) for m, r, _ in FRESH_RUN_KINDS]
    rerun_table = fresh_table + [(m, r) for m, r, _ in RERUN_ONLY_KINDS]
    for sent, table in ((runs.fresh, fresh_table), (runs.rerun, rerun_table)):
        for kind in sent:
            assert sum(_matches(kind, m, r) for m, r in table) == 1, kind
    for method, route in fresh_table:
        assert any(_matches(kind, method, route) for kind in runs.fresh), (method, route)
    for method, route, _ in RERUN_ONLY_KINDS:
        assert any(_matches(k, method, route) for k in runs.rerun - runs.fresh), (method, route)


def _assert_failed_in(code: int, out: str, err: str, phase: str, method: str, route: str):
    assert code == 1
    assert "Done." not in out
    line = err.strip().splitlines()[-1]
    expected = (
        rf"Seed failed in phase '{re.escape(phase)}': 1 request not completed; "
        rf"{method} /api{route} answered 500"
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
    code, out, err = _main_full(stack, monkeypatch)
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
    code, out, err = _main_full(stack, monkeypatch)
    _assert_failed_in(code, out, err, phase, method, route)


def test_a_seed_account_missing_from_the_listing_fails_the_memberships(monkeypatch):
    """A seed account the user listing does not hold (an existing account under
    another username answers 409 too) fails the phase instead of being skipped."""
    stack = FakeStack()

    def without_user7(request):
        if request.method == "GET" and request.url.path == "/api/auth/users":
            with stack.lock:
                listed = [u for u in stack.users.values() if u["username"] != "user7"]
            response = FakeStack._page(listed, dict(request.url.params))
            response.request = request
            return response
        return None

    stack.on_request = without_user7
    code, out, err = _main_full(stack, monkeypatch)
    assert code == 1
    assert "Done." not in out
    assert err.strip().splitlines()[-1] == (
        "Seed failed in phase 'Group Members': 1 request not completed; "
        "GET /api/auth/users answered 200: no account named 'user7' is listed"
    )
    assert not _seed_threads()


def test_a_refused_login_exits_1_naming_the_login_and_not_the_body(monkeypatch):
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/login", 1, 422)
    code, out, err = _main_full(stack, monkeypatch)
    assert code == 1
    assert err.strip() == (
        "Seed failed in phase 'Login': 1 request not completed; POST /api/auth/login answered 422"
    )
    assert "injected failure" not in out + err


@pytest.mark.parametrize(
    ("command", "phase"),
    [(["acl"], "ACL Test Fixtures"), (["nos"], "NOS test lab")],
)
def test_a_subcommand_s_failure_is_named_by_the_subcommand(command, phase, monkeypatch):
    stack = FakeStack()
    stack.fail_on = ("POST", "/inventory/devices", 1, 500)
    monkeypatch.setattr(cli, "connect", _connect_to(stack))
    # The acl fixtures need a usable template to reach a device create.
    fields = [{"key": k} for k in inventory.SEED_DEVICE_FIELD_KEYS]
    stack.templates["dut"] = {
        "id": stack._id(),
        "name": "dut",
        "template_type": "device",
        "sections": [{"fields": fields}],
    }
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        assert cli.main(command) == 1
    assert err.getvalue().strip() == (
        f"Seed failed in phase {phase!r}: 1 request not completed; "
        "POST /api/inventory/devices answered 500"
    )


def test_the_failure_line_counts_what_was_left_undone():
    error = SeedRequestError("POST", "/api/x", 200, "3 of 5 rows rejected", count=7, unit="row")
    error.phase = "L2 Cabling Connections"
    assert failure_line(error) == (
        "Seed failed in phase 'L2 Cabling Connections': 7 rows not completed; "
        "POST /api/x answered 200: 3 of 5 rows rejected"
    )


# -- idempotence: a rerun after a stop completes the population ----------------------

# The 1,044th port create is the fourth slot (0/3/) of the sixth L1 switch: the 1,000
# DUTs take one create each and every L1 switch eight. The run stops with that
# switch holding slots 0 to 2 only.
L1_SLOT_3_OF_SWITCH_6 = 1000 + 5 * 8 + 4


@pytest.mark.parametrize(
    "fail_on",
    [
        ("POST", "/inventory/devices/[^/]+/ports/bulk", L1_SLOT_3_OF_SWITCH_6, 500),
        ("POST", "/cabling/connections/bulk", 2, 500),
        ("PUT", "/cabling/topologies/[^/]+", 30, 500),
        ("POST", "/auth/groups/[^/]+/members", 500, 500),
    ],
    ids=["a switch's later ports", "a fabric's later batches", "a canvas", "group members"],
)
def test_a_rerun_completes_what_a_stopped_run_left_short(fail_on, runs, monkeypatch):
    stack = FakeStack()
    stack.fail_on = fail_on
    code, _out, _err = _main_full(stack, monkeypatch)
    assert code == 1
    assert stack.state() != runs.rerun_state, "the stop left nothing short"
    stack.fail_on = None
    code, out, _err = _main_full(stack, monkeypatch)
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


def test_ensure_ports_creates_only_the_missing_stretches():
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


def test_a_fresh_device_gets_its_ports_in_creates_of_at_most_200():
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


def test_an_l1_switch_missing_one_slot_gets_only_that_slot():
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


def test_a_fabric_gets_only_its_absent_rows_whichever_way_round_they_are_stored():
    stack = FakeStack()
    a, b, c = (str(stack._id()) for _ in range(3))
    # The stack holds the first planned row stored the other way round.
    stack.connections.append({"id": stack._id(), **_row(b, "0/0/1", a, "eth1")})
    edges, hubs = [b], []
    planned, created = cabling.create_connections(stack.client(), [a, c], [], edges, hubs)
    assert (planned, created) == (12, 11)
    assert len(stack.connections) == 12
    stack.requests.clear()
    assert cabling.create_connections(stack.client(), [a, c], [], edges, hubs) == (12, 0)
    assert [p for m, p in stack.requests if m == "POST"] == []


def test_ensure_connection_creates_a_cable_once():
    stack = FakeStack()
    a, b = str(stack._id()), str(stack._id())
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") is True
    assert cabling.ensure_connection(stack.client(), a, "eth1", b, "eth2") is False
    assert len(stack.connections) == 1


# -- each helper: a 500 fails with route and status, a 409 does not --------------------


def test_fetch_all_items_fails_on_a_failed_later_page_instead_of_answering_part():
    stack = FakeStack()
    for i in range(7):
        stack.users[f"u{i}"] = {"id": stack._id(), "username": f"u{i}", "email": "", "role": ""}
    stack.fail_on = ("GET", "/auth/users", 2, 500)
    with pytest.raises(SeedRequestError) as raised:
        seed_client.fetch_all_items(stack.client(), f"{BASE}/auth/users", page_size=3)
    assert str(raised.value) == "GET /api/auth/users answered 500"
    assert [p for m, p in stack.requests] == ["/auth/users", "/auth/users"]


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
    assert re.fullmatch(f"POST /api{route} answered 500", str(raised.value)), str(raised.value)


def test_a_member_add_answered_409_is_a_member_already():
    stack = FakeStack()
    uid = stack.users["admin"]["id"]
    gid = stack.groups["Not Grouped"]["id"]
    stack.groups["Not Grouped"]["members"].append(uid)
    assert groups.add_group_member(stack.client(), gid, uid) is False


def _exists_already(stack: FakeStack, path: str):
    """Answer the create at `path` with 409 while the listing does not hold the row."""

    def conflict(request):
        if request.method == "POST" and request.url.path == f"/api{path}":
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
    assert str(raised.value) == f"POST /api{create} answered 409: but no {what} is listed"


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
    assert str(raised.value) == f"{listing[0]} /api{listing[1]} answered 500"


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
    assert str(raised.value) == f"POST /api{create} answered 500"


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
    stack.topologies[bare] = {"id": bare, "name": "Bare"}
    stack.topologies[drawn] = {"id": drawn, "name": "Drawn", "canvas_data": {"nodes": [{}]}}
    existing = topologies.list_existing_topology_names(stack.client())
    canvas = {"nodes": [{"id": "n0"}], "edges": []}
    for name in ("Bare", "Drawn"):
        assert topologies.get_or_create_topology(stack.client(), name, canvas, existing) is None
    assert stack.topologies[bare]["canvas_data"] == canvas
    assert stack.topologies[drawn]["canvas_data"] == {"nodes": [{}]}
    assert len(stack.topologies) == 2
