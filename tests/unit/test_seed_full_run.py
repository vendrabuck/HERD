"""`python -m seedtools full` end to end against an in-memory stack (issue #1307).

`run_full` runs against `tests/unit/seed_fake_stack.py`, which keeps the seeded
population in memory and reports it with every id replaced by a name, so these
tests compare what two runs CREATED, not the order they created it in:

- the population is the one the serial seed before issue #1307 created (its
  digest on this fake is pinned, each canvas line compared by its nodes and its
  layer, since the seed now writes the editor's line shape, and each node without
  its position, since the seed now places nodes from the links; the shape and the
  positions are pinned on their own) and the documented one (1,050 seed accounts
  with 50 admins, 1,067 devices plus the three ACL fixtures, the 5,495 L1 and
  1,441 L2 connections the one-request-per-row seed created, 60 topologies, the
  five groups and their memberships);
- the user pool's width does not change it (one worker is the serial path);
- a second run changes nothing, and prints the same `Done.` line, whose counts
  are the confirmed ones;
- a run stopped part way and run again ends with the clean run's population;
- a failed user creation fails the run, naming the route and the status, and
  leaves no seed thread running;
- connections go out through the bulk route in batches of at most 200; a row the
  route rejects fails the run, naming the route, the count, and the first
  rejected row (never the route's reason, which is response text), with the
  rejected batch's accepted rows left created; a 503 on a batch is waited out
  and shown;
- the per-phase timing table and the per-route wait counts are printed.

One clean run (the module-scoped `seeded`) is shared by every test that only
reads what it did (the state comparison check changes one row in place and puts
it back); one second run on `seeded.stack.clone()` (the module-scoped `rerun`) is
shared the same way, and a test that needs a run of its own (a failure part way,
one user worker) builds its own FakeStack. The fake refuses a connection whose
devices are in device groups that share none, as cabling does by default, so
every run here is judged against that rule too.

The fake answers in microseconds, so nothing here measures the real seed's speed;
the nightly's seed step log does (docs/specs/TESTING.md). Nor does the fake model
the real routes beyond what its module docstring lists: whether the population is
the same on a real stack is confirmed by the first nightly after the change.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import threading

import httpx
import pytest

from seedtools import cabling, cli, pool, users
from seedtools.pool import SeedRequestError
from seedtools.topologies import layout_positions

from .seed_fake_stack import FakeStack


def _seed_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("seed-")]


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(pool, "_sleep", lambda seconds: None)


class Seeded:
    """One clean run, shared by the tests that only read what it did."""

    def __init__(self) -> None:
        self.stack = FakeStack()
        self.batch_sizes: list[int] = []
        self.stack.on_request = self._record_batch
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.run_full(self.stack.client())
        self.output = out.getvalue()
        self.state = self.stack.state()
        self.stack.on_request = None

    def _record_batch(self, request):
        if request.url.path.endswith("/cabling/connections/bulk"):
            self.batch_sizes.append(len(json.loads(request.content)["items"]))
        return None


@pytest.fixture(scope="module")
def seeded() -> Seeded:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pool, "_sleep", lambda seconds: None)
        return Seeded()


@pytest.fixture(scope="module")
def clean_state(seeded) -> dict:
    return seeded.state


def test_the_full_run_creates_the_documented_population(clean_state):
    accounts = {name: role for name, _email, role in clean_state["users"]}
    assert sum(1 for n in accounts if n.startswith("admin") and n != "admin") == 50
    assert all(accounts[f"admin{i}"] == "admin" for i in range(1, 51))
    assert all(accounts[f"user{i}"] == "user" for i in range(1, 1001))
    assert accounts["scadmin"] == "admin" and accounts["scuser"] == "user"
    assert len(clean_state["devices"]) == 1000 + 29 + 32 + 6 + 3
    assert len(clean_state["connections"]) == 5495 + 1441
    assert len(clean_state["topologies"]) == 60
    groups = clean_state["groups"]
    assert [len(groups[g]) for g in ("Lab Admins", "Lab Managers")] == [40, 10]
    assert [len(groups[f"Lab {g} Tier 1"]) for g in ("Alpha", "Bravo", "Charlie")] == [
        334,
        333,
        333,
    ]
    # The ACL fixtures' admin joins no group, so it stays in the default one.
    assert groups["Not Grouped"] == ["user:scadmin"]


# The sha256 of `json.dumps(state, sort_keys=True)` for one clean run, as the
# serial, one-request-per-row seed of main 2fefff6a (before issue #1307) produced it
# on this same fake, with each canvas line reduced to `_line_identity` and each node
# without its position. To derive it
# again after a change to seed_fake_stack.py, run that commit's seedtools
# (`git archive 2fefff6a seedtools`) against FakeStack and hash its state the same way
# (`_hashed`); never derive it from the seed under test. That seed set no template
# icon, so the state's `template_icons` is left out of the hash; the icons are pinned
# in tests/unit/test_seed_icons.py. It wrote each line with only its layer (and
# `isProposal: false`), and the seed now writes the editor's shape, so the digest
# compares which lines join which nodes on which layer, and
# `test_every_seeded_line_has_the_editor_shape` pins the shape. It placed every node
# on a grid, and the seed now places them from the links
# (`seedtools.topologies.layout_positions`), so the digest leaves every node's
# position out; `test_every_seeded_canvas_is_laid_out_by_its_links` pins the
# positions.
SERIAL_SEED_STATE_SHA256 = "52e881c86bec8607f6173285a2b736d8166dcf42430754f306be52ef9c7aed6d"


def _line_identity(edge: dict) -> dict:
    """A canvas line as the digest compares it: its two nodes and its layer (the
    fake's state already drops every `id` key, a line's and a node's included)."""
    return {k: edge.get(k) for k in ("source", "target")} | {
        "layer": (edge.get("data") or {}).get("layer")
    }


def _hashed(state: dict) -> dict:
    def topology(entry: str) -> str:
        row = json.loads(entry)
        canvas = row.get("canvas_data")
        if canvas:
            canvas["edges"] = [_line_identity(e) for e in canvas.get("edges") or []]
            canvas["nodes"] = [
                {k: v for k, v in n.items() if k != "position"} for n in canvas.get("nodes") or []
            ]
        return json.dumps(row, sort_keys=True)

    hashed = {k: v for k, v in state.items() if k != "template_icons"}
    hashed["topologies"] = sorted(topology(e) for e in state["topologies"])
    return hashed


def test_the_population_is_the_one_the_serial_seed_created(clean_state):
    digest = hashlib.sha256(json.dumps(_hashed(clean_state), sort_keys=True).encode()).hexdigest()
    assert digest == SERIAL_SEED_STATE_SHA256


_SIDES = {"right": "left", "left": "right", "bottom": "top", "top": "bottom"}


def test_every_seeded_line_has_the_editor_shape(seeded):
    """Every line `make seed` stores is the editor's (seedtools.topologies.layer_edge):
    type layerEdge, a handle on each node's facing side, and data holding only the
    layer and an unresolved pathValid. Without the type the editor draws a plain grey
    line with no layer badge or hop label."""
    lines = 0
    for topology in seeded.stack.topologies.values():
        canvas = topology.get("canvas_data") or {}
        at = {n["id"]: n["position"] for n in canvas.get("nodes") or []}
        for edge in canvas.get("edges") or []:
            lines += 1
            assert edge["type"] == "layerEdge", edge
            assert set(edge) == {
                "id",
                "source",
                "target",
                "sourceHandle",
                "targetHandle",
                "type",
                "data",
            }, edge
            assert set(edge["data"]) == {"layer", "pathValid"} and edge["data"]["pathValid"] is None
            assert _SIDES[edge["sourceHandle"]] == edge["targetHandle"], edge
            dx = at[edge["target"]]["x"] - at[edge["source"]]["x"]
            dy = at[edge["target"]]["y"] - at[edge["source"]]["y"]
            if abs(dx) > abs(dy):
                assert edge["sourceHandle"] == ("right" if dx > 0 else "left"), edge
            else:
                assert edge["sourceHandle"] == ("bottom" if dy >= 0 else "top"), edge
    assert lines > 100


def test_every_seeded_canvas_is_laid_out_by_its_links(seeded):
    """Every node `make seed` stores sits where `layout_positions` puts it for its
    canvas's node count and lines, and the line between two nodes is drawn from the
    handles facing each other there (the shape test above)."""
    canvases = 0
    for topology in seeded.stack.topologies.values():
        canvas = topology.get("canvas_data") or {}
        nodes = canvas.get("nodes") or []
        index = {n["id"]: i for i, n in enumerate(nodes)}
        links = [(index[e["source"]], index[e["target"]], "") for e in canvas.get("edges") or []]
        assert [n["position"] for n in nodes] == layout_positions(len(nodes), links), topology
        canvases += 1
    assert canvases == 60


def test_the_user_pool_width_does_not_change_the_population(monkeypatch, clean_state):
    stack = FakeStack()
    monkeypatch.setattr(users, "USER_POOL_SIZE", 1)
    cli.run_full(stack.client())
    assert stack.peak_in_flight <= 2  # one registration beside the main thread
    assert stack.state() == clean_state


class Rerun:
    """A second run on a copy of the clean run's population."""

    def __init__(self, seeded: Seeded) -> None:
        self.stack = seeded.stack.clone()
        self.state_before = self.stack.state()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.run_full(self.stack.client())
        self.output = out.getvalue()


@pytest.fixture(scope="module")
def rerun(seeded) -> Rerun:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pool, "_sleep", lambda seconds: None)
        return Rerun(seeded)


