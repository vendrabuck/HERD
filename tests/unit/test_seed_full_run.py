"""`python -m seedtools full` end to end against an in-memory stack (issue #1307).

`run_full` runs against `tests/unit/seed_fake_stack.py`, which keeps the seeded
population in memory and reports it with every id replaced by a name, so these
tests compare what two runs CREATED, not the order they created it in:

- the population is the one the serial seed before issue #1307 created (its
  digest on this fake is pinned) and the documented one (1,050 seed accounts
  with 50 admins, 1,067 devices plus the three ACL fixtures, the 5,495 L1 and
  1,441 L2 connections the one-request-per-row seed created, 60 topologies, the
  five groups and their memberships);
- the user pool's width does not change it (one worker is the serial path);
- a second run changes nothing;
- a run stopped part way and run again ends with the clean run's population;
- a failed user creation fails the run, naming the route and the status, and
  leaves no seed thread running;
- connections go out through the bulk route in batches of at most 200, and the
  per-phase timing table is printed.

The fake answers in microseconds, so nothing here measures the real seed's speed;
the nightly's seed step log does (docs/specs/TESTING.md).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import threading

import pytest

from seedtools import cabling, cli, pool, users
from seedtools.pool import SeedRequestError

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
# on this same fake. To derive it again after a change to seed_fake_stack.py, run
# that commit's seedtools (`git archive 2fefff6a seedtools`) against FakeStack and
# hash its state the same way; never derive it from the seed under test.
SERIAL_SEED_STATE_SHA256 = "358e01176662c545922a17eff9d14c4849447048fa757251d21dfda21acc5808"


def test_the_population_is_the_one_the_serial_seed_created(clean_state):
    digest = hashlib.sha256(json.dumps(clean_state, sort_keys=True).encode()).hexdigest()
    assert digest == SERIAL_SEED_STATE_SHA256


def test_the_user_pool_width_does_not_change_the_population(monkeypatch, clean_state):
    stack = FakeStack()
    monkeypatch.setattr(users, "USER_POOL_SIZE", 1)
    cli.run_full(stack.client())
    assert stack.peak_in_flight <= 2  # one registration beside the main thread
    assert stack.state() == clean_state


def test_a_second_run_changes_nothing():
    stack = FakeStack()
    cli.run_full(stack.client())
    clean_state = stack.state()
    stack.requests.clear()
    cli.run_full(stack.client())
    assert stack.state() == clean_state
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
    assert str(raised.value) == "POST /api/auth/register answered 502: injected failure"
    assert not _seed_threads()


def test_a_failed_user_pool_stops_the_run_at_the_next_phase():
    """The drivers phase is held until the pool has failed and its thread ended;
    the run must then stop at the next phase, not carry on through the inventory
    phases and fail only when it waits for the users."""
    stack = FakeStack()
    stack.fail_on = ("POST", "/auth/register", 3, 500)

    def hold_drivers_until_the_pool_ends(request):
        if request.url.path.endswith("/inventory/drivers") and request.method == "POST":
            for _ in range(500):
                if "seed-users" not in _seed_threads():
                    break
                threading.Event().wait(0.01)
        return None

    stack.on_request = hold_drivers_until_the_pool_ends
    with pytest.raises(SeedRequestError):
        cli.run_full(stack.client())
    assert stack.drivers, "the drivers phase never ran"
    assert not stack.templates, "the run went on to the templates after the pool failed"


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


def test_rows_the_bulk_route_rejects_are_counted_not_created(capsys):
    stack = FakeStack()
    rows = [
        {
            "device_a_id": "d1",
            "port_a": "eth1",
            "device_b_id": "d1",
            "port_b": "eth1",
            "connection_type": "ethernet",
        },
        {
            "device_a_id": "d1",
            "port_a": "eth1",
            "device_b_id": "d2",
            "port_b": "eth1",
            "connection_type": "ethernet",
        },
    ]
    assert cabling.post_connection_rows(stack.client(), rows) == (1, 1)
    assert "1 row(s) rejected, the first because: Cannot connect a port to itself" in (
        capsys.readouterr().out
    )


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
    table = out[out.index("Seed phase times (seconds):") :].splitlines()
    assert table[1].split()[0] == "Users"
    assert table[1].endswith("(beside the inventory phases)")
    assert table[-1].split()[:3] == ["Total", "wall", "time"]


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