def _done_line(output: str) -> str:
    (line,) = [line for line in output.splitlines() if line.startswith("Done.")]
    return line


def test_done_prints_the_confirmed_counts_and_a_rerun_prints_the_same(seeded, rerun):
    """The counts are the ones the phases confirmed, which corrects three the seed
    used to print from its constants: 5 drivers, and 32 L2 switches (30 edges and
    2 hubs) with 48 ports each."""
    done = _done_line(seeded.output)
    assert done.startswith("Done. 1050 users, 5 drivers, ")
    assert "1000 DUT devices + 29 L1 + 32 L2 switches" in done
    assert "7424 L1 ports + 1536 L2 ports, 6936 connections" in done
    assert _done_line(rerun.output) == done
    assert "Not created:" not in seeded.output + rerun.output


def test_a_second_run_changes_nothing(seeded, rerun):
    stack = rerun.stack
    assert rerun.state_before == seeded.state
    assert stack.state() == seeded.state
    role_writes = [p for m, p in stack.requests if m == "PUT" and p.endswith("/role")]
    # register_acl_user writes scadmin's role on every run, as it always has; no
    # seed admin's role is written again.
    scadmin = stack.users["scadmin"]["id"]
    assert role_writes == [f"/auth/users/{scadmin}/role"]
    assert not [p for m, p in stack.requests if p.endswith("/connections/bulk")]


@pytest.mark.parametrize(
    "fail_on",
    [
        ("POST", "/auth/register", 400, 500),
        ("PUT", r"/auth/users/[^/]+/role", 20, 500),
    ],
    ids=["registration", "role write"],
)
def test_a_run_stopped_part_way_and_run_again_ends_with_the_clean_population(fail_on, clean_state):
    stack = FakeStack()
    stack.fail_on = fail_on
    with pytest.raises((SeedRequestError, SystemExit)):
        cli.run_full(stack.client())
    assert not _seed_threads()
    stack.fail_on = None
    cli.run_full(stack.client())
    assert stack.state() == clean_state


def test_a_failed_registration_fails_the_run_with_the_route_and_status():
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/register", 5, 502)
    with pytest.raises(SeedRequestError) as raised:
        cli.run_full(stack.client())
    assert str(raised.value) == "POST /api/auth/register answered 502"
    assert raised.value.phase == "Users"
    assert not _seed_threads()


def test_a_failed_user_pool_stops_the_run_at_the_next_phase():
    """The pool fails while the drivers phase is under way, and the drivers phase
    is held until the pool's thread has ended; the run must then stop at the
    next phase, not carry on through the inventory phases and fail only when it
    waits for the users.

    Registrations are held until the drivers phase has sent its first create,
    and that create is held until the pool's thread has been joined, so the pool
    cannot fail before that phase starts or be seen alive after it. On a loaded
    host it failed first, the run stopped at the drivers phase itself, and the
    assertion that the drivers phase ran failed although the seeder had done
    the right thing."""
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/register", 3, 500)
    drivers_under_way = threading.Event()

    def hold_each_side_for_the_other(request):
        path = request.url.path
        if path.endswith("/auth/register"):
            drivers_under_way.wait(30)
        elif path.endswith("/inventory/drivers") and request.method == "POST":
            if not drivers_under_way.is_set():
                # Take the thread before releasing the registrations, then join
                # it: join waits for the same state the seeder's own check
                # reads (is_alive), where leaving threading.enumerate() comes a
                # moment earlier.
                users = [t for t in threading.enumerate() if t.name == "seed-users"]
                drivers_under_way.set()
                for thread in users:
                    thread.join(30)
        return None

    stack.on_request = hold_each_side_for_the_other
    with pytest.raises(SeedRequestError):
        cli.run_full(stack.client())
    assert drivers_under_way.is_set(), "the drivers phase never sent a create"
    assert stack.drivers, "the drivers phase never ran"
    assert not stack.templates, "the run went on to the templates after the pool failed"
    assert not _seed_threads()


def test_a_failure_in_the_main_phases_stops_the_user_pool(monkeypatch):
    """Registrations are held until the main thread fails, so the pool is still
    working when run_full cancels it: it must stop, not finish the 1,050."""
    stack = FakeStack()
    release = threading.Event()

    def held_registrations(request):
        if request.url.path.endswith("/auth/register"):
            release.wait(10)
        return None

    def failing_template(*args, **kwargs):
        release.set()
        raise RuntimeError("template create failed")

    stack.on_request = held_registrations
    monkeypatch.setattr(cli, "get_or_create_template", failing_template)
    try:
        with pytest.raises(RuntimeError, match="template create failed"):
            cli.run_full(stack.client())
    finally:
        release.set()
    assert not _seed_threads()
    registered = [p for m, p in stack.requests if p.endswith("/auth/register")]
    assert len(registered) < 1050


def test_connections_go_out_in_bulk_batches_of_at_most_200(seeded):
    sizes = seeded.batch_sizes
    assert sum(sizes) == 5495 + 1441
    assert max(sizes) == cabling.BULK_BATCH == 200
    assert not [p for m, p in seeded.stack.requests if m == "POST" and p == "/cabling/connections"]


def test_a_refused_bulk_batch_fails_the_run_with_the_route_and_status():
    stack = FakeStack()
    stack.fail_on = ("POST", "/cabling/connections/bulk", 2, 500)
    with pytest.raises(SeedRequestError) as raised:
        cli.run_full(stack.client())
    assert (raised.value.route, raised.value.status) == ("/api/cabling/connections/bulk", 500)


def _row(device_a: str, port_a: str, device_b: str, port_b: str) -> dict:
    return {
        "device_a_id": device_a,
        "port_a": port_a,
        "device_b_id": device_b,
        "port_b": port_b,
        "connection_type": "ethernet",
    }


def test_a_row_the_bulk_route_rejects_fails_the_seed_and_the_batch_s_accepted_rows_stay():
    stack = FakeStack()
    rows = [_row("d1", "eth1", "d2", "eth1"), _row("d1", "eth2", "d1", "eth2")]
    rows += [_row("d3", f"eth{i}", "d4", f"eth{i}") for i in range(1, 300)]
    with pytest.raises(SeedRequestError) as raised:
        cabling.post_connection_rows(stack.client(), rows)
    assert str(raised.value) == (
        "POST /api/cabling/connections/bulk answered 200: 1 of 200 row(s) in the batch "
        "from row 0 rejected, the first row 1 (eth2 to eth2); "
        "199 row(s) created so far stay created"
    )
    assert "itself" not in str(raised.value), "the route's reason (response text) is quoted"
    assert (raised.value.count, raised.value.unit) == (len(rows) - 199, "row")
    assert len(stack.connections) == 199
    assert [p for m, p in stack.requests if p == "/cabling/connections/bulk"] == [
        "/cabling/connections/bulk"
    ], "a batch after the rejected one was sent"


def test_rows_the_bulk_route_rejects_in_the_full_run_fail_it():
    """The full run, with the stack refusing one L1 edge port: the run fails at
    the batch that holds it, the earlier batches and that batch's other rows stay
    created, the L2 fabric is never sent, and no seed thread is left running."""
    stack = FakeStack()
    stack.refuse_row = lambda row: "Port 0/3/5 is in use" if row["port_b"] == "0/3/5" else None
    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SeedRequestError) as raised:
        cli.run_full(stack.client())
    message = str(raised.value)
    assert message.startswith("POST /api/cabling/connections/bulk answered 200: ")
    assert " to 0/3/5); " in message
    assert "in use" not in message, "the route's reason (response text) is quoted"
    assert raised.value.phase == "L1 Cabling Connections"
    rejected = int(message.split(": ", 1)[1].split(" of ")[0])
    assert rejected > 0
    batches = [p for m, p in stack.requests if p == "/cabling/connections/bulk"]
    assert len(stack.connections) == len(batches) * cabling.BULK_BATCH - rejected
    assert f"{len(stack.connections)} row(s) created so far stay created" in message
    assert not [c for c in stack.connections if c["port_b"] == "0/3/5"]
    assert not [c for c in stack.connections if c["port_a"] in ("eth47", "eth48")]
    assert not _seed_threads()
    assert "Seed waits on a 429 or 503, per route:" in out.getvalue()


def test_a_503_on_a_bulk_batch_is_waited_out_shown_and_counted(capsys):
    stack = FakeStack()
    answered = {"n": 0}

    def busy_once(request):
        if request.url.path.endswith("/cabling/connections/bulk") and answered["n"] == 0:
            answered["n"] += 1
            return httpx.Response(503, json={"detail": "membership unverified"})
        return None

    stack.on_request = busy_once
    pool.WAITS.reset()
    rows = [_row("d1", "eth1", "d2", "eth1"), _row("d1", "eth2", "d2", "eth2")]
    assert cabling.post_connection_rows(stack.client(), rows) == 2
    assert capsys.readouterr().out.splitlines() == [
        "    [seed-wait] POST /api/cabling/connections/bulk: attempt 1 answered 503, waiting 1 s"
    ]
    assert pool.WAITS.counts() == {"POST /api/cabling/connections/bulk": 1}
    assert len(stack.connections) == 2


def test_the_run_prints_a_line_per_phase_and_the_phase_table(seeded):
    out = seeded.output
    for phase in (
        "Users",
        "Drivers",
        "DUT Ports",
        "L1 Cabling Connections",
        "Waiting for users",
        "Group Members",
        "ACL Test Fixtures",
    ):
        assert f"[seed-time] {phase}: " in out
    start = out.index("Seed phase times (seconds):")
    table = out[start : out.index("\n\n", start)].splitlines()
    assert table[1].split()[0] == "Users"
    assert table[1].endswith("(beside the inventory phases)")
    assert table[-1].split()[:3] == ["Total", "wall", "time"]


def test_the_run_ends_with_the_wait_count_of_every_route_it_retries_on(seeded):
    """Every route send_with_retry sent to is listed, a route never told to wait
    with 0. The order the run first sent to each is a race between the user
    thread and the main one, so the lines are compared as a set."""
    out = seeded.output.rstrip("\n")
    block = out[out.index("Seed waits on a 429 or 503, per route:") :].splitlines()
    assert block[0] == "Seed waits on a 429 or 503, per route:"
    assert sorted(block[1:]) == sorted(
        [
            "  POST /api/auth/register: 0",
            "  PUT /api/auth/users/{id}/role: 0",
            "  POST /api/cabling/connections/bulk: 0",
        ]
    )
    assert out.endswith(block[-1]), "the wait counts are not the run's last lines"


@pytest.mark.parametrize(
    "change",
    ["a connection's port", "an account's role", "a group's member"],
)
def test_the_state_comparison_sees_one_changed_row(seeded, change):
    """The comparison these tests rest on is not blind: one row changed in place
    makes the states differ, and putting it back makes them equal again."""
    stack = seeded.stack
    if change == "a connection's port":
        row, key, value = stack.connections[0], "port_b", "0/9/99"
    elif change == "an account's role":
        row, key, value = stack.users["user7"], "role", "admin"
    else:
        row, key, value = stack.groups["Lab Admins"], "members", []
    before = row[key]
    row[key] = value
    try:
        assert stack.state() != seeded.state
    finally:
        row[key] = before
    assert stack.state() == seeded.state
