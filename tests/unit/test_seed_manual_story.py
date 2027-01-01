"""`make seed-manual`'s later pieces (seedtools/manual.py): the manual's story.

The invariant: after any run that exits 0 the stack holds every piece's state (the
sample gear with its refusing patch switch and its shared trunk, user2's five
topologies, the live-edited HA booking with its fork history and a FAILED wiring row, a
finished, a future, and another owner's booking, three rows waiting in Purpose Review,
user2's bell and settings, the empty account and the saved list settings); a run on a
stack that holds them sends no write and signs each account in once; a run touches no
row its pieces' markers do not name (a story topology's marker is on its canvas, and one
of a story name without it stops the run before any write to it or booking from it); a
run stopped anywhere in `purpose-queue` is finished by the next with the same three rows
waiting; and a stack a piece cannot use stops the run with exit 1 and one plain sentence
on stderr.

Two layers, as in test_seed_manual.py: the pure rules (`plan_week`, `plan_future`,
`plan_finished`, `fork_steps`, `wiring_story_state`, the markers) over hand-made
rows, and the whole subcommand through `cli.main` against the FakeStack
(tests/unit/seed_fake_stack.py), seeded by a real `full` run on the small catalog of
test_seed_failures.py plus `FakeStack.add_story_population`, with the clock set by the
test. The audit of every request and judgment of these pieces is in
test_seed_failures.py (`Audited`).
"""

from __future__ import annotations

import copy
import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from seedtools import manual
from seedtools.manual import (
    FORK_PURPOSE,
    PEER_PURPOSE,
    PENDING_PURPOSE,
    SPINE_PURPOSE,
    fork_steps,
    is_fork_marked,
    is_topology_marked,
    plan_finished,
    plan_future,
    plan_week,
    wiring_story_state,
    with_failover_edge,
)

from .seed_fake_stack import FakeStack
from .test_seed_failures import _main, no_waits, small_catalog  # noqa: F401 (fixtures)

T0 = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
SIGN_IN = ("POST", "/auth/login")


def _row(rid: str, status: str = "ACTIVE", start: datetime = T0, days: float = 7, **extra):
    row = {
        "id": rid,
        "status": status,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(days=days)).isoformat(),
    }
    row.update(extra)
    return row


# -- the pure rules ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "marked"),
    [
        ({}, True),
        ({"user_id": "u3"}, False),
        ({"purpose": FORK_PURPOSE + "."}, False),
        ({"topology_id": "t-other"}, False),
        ({"topology_id": None}, False),
    ],
    ids=["the drill", "another owner", "another purpose", "another topology", "no topology"],
)
def test_the_fork_marker_needs_owner_purpose_and_the_ha_topology(change, marked):
    row = {"user_id": "u2", "purpose": FORK_PURPOSE, "topology_id": "t-ha", **change}
    assert is_fork_marked(row, "u2", "t-ha") is marked


@pytest.mark.parametrize(
    ("row", "topology", "marked"),
    [
        ({"topology_id": None}, None, True),
        ({"topology_id": "t"}, None, False),
        ({"topology_id": None}, "t", False),
        ({"topology_id": "t"}, "t", True),
        ({"topology_id": "t2"}, "t", False),
    ],
    ids=["bare and bare", "booked from one, none asked", "bare, one asked", "same", "other"],
)
def test_a_booking_marker_matches_the_topology_exactly(row, topology, marked):
    full = {"user_id": "u5", "purpose": PEER_PURPOSE, **row}
    assert is_topology_marked(full, "u5", PEER_PURPOSE, topology) is marked
    assert not is_topology_marked({**full, "user_id": "u2"}, "u5", PEER_PURPOSE, topology)


@pytest.mark.parametrize(
    ("lead", "kept"),
    [
        (timedelta(days=3), True),
        (timedelta(days=1), True),
        (timedelta(days=1) - timedelta(microseconds=1), False),
        (timedelta(hours=-1), False),
    ],
    ids=["three days out", "exactly a day out", "just under a day", "started an hour ago"],
)
def test_the_future_booking_is_kept_while_it_starts_a_day_or_more_away(lead, kept):
    row = _row("f", status="PENDING", start=T0 + lead, days=1)
    plan = plan_future([row], T0)
    if kept:
        assert (plan.reuse, plan.release, plan.cancel) == (row, (), ())
    else:
        assert (plan.reuse, plan.release, plan.cancel) == (None, (), (row,))


def test_a_started_future_booking_is_released_and_ended_ones_are_left():
    started = _row("a", status="ACTIVE", start=T0 - timedelta(hours=1), days=1)
    ended = [_row(s, status=s) for s in ("COMPLETED", "CANCELLED", "FAILED")]
    plan = plan_future([started, *ended], T0)
    assert (plan.reuse, plan.release, plan.cancel) == (None, (started,), ())


def test_of_two_future_bookings_the_later_start_is_kept():
    early = _row("a", status="PENDING", start=T0 + timedelta(days=2), days=1)
    late = _row("b", status="PENDING", start=T0 + timedelta(days=3), days=1)
    plan = plan_future([early, late], T0)
    assert (plan.reuse, plan.cancel) == (late, (early,))


def test_the_finished_booking_keeps_the_newest_completed_and_ends_the_live():
    old = _row("a", status="COMPLETED", start=T0 - timedelta(days=9))
    new = _row("b", status="COMPLETED", start=T0 - timedelta(days=2))
    live = _row("c", status="ACTIVE")
    cancelled = _row("d", status="CANCELLED")
    keep, ending = plan_finished([old, live, new, cancelled])
    assert (keep, ending) == (new, [live])
    assert plan_finished([cancelled]) == (None, [])


def test_the_week_rule_is_the_detail_rule():
    near = _row("a", start=T0 - timedelta(days=6, hours=12))
    usable = _row("b", start=T0 - timedelta(days=1))
    pending = _row("c", status="PENDING")
    plan = plan_week([near, usable, pending], T0)
    assert (plan.reuse, plan.release, plan.cancel) == (usable, (near,), (pending,))


def _fork(*versions: tuple[int, str | None], marker: str | None = None) -> dict:
    return {
        "versions": [
            {"id": f"v{n}", "version_number": n, "restored_from_id": r} for n, r in versions
        ],
        "draft_restored_from_id": marker,
    }


@pytest.mark.parametrize(
    ("fork", "steps"),
    [
        (_fork((1, None)), ["save-v2", "restore-v1", "save-v3", "restore-v2"]),
        (_fork((1, None), (2, None)), ["restore-v1", "save-v3", "restore-v2"]),
        (_fork((1, None), (2, None), marker="v1"), ["save-v3", "restore-v2"]),
        (_fork((1, None), (2, None), (3, "v1")), ["restore-v2"]),
        (_fork((1, None), (2, None), (3, "v1"), marker="v1"), ["restore-v2"]),
        (_fork((1, None), (2, None), (3, "v1"), marker="v2"), []),
        (_fork((1, None), (2, "v1")), None),
        (_fork((1, None), (2, None), (3, None)), None),
        (_fork((1, None), (2, None), (3, "v2")), None),
        (_fork((1, None), (2, None), (3, "v1"), (4, None)), None),
        (_fork(), None),
    ],
    ids=[
        "fresh fork",
        "stopped after v2",
        "stopped after restoring v1",
        "stopped after v3",
        "v3, draft still v1",
        "the whole story",
        "v2 is a restore",
        "v3 is no restore",
        "v3 restored from v2",
        "a fourth version",
        "no version",
    ],
)
def test_fork_steps_finish_the_story_or_refuse_a_foreign_history(fork, steps):
    assert fork_steps(fork) == steps


def test_fork_steps_read_the_versions_in_number_order_whatever_the_listing_order():
    fork = _fork((1, None), (2, None), (3, "v1"), marker="v2")
    fork["versions"].reverse()
    assert fork_steps(fork) == []


def _rows(*rows: tuple[str, str, str]) -> dict:
    keys = ("layer", "status", "switch_device_id")
    return {"connections": [dict(zip(keys, row)) for row in rows]}


@pytest.mark.parametrize(
    ("status", "missing"),
    [
        (_rows(("l1", "ACTIVE", "sw"), ("l2", "ACTIVE", "l2sw"), ("l1", "FAILED", "patch")), None),
        (
            _rows(("l1", "ACTIVE", "sw"), ("l2", "ACTIVE", "l2sw")),
            "a FAILED L1 row on Manual sample patch switch",
        ),
        (
            _rows(("l1", "ACTIVE", "sw"), ("l2", "ACTIVE", "l2sw"), ("l1", "FAILED", "sw")),
            "a FAILED L1 row on Manual sample patch switch",
        ),
        (
            _rows(("l1", "ACTIVE", "patch"), ("l2", "ACTIVE", "x"), ("l1", "FAILED", "patch")),
            "an ACTIVE L1 row",
        ),
        (_rows(("l1", "ACTIVE", "sw"), ("l1", "FAILED", "patch")), "an ACTIVE L2 row"),
        (
            {"connections": []},
            "an ACTIVE L1 row, an ACTIVE L2 row, a FAILED L1 row on Manual sample patch switch",
        ),
    ],
    ids=["the story", "no failure", "failure elsewhere", "L1 only on the patch", "no L2", "none"],
)
def test_the_wiring_holds_the_story_only_with_all_three_rows(status, missing):
    assert wiring_story_state(status, "patch") == missing


def test_the_failover_link_joins_the_two_firewall_nodes_once():
    canvas = {
        "nodes": [
            {"id": "n2", "position": {"x": 500, "y": 100}, "data": {"device": {"id": "d1"}}},
            {"id": "n3", "position": {"x": 100, "y": 250}, "data": {"device": {"id": "d2"}}},
        ],
        "edges": [{"id": manual.FAILOVER_EDGE_ID, "source": "x", "target": "y"}, {"id": "e0"}],
    }
    out = with_failover_edge(canvas, ["d1", "d2"])
    assert [e["id"] for e in out["edges"]] == ["e0", manual.FAILOVER_EDGE_ID]
    assert out["edges"][-1] == {
        "id": manual.FAILOVER_EDGE_ID,
        "source": "n2",
        "target": "n3",
        "sourceHandle": "left",
        "targetHandle": "right",
        "type": "layerEdge",
        "data": {"layer": "L1", "pathValid": None},
    }
    assert len(canvas["edges"]) == 2  # the input is not changed
    with pytest.raises(manual.ManualSeedRefused) as info:
        with_failover_edge(canvas, ["d1", "d9"])
    assert str(info.value) == (
        "the fork's canvas has no node for Manual sample DUT 1 and Manual sample DUT 2; the "
        "'HA failover pair' topology is not the story's"
    )


# -- the subcommand against the fake stack ---------------------------------------------


@pytest.fixture(scope="module")
def populated() -> FakeStack:
    stack = FakeStack()
    with pytest.MonkeyPatch.context() as patch:
        code, _out, err = _main(stack, patch)
    assert (code, err) == (0, "")
    stack.add_story_population()
    return stack


def _run(stack: FakeStack, monkeypatch, at: datetime = T0, only: tuple[str, ...] = ()):
    monkeypatch.setattr(manual, "utc_now", lambda: at)
    monkeypatch.setattr(manual, "_sleep", lambda seconds: None)
    stack.now = at
    argv = ["manual"] + [arg for piece in only for arg in ("--only", piece)]
    return _main(stack, monkeypatch, argv)


@pytest.fixture(scope="module")
def storied(populated) -> FakeStack:
    stack = populated.clone()
    with pytest.MonkeyPatch.context() as patch:
        code, out, err = _run(stack, patch)
    assert (code, err) == (0, ""), out
    return stack


def _device(stack: FakeStack, name: str) -> dict:
    return next(d for d in stack.devices.values() if d["name"] == name)


def _rows_of(stack: FakeStack, username: str, purpose: str) -> list[dict]:
    uid = stack.users[username]["id"]
    return [
        r for r in stack.reservations.values() if r["user_id"] == uid and r["purpose"] == purpose
    ]


def _topology(stack: FakeStack, name: str) -> dict:
    uid = stack.users["user2"]["id"]
    (found,) = [
        t for t in stack.topologies.values() if t["name"] == name and t["created_by"] == uid
    ]
    return found


def _writes(stack: FakeStack) -> list[tuple[str, str]]:
    return [r for r in stack.requests if r[0] != "GET" and r != SIGN_IN]


def _summary_lines(out: str) -> list[str]:
    return [line.strip() for line in out.split("\nDone. ", 1)[1].splitlines()[1:]]


def test_a_fresh_run_makes_the_sample_gear(storied):
    stack = storied
    patch = _device(stack, manual.PATCH_SWITCH_NAME)
    assert patch["field_data"]["mock_fail_actions"] == "connect_ports"
    router = _device(stack, manual.CONFIG_DEVICE_NAME)
    assert router["poll_interval_seconds"] == 60
    bravo = stack.device_groups["Lab Bravo"]["devices"]
    names = (
        manual.L3_SWITCH_NAME,
        manual.PATCH_SWITCH_NAME,
        *manual.DUT_NAMES,
        manual.CONFIG_DEVICE_NAME,
        manual.FIREWALL_NAME,
    )
    assert all(_device(stack, n)["id"] in bravo for n in names)
    by_id = {d["id"]: d["name"] for d in stack.devices.values()}
    cables = sorted(
        tuple(
            sorted([(by_id[c["device_a_id"]], c["port_a"]), (by_id[c["device_b_id"]], c["port_b"])])
        )
        for c in stack.connections
        if {by_id[c["device_a_id"]], by_id[c["device_b_id"]]} & set(names)
    )
    assert cables == [
        (("AAA-RTR - 10.9.0.1", "eth32"), ("Manual sample L3 switch", "eth1")),
        (("AAA-RTR - 10.9.0.2", "eth32"), ("Manual sample L3 switch", "eth2")),
        (("Manual sample DUT 1", "eth1"), ("Manual sample patch switch", "0/0/1")),
        (("Manual sample DUT 2", "eth1"), ("Manual sample patch switch", "0/0/2")),
        (("Manual sample firewall", "eth1"), ("Manual sample patch switch", "0/0/3")),
    ]
    history = stack.config_versions[router["id"]]
    assert [(v["version_number"], v["description"], v["author_name"]) for v in history] == [
        (1, "Baseline", "admin1"),
        (2, "Move to the test VLAN", "admin1"),
        (3, "Restored from v1", "admin1"),
    ]
    assert history[2]["restored_from_id"] == history[0]["id"]
    assert history[2]["config"] == history[0]["config"] != history[1]["config"]
    (l3_config,) = stack.config_versions[_device(stack, manual.L3_SWITCH_NAME)["id"]]
    assert (l3_config["description"], l3_config["config"]) == ("Lab addressing", manual.L3_CONFIG)


def test_a_fresh_run_gives_user2_its_topologies(storied):
    stack = storied
    by_id = {d["id"]: d["name"] for d in stack.devices.values()}

    def nodes(name: str) -> list[str]:
        canvas = _topology(stack, name)["canvas_data"]
        return [by_id[n["data"]["device"]["id"]] for n in canvas["nodes"]]

    assert nodes("Spine-leaf") == [
        "Manual sample L3 switch",
        "AAA-RTR - 10.9.0.1",
        "AAA-RTR - 10.9.0.2",
        "AAA-RTR - 10.9.0.3",
        "AAA-RTR - 10.9.0.4",
    ]
    spine = _topology(stack, "Spine-leaf")["canvas_data"]
    assert [e["data"]["layer"] for e in spine["edges"]] == ["L3", "L3", "L1", "L2"]
    assert spine["nodes"][0]["data"]["l3"] == {"routes": manual.SPINE_ROUTES}
    assert nodes("HA failover pair") == [
        "AAA-LB - 10.9.1.1",
        "AAA-LB - 10.9.1.2",
        "Manual sample DUT 1",
        "Manual sample DUT 2",
    ]
    assert nodes("VPC peering") == ["AAA-SRV - 10.9.2.1"]
    assert nodes("Backbone check") == ["Manual sample firewall", "Manual sample access switch 1"]
    assert _topology(stack, "Backbone check")["canvas_data"]["edges"] == []


def test_a_fresh_run_live_edits_the_ha_booking_and_its_link_fails(storied):
    stack = storied
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    assert drill["status"] == "ACTIVE"
    assert drill["topology_id"] == _topology(stack, "HA failover pair")["id"]
    assert manual.parse_time(drill["end_time"]) == T0 + manual.WINDOW
    fork = stack.forks[drill["id"]]
    v1, v2, v3 = fork["versions"]
    assert (v1["restored_from_id"], v2["restored_from_id"], v3["restored_from_id"]) == (
        None,
        None,
        v1["id"],
    )
    assert fork["marker"] == v2["id"]
    assert fork["draft"] == v2["canvas_data"] == v3["canvas_data"]
    linked = [e["id"] for e in v3["canvas_data"]["edges"]]
    assert manual.FAILOVER_EDGE_ID in linked
    assert manual.FAILOVER_EDGE_ID not in [e["id"] for e in v1["canvas_data"]["edges"]]


def test_a_fresh_run_makes_the_three_other_bookings(storied):
    stack = storied
    (spine,) = _rows_of(stack, "user2", SPINE_PURPOSE)
    assert spine["status"] == "COMPLETED" and stack.forks[spine["id"]]
    (future,) = _rows_of(stack, "user2", PENDING_PURPOSE)
    assert future["status"] == "PENDING"
    start = manual.parse_time(future["start_time"])
    assert start == T0 + timedelta(days=3)
    # notifications extended it once, by two hours
    assert manual.parse_time(future["end_time"]) == start + timedelta(days=1, hours=2)
    (peer,) = _rows_of(stack, "user5", PEER_PURPOSE)
    assert peer["status"] == "ACTIVE" and peer["topology_id"] is None
    assert [stack.devices[d]["name"] for d in peer["device_ids"]] == [
        "AAA-STG - 10.9.3.1",
        "AAA-STG - 10.9.3.2",
    ]


def test_a_fresh_run_fills_the_purpose_review_queue_with_three(storied):
    stack = storied
    queue = [
        r
        for owner, purpose, _category in manual.QUEUE_BOOKINGS
        for r in _rows_of(stack, owner, purpose)
    ]
    assert [r["status"] for r in queue] == ["COMPLETED"] * 3
    assert all(r["purpose_suggestion"] and not r["purpose_suggestion_dismissed_at"] for r in queue)
    assert [r["purpose_category"] for r in queue] == [None, None, "support_case_replication"]
    (spine,) = _rows_of(stack, "user2", SPINE_PURPOSE)
    assert spine["purpose_suggestion_dismissed_at"]


def test_a_fresh_run_sets_the_bell_the_settings_and_the_accounts(storied):
    stack = storied
    user2 = stack.users["user2"]["id"]
    mine = [n for n in stack.notifications if n["user_id"] == user2]
    read = [n for n in mine if n["read_at"]]
    assert read == [min(mine, key=lambda n: n["created_at"])]
    assert [n["title"] for n in mine].count("Reservation updated") == 1
    assert stack.notification_events[user2] == {"device.health_transition": False}
    assert "newcomer" in stack.users
    filters = {
        u: stack.profile_filters.get(stack.users[u]["id"])
        for u in ("user2", "admin2", "admin3", "admin4")
    }
    assert filters == {
        "user2": {"topologies": {"search": "", "owner": "mine"}},
        "admin2": {"topologies": {"search": "Partial Mesh Gap"}},
        "admin3": {"inventory": {"search": "Manual sample firewall"}},
        "admin4": {"inventory": {"search": "Manual sample router"}},
    }


def test_the_device_admin3_searches_for_is_admin1s_with_one_cable_and_free_ports(storied):
    """admin-equipment's expanded row: admin3's saved search names exactly one device,
    created by admin1 (its "Created by" never names the superadmin), with a cabled
    port and free ones; admin1 also made its ports and its cable."""
    stack = storied
    search = stack.profile_filters[stack.users["admin3"]["id"]]["inventory"]["search"]
    (found,) = [d for d in stack.devices.values() if search in d["name"]]
    assert found["name"] == manual.FIREWALL_NAME
    assert stack.device_creators[found["id"]] == "admin1"
    assert stack.ports[found["id"]] == [f"eth{i}" for i in range(1, 9)]
    cabled = [c for c in stack.connections if found["id"] in (c["device_a_id"], c["device_b_id"])]
    assert [(c["port_a"], c["port_b"]) for c in cabled] == [("eth1", "0/0/3")]
    assert found["id"] in stack.device_groups["Lab Bravo"]["devices"]
    admin1 = stack.users["admin1"]["email"]
    firewall_writes = [
        (method, path)
        for method, path, email in stack.request_callers
        if email == admin1 and method == "POST" and "/config-versions" not in path
    ]
    assert ("POST", "/inventory/devices") in firewall_writes
    assert ("POST", f"/inventory/devices/{found['id']}/ports/bulk") in firewall_writes
    assert ("POST", "/cabling/connections") in firewall_writes


@pytest.mark.parametrize("creator", ["admin", None], ids=["another account", "no creator"])
def test_a_firewall_of_the_sample_name_not_made_by_admin1_is_refused(
    populated, monkeypatch, capsys, creator
):
    stack = populated.clone()
    template = next(t for t in stack.templates.values() if t["name"] == manual.DUT_TEMPLATE_NAME)
    device_id = stack.new_id()
    with stack.lock:
        device = {
            "id": device_id,
            "name": manual.FIREWALL_NAME,
            "template_id": template["id"],
            "topology_type": "PHYSICAL",
            "field_data": {"ip": "192.0.2.205"},
        }
        stack.devices[device["id"]] = device
        if creator is not None:
            stack.device_creators[device["id"]] = creator
        stack.ports[device["id"]] = []
    stack.requests.clear()
    code, _out, err = _run(stack, monkeypatch, only=("sample-gear",))
    assert code == 1
    assert err == (
        "seed-manual refused: the device 'Manual sample firewall' exists and was not "
        "created by admin1, as the sample is; seed-manual changes no device, so remove it "
        "and run again\n"
    )
    assert stack.device_creators.get(device["id"]) == creator
    assert not [r for r in _writes(stack) if f"/inventory/devices/{device['id']}" in r[1]]


def _trunks(stack: FakeStack) -> dict[str, dict]:
    """The cables between the two sample access switches, by their (shared) port name."""
    ids = {_device(stack, n)["id"] for n in manual.ACCESS_SWITCH_NAMES}
    return {
        c["port_a"]: c
        for c in stack.connections
        if {c["device_a_id"], c["device_b_id"]} == ids and c["port_a"] == c["port_b"]
    }


def _sharing(cable: dict) -> str:
    return cable.get("sharing", "exclusive")


def test_a_fresh_run_shares_one_trunk_between_two_access_switches(storied):
    """admin-equipment's Connections figure and user-topology's backbone figure: two
    Layer 2 switches in Lab Bravo, joined eth7 to eth7 and eth8 to eth8 and by nothing
    else, the eth8 trunk shared by the superadmin through the chain the read named,
    the eth7 trunk left exclusive."""
    stack = storied
    driver = stack.drivers[manual.L2_DRIVER_NAME]
    assert driver["connection_type"] == "Layer 2 Switch"
    template = stack.templates[manual.ACCESS_TEMPLATE_NAME]
    assert template["driver_id"] == driver["id"]
    assert template["icon"] == manual.icon_for(manual.SWITCH)
    switches = [_device(stack, n) for n in manual.ACCESS_SWITCH_NAMES]
    bravo = stack.device_groups["Lab Bravo"]["devices"]
    for switch in switches:
        assert switch["template_id"] == template["id"]
        assert switch["id"] in bravo
        assert stack.ports[switch["id"]] == [f"eth{i}" for i in range(1, 9)]
    ids = {s["id"] for s in switches}
    touching = [c for c in stack.connections if ids & {c["device_a_id"], c["device_b_id"]}]
    trunks = _trunks(stack)
    assert sorted(trunks) == ["eth7", "eth8"] and len(touching) == 2
    assert (_sharing(trunks["eth7"]), _sharing(trunks["eth8"])) == ("exclusive", "shared")
    assert trunks["eth8"]["modified_by"] == "admin"
    shared = f"/cabling/connections/{trunks['eth8']['id']}"
    assert [r for r in stack.requests if r[1].startswith(shared)] == [
        ("GET", f"{shared}/sharing-chain"),
        ("PATCH", shared),
    ]


def test_a_rerun_shares_the_trunk_again_and_writes_nothing_else(storied, monkeypatch):
    """A trunk an admin made exclusive since is shared again, by the one change of
    its own chain, and nothing else is written."""
    stack = storied.clone()
    trunk = _trunks(stack)["eth8"]
    trunk["sharing"] = "exclusive"
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1))
    assert (code, err) == (0, "")
    assert _writes(stack) == [("PATCH", f"/cabling/connections/{trunk['id']}")]
    assert _sharing(_trunks(stack)["eth8"]) == "shared"
    assert "the eth8 trunk shared now" in out


EXCLUSIVE_TRUNK_WARNING = (
    "  WARNING: the sample trunk eth7 between 'Manual sample access switch 1' and 'Manual "
    "sample access switch 2' was found shared and is left as it is; the Connections figure "
    "(admin-equipment/connections-sharing) expects it exclusive"
)


def test_an_exclusive_trunk_found_shared_is_warned_about_left_shared_and_the_run_goes_on(
    storied, monkeypatch
):
    """An admin's Share on the eth7 trunk is an honest change: the run prints one
    WARNING, changes nothing about that cable, and still does the rest of its piece
    (the eth8 trunk, made exclusive since, is shared again) and every later piece (one
    of them writes admin3's saved search, removed here, again)."""
    stack = storied.clone()
    trunks = _trunks(stack)
    trunks["eth7"]["sharing"] = "shared"
    trunks["eth8"]["sharing"] = "exclusive"
    kept = copy.deepcopy(trunks["eth7"])
    admin3 = stack.users["admin3"]["id"]
    saved = stack.profile_filters.pop(admin3)
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1))
    assert (code, err) == (0, "")
    assert [line for line in out.splitlines() if "WARNING" in line] == [EXCLUSIVE_TRUNK_WARNING]
    assert _trunks(stack)["eth7"] == kept
    assert _sharing(_trunks(stack)["eth8"]) == "shared"
    assert stack.profile_filters[admin3] == saved
    assert [w for w in _writes(stack) if w[1].startswith("/cabling/")] == [
        ("PATCH", f"/cabling/connections/{trunks['eth8']['id']}")
    ]
    # accounts-and-prefs, then held-port and device-plans, the two that run last.
    assert _summary_lines(out)[-3] == "accounts-and-prefs: admin3 inventory"
    assert _summary_lines(out)[-2].startswith("held-port: hold ")
    assert _summary_lines(out)[-1].startswith("device-plans: admin1's written plan ")


@pytest.mark.parametrize("hidden", ["eth7", "eth8"])
def test_a_trunk_not_listed_after_it_was_made_stops_the_run_before_any_sharing_change(
    storied, monkeypatch, hidden
):
    """The trunk's own listing must name it; one it leaves out stops the run before
    the eth8 trunk, made exclusive since, is shared again or anything else is written."""
    stack = storied.clone()
    _trunks(stack)["eth8"]["sharing"] = "exclusive"
    target = _trunks(stack)[hidden]["id"]
    real = manual.listed_connections

    def without_the_trunk(client, device_id=None):
        return [c for c in real(client, device_id) if c["id"] != target]

    monkeypatch.setattr(manual, "listed_connections", without_the_trunk)
    stack.requests.clear()
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        f"the sample trunk {hidden} between 'Manual sample access switch 1' and 'Manual sample "
        "access switch 2' is not listed after it was made; run again"
    )
    assert _writes(stack) == []
    assert _sharing(_trunks(stack)["eth8"]) == "exclusive"


@pytest.mark.parametrize(
    "answer",
    [{"connection_ids": "and another"}, {"shareable": False}],
    ids=["another cable in the chain", "not shareable"],
)
def test_a_trunk_the_chain_read_does_not_clear_is_never_changed(populated, monkeypatch, answer):
    """The change is sent only for a chain read naming exactly the trunk and calling
    it shareable; otherwise the run stops before any PATCH."""
    stack = populated.clone()
    real = stack._chain

    def chain(cid):
        row, read = real(cid)
        if row is not None and "connection_ids" in answer:
            read = {**read, "connection_ids": sorted([cid, str(uuid.uuid4())])}
        if row is not None and "shareable" in answer:
            read = {**read, "shareable": answer["shareable"]}
        return row, read

    stack._chain = chain
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        "the sample trunk eth8 between 'Manual sample access switch 1' and 'Manual sample "
        "access switch 2' cannot be shared on its own (cabling reads another cable into its "
        "chain, or calls it not shareable); seed-manual shares only that one cable, so check "
        "the two switches and run again"
    )
    assert not [r for r in stack.requests if r[0] == "PATCH"]
    assert _sharing(_trunks(stack)["eth8"]) == "exclusive"


def test_a_sharing_change_the_stack_refuses_stops_the_run(populated, monkeypatch):
    stack = populated.clone()
    stack.refuse_sharing = 409
    code, _out, err = _run(stack, monkeypatch, only=("sample-gear",))
    trunk = _trunks(stack)["eth8"]
    assert code == 1
    assert err == (
        "Seed failed in phase 'Manual sample data': 1 request not completed; "
        f"PATCH /api/cabling/connections/{trunk['id']} answered 409\n"
    )
    assert _sharing(trunk) == "exclusive"


def test_a_second_run_sends_no_write_and_signs_each_account_in_once(storied, monkeypatch):
    stack = storied.clone()
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1))
    assert (code, err) == (0, "")
    assert _writes(stack) == []
    signed_in = [
        line.removeprefix("Logged in as ")
        for line in out.splitlines()
        if line.startswith("Logged in as ")
    ]
    assert sorted(signed_in[1:]) == sorted(
        ["admin1", "admin2", "admin3", "admin4", "newcomer", "user2", "user5", "user8", "user11"]
    )
    assert stack.requests.count(SIGN_IN) == len(signed_in) == 10
    short = {
        purpose: _rows_of(stack, owner, purpose)[0]
        for owner, purpose in (
            ("user2", FORK_PURPOSE),
            ("user2", SPINE_PURPOSE),
            ("user2", PENDING_PURPOSE),
            ("user5", PEER_PURPOSE),
        )
    }
    drill, spine, future, peer = short.values()
    assert _summary_lines(out)[1:] == [
        "sample-gear: 8 devices (Manual sample L3 switch, Manual sample patch switch refusing "
        "connect_ports, 2 DUTs, Manual sample router, Manual sample firewall by admin1, "
        "2 access switches), 7 cables, the eth8 trunk already shared, 0 config version(s) "
        "written now",
        "story-topologies: 5 topologies for user2, 0 created, 0 canvases saved",
        f"fork-story: reused reservation {drill['id'][:8]} for user2 on 'HA failover pair': "
        "0 fork step(s) now, wiring 3 rows, the failover link FAILED",
        f"reservation-variety: finished booking {spine['id'][:8]} on 'Spine-leaf' kept "
        f"(COMPLETED); future booking {future['id'][:8]} kept (PENDING, starts "
        f"{future['start_time']}); user5's booking {peer['id'][:8]} kept (ACTIVE, ends "
        f"{peer['end_time']})",
        "purpose-queue: 3 finished bookings in the queue (0 made now), 0 other suggestion(s) of "
        "the story dismissed",
        "notifications: nothing to do",
        "accounts-and-prefs: nothing to do",
        "held-port: hold 00000000 kept; save 00000000 kept; refused 00000000 kept",
        "device-plans: admin1's written plan 00000000 kept (2 created, 1 refused, 1 not tried); "
        "the plan under review 00000000 kept (3 devices to create, 2 left out); the plan from a "
        "table 00000000 kept (4 devices to create, 2 left out)",
    ]


def test_a_run_near_the_end_of_the_week_rebooks_the_week_long_ones(storied, monkeypatch):
    stack = storied.clone()
    later = T0 + timedelta(days=6, hours=12)
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    (peer,) = _rows_of(stack, "user5", PEER_PURPOSE)
    (spine,) = _rows_of(stack, "user2", SPINE_PURPOSE)
    code, out, err = _run(stack, monkeypatch, at=later)
    assert (code, err) == (0, "")
    assert (drill["status"], peer["status"], spine["status"]) == (
        "COMPLETED",
        "COMPLETED",
        "COMPLETED",
    )
    new_drill = [r for r in _rows_of(stack, "user2", FORK_PURPOSE) if r["status"] == "ACTIVE"]
    assert [manual.parse_time(r["start_time"]) for r in new_drill] == [later]
    assert len(stack.forks[new_drill[0]["id"]]["versions"]) == 3
    assert len([r for r in _rows_of(stack, "user5", PEER_PURPOSE) if r["status"] == "ACTIVE"]) == 1
    assert len(_rows_of(stack, "user2", SPINE_PURPOSE)) == 1  # the finished one is permanent
    assert f"Released reservation {drill['id'][:8]} (ends within 1 day)" in out
    # the week's ended rows leave Purpose Review: classified, then dismissed
    assert drill["purpose_suggestion_dismissed_at"] and peer["purpose_suggestion_dismissed_at"]


def test_a_run_when_the_future_booking_is_a_day_away_books_it_again(storied, monkeypatch):
    stack = storied.clone()
    (future,) = _rows_of(stack, "user2", PENDING_PURPOSE)
    later = T0 + timedelta(days=2, hours=12)
    code, out, err = _run(
        stack, monkeypatch, at=later, only=("reservation-variety", "notifications")
    )
    assert (code, err) == (0, "")
    assert future["status"] == "CANCELLED"
    assert f"Cancelled reservation {future['id'][:8]} (it starts within 1 day)" in out
    (fresh,) = [r for r in _rows_of(stack, "user2", PENDING_PURPOSE) if r["status"] == "PENDING"]
    assert manual.parse_time(fresh["start_time"]) == later + timedelta(days=3)
    assert manual.parse_time(fresh["end_time"]) == later + timedelta(days=4, hours=2)


def test_a_started_future_booking_is_released_and_booked_again(storied, monkeypatch):
    stack = storied.clone()
    (future,) = _rows_of(stack, "user2", PENDING_PURPOSE)
    future["status"] = "ACTIVE"
    code, out, _err = _run(
        stack, monkeypatch, at=T0 + timedelta(days=3, hours=1), only=("reservation-variety",)
    )
    assert code == 0
    assert future["status"] == "COMPLETED"
    assert f"Released reservation {future['id'][:8]} (it has started)" in out


def test_a_stopped_fork_story_is_finished_by_the_next_run(storied, monkeypatch):
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    fork = stack.forks[drill["id"]]
    v1, v2, _v3 = fork["versions"]
    fork["versions"] = [v1, v2]
    fork["draft"], fork["marker"] = v1["canvas_data"], v1["id"]
    stack.requests.clear()
    code, out, _err = _run(stack, monkeypatch, only=("fork-story",))
    assert code == 0
    assert [w[1].rsplit("/", 2)[-2:] for w in _writes(stack)] == [
        ["fork", "save"],
        [v2["id"], "restore"],
    ]
    assert fork["versions"][2]["restored_from_id"] == v1["id"] and fork["marker"] == v2["id"]
    assert "fork-story: reused reservation" in out and "2 fork step(s) now" in out


def test_a_drill_whose_fork_another_hand_changed_is_released_and_booked_again(storied, monkeypatch):
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    fork = stack.forks[drill["id"]]
    fork["versions"].append(dict(fork["versions"][-1], id=stack.new_id(), version_number=4))
    code, out, _err = _run(stack, monkeypatch, only=("fork-story",))
    assert code == 0
    assert drill["status"] == "COMPLETED"
    assert f"Released reservation {drill['id'][:8]} (its fork history is not the story's)" in out
    (fresh,) = [r for r in _rows_of(stack, "user2", FORK_PURPOSE) if r["status"] == "ACTIVE"]
    assert len(stack.forks[fresh["id"]]["versions"]) == 3


def test_a_queue_row_a_reviewer_dismissed_is_replaced(storied, monkeypatch):
    stack = storied.clone()
    owner, purpose, _ = manual.QUEUE_BOOKINGS[0]
    (row,) = _rows_of(stack, owner, purpose)
    row["purpose_suggestion_dismissed_at"] = "2026-12-12T19:00:00Z"
    code, out, _err = _run(stack, monkeypatch, only=("purpose-queue",))
    assert code == 0
    fresh = [r for r in _rows_of(stack, owner, purpose) if r is not row]
    assert [(r["status"], bool(r["purpose_suggestion"])) for r in fresh] == [("COMPLETED", True)]
    assert "(1 made now)" in out


# -- what the story must never touch ----------------------------------------------------


def test_a_used_stack_keeps_every_row_no_marker_names(populated, monkeypatch):
    """The reviewer's attack: lookalike rows on a stack full of leftovers. Each shares
    all but one part of a marker; none is adopted, released, cancelled, classified,
    dismissed, or read, also on a run that ends and rebooks every week-long piece."""
    stack = populated.clone()
    assert _run(stack, monkeypatch)[0] == 0
    user2, user3, user5, user8 = (
        stack.users[u]["id"] for u in ("user2", "user3", "user5", "user8")
    )
    ha = _topology(stack, "HA failover pair")["id"]
    vpc = _topology(stack, "VPC peering")["id"]
    near = (T0 + timedelta(days=6, hours=13)).isoformat()
    base = {
        "status": "ACTIVE",
        "start_time": T0.isoformat(),
        "end_time": near,
        "device_ids": [],
        "dynamic_requests": [],
        "purpose_category": None,
        "purpose_suggestion": None,
        "purpose_suggestion_dismissed_at": None,
    }
    lookalikes = {
        "drill, other topology": dict(base, user_id=user2, purpose=FORK_PURPOSE, topology_id=vpc),
        "drill, other purpose": dict(base, user_id=user2, purpose="Failover drill", topology_id=ha),
        "drill, other owner": dict(base, user_id=user3, purpose=FORK_PURPOSE, topology_id=ha),
        "future, no topology": dict(
            base, user_id=user2, purpose=PENDING_PURPOSE, topology_id=None, status="PENDING"
        ),
        "peer, from a topology": dict(base, user_id=user5, purpose=PEER_PURPOSE, topology_id=ha),
        "queue, from a topology": dict(
            base,
            user_id=user8,
            purpose=manual.QUEUE_BOOKINGS[0][1],
            topology_id=vpc,
            status="COMPLETED",
        ),
        "ended, suggested, not ours": dict(
            base,
            user_id=user2,
            purpose="Spine-leaf bring-up, take two",
            topology_id=None,
            status="COMPLETED",
            purpose_suggestion={"distribution": []},
        ),
        "ended, unsuggested, not ours": dict(
            base, user_id=user5, purpose="Throughput", topology_id=None, status="CANCELLED"
        ),
    }
    for row in lookalikes.values():
        row["id"] = stack.new_id()
        stack.reservations[row["id"]] = row
    foreign_topology = {
        "id": stack.new_id(),
        "name": "HA failover pair",
        "created_by": user3,
        "revision": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "canvas_data": {"nodes": [], "edges": []},
    }
    stack.topologies[foreign_topology["id"]] = foreign_topology
    stack.notifications.append(
        {
            "id": stack.new_id(),
            "user_id": user2,
            "event_type": "device.health_transition",
            "title": "Device health changed",
            "data": {"device_id": "x"},
            "read_at": None,
            "created_at": "2026-01-01T00:00:00Z",
        }
    )
    before = {name: dict(r) for name, r in lookalikes.items()}
    # Every notification unread again, so the run must pick one to mark read.
    for note in stack.notifications:
        note["read_at"] = None
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(days=6, hours=12))
    assert (code, err) == (0, ""), out
    assert {name: stack.reservations[r["id"]] for name, r in lookalikes.items()} == before
    assert stack.topologies[foreign_topology["id"]] == foreign_topology
    (oldest_foreign,) = [
        n for n in stack.notifications if n["event_type"] == "device.health_transition"
    ]
    assert oldest_foreign["read_at"] is None
    marked_read = [n for n in stack.notifications if n["read_at"]]
    ours = {r["id"] for r in stack.reservations.values() if r["user_id"] == user2}
    ours -= {r["id"] for r in lookalikes.values()}
    assert len(marked_read) == 1 and marked_read[0]["data"]["reservation_id"] in ours


# -- refusals, word for word ------------------------------------------------------------


def _refusal(stack: FakeStack, monkeypatch, **run) -> str:
    code, _out, err = _run(stack, monkeypatch, **run)
    assert code == 1, _out
    assert err.count("\n") == 1 and err.startswith("seed-manual refused: "), err
    return err.removeprefix("seed-manual refused: ").rstrip("\n")


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("Manual sample router", {"poll_interval_seconds": 300}),
        ("Manual sample patch switch", {"field_data": {"ip": "192.0.2.202"}}),
        ("Manual sample DUT 1", {"template_id": "another-template"}),
        ("Manual sample DUT 2", {"field_data": {"ip": "10.1.1.1"}}),
    ],
    ids=["poll interval", "the knob removed", "template", "address"],
)
def test_a_sample_device_someone_changed_is_refused_not_changed(storied, monkeypatch, name, change):
    stack = storied.clone()
    device = _device(stack, name)
    device.update(change)
    before = dict(device)
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        f"the device {name!r} exists and is not the sample's (another template, field, or "
        "poll interval); seed-manual changes no device, so remove it and run again"
    )
    assert _device(stack, name) == before


def test_a_driver_of_the_samples_name_and_another_kind_is_refused(populated, monkeypatch):
    stack = populated.clone()
    stack.drivers[manual.L3_DRIVER_NAME] = {
        "id": stack.new_id(),
        "name": manual.L3_DRIVER_NAME,
        "connection_type": "Management",
    }
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        "a driver named 'Manual Sample Layer 3 Switch Driver' exists and is not a Layer 3 "
        "Switch driver; seed-manual uses only a driver it uploaded, so rename or remove that "
        "driver"
    )


def test_a_template_of_the_samples_name_on_another_driver_is_refused(populated, monkeypatch):
    stack = populated.clone()
    foreign = {
        "id": stack.new_id(),
        "name": manual.PATCH_TEMPLATE_NAME,
        "template_type": "device",
        "driver_id": "someone-elses",
        "icon": None,
    }
    stack.templates[manual.PATCH_TEMPLATE_NAME] = dict(foreign)
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        "a template named 'Manual sample patch switch' exists on another driver; seed-manual "
        "uses only a template it created, so rename or remove that template"
    )
    # Refused before the icon fill: a null icon on someone else's template stays null.
    assert stack.templates[manual.PATCH_TEMPLATE_NAME] == foreign


def test_an_uplink_port_someone_cabled_is_refused_and_left(populated, monkeypatch):
    stack = populated.clone()
    router = _device(stack, "AAA-RTR - 10.9.0.1")
    other = _device(stack, "AAA-SRV - 10.9.2.2")
    foreign = {
        "id": stack.new_id(),
        "device_a_id": router["id"],
        "port_a": "eth32",
        "device_b_id": other["id"],
        "port_b": "eth9",
    }
    stack.connections.append(foreign)
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        "the sample cable eth1 to eth32 was not made: a port at one of its ends carries a "
        "connection outside the plan; seed-manual changes no cable it did not make"
    )
    assert foreign in stack.connections


def test_the_topologies_need_the_gear(populated, monkeypatch):
    assert _refusal(populated.clone(), monkeypatch, only=("story-topologies",)) == (
        "the stack has no Manual sample L3 switch, Manual sample patch switch, Manual sample "
        "DUT 1, Manual sample DUT 2, Manual sample firewall, Manual sample router, Manual "
        "sample access switch 1, Manual sample access switch 2; run the sample-gear piece first"
    )


def test_the_drill_needs_the_topologies(populated, monkeypatch):
    assert _refusal(populated.clone(), monkeypatch, only=("fork-story",)) == (
        "user2 has no topology 'HA failover pair'; run the story-topologies piece first"
    )


def test_too_few_load_balancers_is_refused(populated, monkeypatch):
    stack = populated.clone()
    for device in stack.devices.values():
        if "-LB - " in device["name"] and device["name"] != "AAA-LB - 10.9.1.1":
            device["status"] = "RESERVED"
    assert _refusal(stack, monkeypatch, only=("sample-gear", "story-topologies")) == (
        "user2 can see 1 AVAILABLE load balancer(s) and the story needs 2; is the stack "
        "seeded, or are they all reserved?"
    )


def test_a_link_that_never_fails_stops_the_run_after_its_wait(storied, monkeypatch):
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    drill["end_time"] = (T0 + timedelta(hours=1)).isoformat()
    stack.wiring_reads_before_rows = 10_000
    slept: list[float] = []
    monkeypatch.setattr(manual, "utc_now", lambda: T0)
    monkeypatch.setattr(manual, "_sleep", slept.append)
    stack.now = T0
    code, _out, err = _main(stack, monkeypatch, ["manual", "--only", "fork-story"])
    (fresh,) = [r for r in _rows_of(stack, "user2", FORK_PURPOSE) if r is not drill]
    assert code == 1
    assert err == (
        f"seed-manual refused: reservation {fresh['id'][:8]}'s wiring still lacks an ACTIVE "
        "L1 row, an ACTIVE L2 row, a FAILED L1 row on Manual sample patch switch after "
        "120 s (see the execution service's log)\n"
    )
    assert slept == [manual.POLL_SECONDS] * (manual.WIRING_WAIT_SECONDS // manual.POLL_SECONDS)


def test_a_refused_drill_booking_is_worded_by_its_status(storied, monkeypatch):
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    drill["status"] = "CANCELLED"

    def refuse(request: httpx.Request):
        if request.method == "POST" and request.url.path.endswith("/reservations/"):
            return httpx.Response(409, json={"detail": "SECRET-TEXT"})
        return None

    stack.on_request = refuse
    message = _refusal(stack, monkeypatch, only=("fork-story",))
    assert message == (
        "booking the live-editing sample reservation was refused (POST /api/reservations/ "
        "answered 409); a chosen device may be booked by someone else within the next 7 days"
    )


def test_a_refused_future_booking_names_its_window(storied, monkeypatch):
    stack = storied.clone()
    (future,) = _rows_of(stack, "user2", PENDING_PURPOSE)
    future["status"] = "CANCELLED"

    def refuse(request: httpx.Request):
        if request.method == "POST" and request.url.path.endswith("/reservations/"):
            return httpx.Response(409, json={"detail": "SECRET-TEXT"})
        return None

    stack.on_request = refuse
    assert _refusal(stack, monkeypatch, only=("reservation-variety",)) == (
        "booking the future sample reservation was refused (POST /api/reservations/ answered "
        "409); a chosen device may be booked by someone else in the booking's window"
    )


def test_a_classifier_that_does_not_answer_ok_is_refused(populated, monkeypatch):
    stack = populated.clone()
    stack.classify_outcome = "timeout"
    message = _refusal(stack, monkeypatch, only=("purpose-queue",))
    (row,) = _rows_of(stack, *manual.QUEUE_BOOKINGS[0][:2])
    assert message == (
        f"classifying reservation {row['id'][:8]}'s purpose answered 'timeout'; is the "
        "stack's AI classifier on? (GET /ai/status)"
    )


def test_a_newcomer_account_under_another_password_is_refused(populated, monkeypatch):
    stack = populated.clone()
    stack.users["newcomer"] = {
        "id": stack.new_id(),
        "username": "newcomer",
        "email": "newcomer@herd.dev",
        "role": "user",
    }
    assert _refusal(stack, monkeypatch, only=("accounts-and-prefs",)) == (
        "an account 'newcomer' exists and refused the story's sign-in; seed-manual changes "
        "no account, so remove it and run again"
    )


def test_a_newcomer_who_can_see_devices_is_refused(storied, monkeypatch):
    stack = storied.clone()
    newcomer = stack.users["newcomer"]["id"]
    stack.groups["Lab Bravo Tier 1"]["members"].append(newcomer)
    seen = len(stack.devices)
    assert _refusal(stack, monkeypatch, only=("accounts-and-prefs",)) == (
        f"newcomer can see {seen} device(s); the empty-inventory figure needs an account no "
        "device group is granted to"
    )


def test_a_new_booking_whose_fork_is_not_one_snapshot_is_refused(storied, monkeypatch):
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    drill["status"] = "CANCELLED"
    real_fork_of = stack._fork_of

    def two_snapshots(rid, caller, create=False):
        fork, refusal = real_fork_of(rid, caller, create)
        if fork is not None and len(fork["versions"]) == 1:
            # a second snapshot that is a restore: no prefix of the story
            fork["marker"] = fork["versions"][0]["id"]
            fork["versions"].append(stack._version(fork, fork["draft"]))
            fork["marker"] = None
        return fork, refusal

    monkeypatch.setattr(stack, "_fork_of", two_snapshots)
    message = _refusal(stack, monkeypatch, only=("fork-story",))
    (fresh,) = [r for r in _rows_of(stack, "user2", FORK_PURPOSE) if r is not drill]
    assert message == (
        f"reservation {fresh['id'][:8]}'s new fork holds 2 version(s), not the one "
        "activation snapshot the story starts from"
    )


# -- a story topology is the story's only by its mark, checked before any write -------


def _add_topology(stack: FakeStack, owner: str, name: str, canvas: dict) -> dict:
    """A topology a person made: older than the story's, with the given canvas."""
    topology = {
        "id": stack.new_id(),
        "name": name,
        "created_by": stack.users[owner]["id"],
        "revision": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "canvas_data": canvas,
    }
    stack.topologies[topology["id"]] = topology
    return topology


def _canvas_of(stack: FakeStack, *names: str, mark: str = "") -> dict:
    nodes = [
        {"id": f"{mark}n{i}", "data": {"device": {"id": _device(stack, name)["id"]}}}
        for i, name in enumerate(names)
    ]
    return {"nodes": nodes, "edges": []}


def _bookings(stack: FakeStack) -> list[tuple[str, str]]:
    return [w for w in _writes(stack) if w == ("POST", "/reservations/")]


def _unmarked(name: str) -> str:
    return (
        f"user2 has a topology {name!r} the story did not make (its canvas is empty or no "
        "node of it carries the 'manual-sample-' mark); seed-manual books, edits, and builds "
        "on no topology it did not make, so rename or delete that topology and run again"
    )


@pytest.mark.parametrize(
    ("name", "devices"),
    [
        ("HA failover pair", ("AAA-LB - 10.9.1.1", "AAA-LB - 10.9.1.2")),
        ("Spine-leaf", ()),
        ("VPC peering", ("AAA-SRV - 10.9.2.1",)),
    ],
    ids=["a person's HA pair", "an empty one", "a person's one-server canvas"],
)
def test_a_story_named_topology_the_story_did_not_mark_is_refused_and_left(
    populated, monkeypatch, name, devices
):
    stack = populated.clone()
    theirs = _add_topology(stack, "user2", name, _canvas_of(stack, *devices))
    before = copy.deepcopy(theirs)
    assert _refusal(stack, monkeypatch) == _unmarked(name)
    assert stack.topologies[theirs["id"]] == before
    assert [w for w in _writes(stack) if w[1].startswith("/cabling/topologies")] == []
    assert [r for r in stack.reservations.values() if r["topology_id"] == theirs["id"]] == []


def test_a_person_s_older_ha_topology_stops_the_drill_before_it_books(storied, monkeypatch):
    """The reviewer's case: the drill must book again, and an older "HA failover pair"
    of user2's holding two load balancers is there; nothing is booked on it."""
    stack = storied.clone()
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    drill["status"] = "CANCELLED"
    pair = ("AAA-LB - 10.9.1.1", "AAA-LB - 10.9.1.2")
    _add_topology(stack, "user2", "HA failover pair", _canvas_of(stack, *pair))
    assert _refusal(stack, monkeypatch, only=("fork-story",)) == _unmarked("HA failover pair")
    assert _bookings(stack) == []


def test_a_node_without_the_mark_unmarks_the_whole_canvas():
    marked = {"nodes": [{"id": "manual-sample-n0"}, {"id": "manual-sample-n1"}]}
    assert manual.is_story_canvas(marked)
    assert not manual.is_story_canvas({"nodes": [*marked["nodes"], {"id": "dndnode_7"}]})
    assert not manual.is_story_canvas({"nodes": []})
    assert not manual.is_story_canvas(None)


@pytest.mark.parametrize(
    ("name", "lost", "piece"),
    [
        ("HA failover pair", "Manual sample DUT 2", "fork-story"),
        ("Spine-leaf", "Manual sample L3 switch", "reservation-variety"),
        ("Path check", "Manual sample router", "story-topologies"),
    ],
    ids=["HA pair without a DUT", "spine-leaf without its switch", "path check without its router"],
)
def test_a_marked_topology_whose_canvas_lost_a_story_device_is_refused_before_booking(
    storied, monkeypatch, name, lost, piece
):
    stack = storied.clone()
    for row in stack.reservations.values():
        if row["purpose"] in (FORK_PURPOSE, SPINE_PURPOSE):
            row["status"] = "CANCELLED"  # each piece must book again
    canvas = _topology(stack, name)["canvas_data"]
    gone = _device(stack, lost)["id"]
    canvas["nodes"] = [n for n in canvas["nodes"] if n["data"]["device"]["id"] != gone]
    assert _refusal(stack, monkeypatch, only=(piece,)) == (
        f"user2's topology {name!r} carries the story's mark but its canvas has no node for "
        f"{lost}; seed-manual books a story topology only while its canvas is the story's, "
        "so delete that topology and run again (the story-topologies piece makes it anew)"
    )
    assert _bookings(stack) == []


def test_a_story_topology_a_person_added_a_node_to_is_refused_in_its_own_words(
    storied, monkeypatch
):
    """The story made it, then a node the editor names its own way was added: the
    refusal says so instead of saying the story did not make it."""
    stack = storied.clone()
    spine = _topology(stack, "Spine-leaf")
    added = _canvas_of(stack, "AAA-SRV - 10.9.2.1")["nodes"][0]
    spine["canvas_data"]["nodes"].append({**added, "id": "dndnode_7"})
    before = copy.deepcopy(spine)
    assert _refusal(stack, monkeypatch) == (
        "user2's topology 'Spine-leaf' has nodes with the story's 'manual-sample-' mark and "
        "a node without it, which the story never saves (an edit in the editor adds one); "
        "seed-manual books and builds only on a canvas that is wholly the story's, so rename "
        "or delete that topology and run again (the story-topologies piece makes it anew)"
    )
    assert stack.topologies[spine["id"]] == before
    assert _writes(stack) == []


@pytest.mark.parametrize(
    "devices",
    [
        ("AAA-LB - 10.9.1.1",),
        (
            "AAA-LB - 10.9.1.1",
            "AAA-LB - 10.9.1.2",
            "Manual sample DUT 1",
            "Manual sample DUT 2",
        ),
        ("AAA-SRV - 10.9.2.1", "AAA-SRV - 10.9.2.2"),
        (),
    ],
    ids=["one load balancer", "a clone of the HA pair", "two servers", "one node, no device"],
)
def test_a_marked_vpc_peering_that_is_not_one_server_is_refused_before_booking(
    populated, monkeypatch, devices
):
    """The reviewer's case: a clone of a story topology carries the mark, so a marked
    "VPC peering" the story did not make is adopted unless its canvas is checked; one
    that is not exactly one node naming a server stops the run before anything is
    booked on it, and it is left as it was."""
    stack = populated.clone()
    assert _run(stack, monkeypatch, only=("sample-gear",))[0] == 0
    canvas = _canvas_of(stack, *devices, mark="manual-sample-")
    if not devices:
        canvas["nodes"] = [{"id": "manual-sample-n0", "data": {}}]
    theirs = _add_topology(stack, "user2", "VPC peering", canvas)
    before = copy.deepcopy(theirs)
    assert _refusal(stack, monkeypatch) == (
        "user2's topology 'VPC peering' carries the story's mark but its canvas is not one "
        "node naming a server (a clone of another story topology carries the mark too); "
        "seed-manual books a story topology only while its canvas is the story's, so delete "
        "that topology and run again (the story-topologies piece makes it anew)"
    )
    assert stack.topologies[theirs["id"]] == before
    assert [r for r in stack.reservations.values() if r["topology_id"] == theirs["id"]] == []


def test_a_run_stopped_between_creating_a_topology_and_saving_it_is_finished_next(
    populated, monkeypatch
):
    stack = populated.clone()
    assert _run(stack, monkeypatch, only=("sample-gear",))[0] == 0
    user2 = stack.users["user2"]["id"]

    def names() -> list[str]:
        return sorted(t["name"] for t in stack.topologies.values() if t["created_by"] == user2)

    stack.fail_on = ("PUT", "/cabling/topologies/[^/]+", 1, 500)
    assert _run(stack, monkeypatch, only=("story-topologies",))[0] == 1
    assert names() == ["Spine-leaf (manual sample, being made)"]
    stack.fail_on = None
    code, out, err = _run(stack, monkeypatch, only=("story-topologies",))
    assert (code, err) == (0, "")
    assert "Finishing topology: Spine-leaf (a stopped run's)" in out
    assert "story-topologies: 5 topologies for user2, 4 created, 5 canvases saved" in out
    assert names() == sorted(manual.STORY_TOPOLOGIES)
    assert all(
        manual.is_story_canvas(_topology(stack, n)["canvas_data"]) for n in manual.STORY_TOPOLOGIES
    )


def test_another_account_s_topology_of_a_story_name_is_never_named(storied, monkeypatch):
    """The owner check is the seed's own: a listing that ignores `owner=mine` still
    never makes another account's topology the story's (or a reason to refuse)."""
    stack = storied.clone()
    stack.topology_owner_filter = False
    theirs = _add_topology(
        stack, "user3", "HA failover pair", _canvas_of(stack, "AAA-LB - 10.9.1.1")
    )
    before = copy.deepcopy(theirs)
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1))
    assert (code, err) == (0, ""), out
    assert stack.topologies[theirs["id"]] == before


def test_an_uplink_router_user2_cannot_see_is_not_made_a_leaf(storied, monkeypatch):
    """The L3 switch's eth1 leads to a router user2's listing leaves out: it is not
    taken as an uplink; the routers user2 sees are, and their ports are taken, so the
    run stops on the cable it cannot make."""
    stack = storied.clone()
    hidden = _device(stack, "AAA-RTR - 10.9.0.1")["id"]

    def hide(request: httpx.Request):
        owner = request.headers.get("authorization") == "Bearer t:user2@herd.dev"
        if request.method == "GET" and request.url.path.endswith("/inventory/devices") and owner:
            with stack.lock:
                page = stack._handle(request).json()
            page["items"] = [d for d in page["items"] if d["id"] != hidden]
            return httpx.Response(200, json=page)
        return None

    stack.on_request = hide
    assert _refusal(stack, monkeypatch, only=("sample-gear",)) == (
        "the sample cable eth1 to eth32 was not made: a port at one of its ends carries a "
        "connection outside the plan; seed-manual changes no cable it did not make"
    )


# -- the sample objects of reservation-detail are the story's only by their marks ------


def _plant(stack: FakeStack, kind: str) -> None:
    bravo = stack.device_groups["Lab Bravo"]["id"]
    if kind == "driver":
        stack.drivers[manual.HV_DRIVER_NAME] = {
            "id": stack.new_id(),
            "name": manual.HV_DRIVER_NAME,
            "connection_type": "Management",
        }
    elif kind == "login":
        stack.secrets[manual.HV_LOGIN_NAME] = {
            "id": stack.new_id(),
            "name": manual.HV_LOGIN_NAME,
            "type": "password",
            "description": "the lab's real hypervisor login",
        }
    else:
        stack.hypervisors[manual.HYPERVISOR_NAME] = {
            "id": stack.new_id(),
            "name": manual.HYPERVISOR_NAME,
            "enabled": True,
            "device_group_id": bravo,
            "hypervisor_type": "proxmox" if kind == "hypervisor type" else "mock",
            "endpoint": "https://pve.lab.example:8006"
            if kind == "hypervisor endpoint"
            else manual.HYPERVISOR_ENDPOINT,
        }


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        (
            "driver",
            "a driver named 'Manual Sample Hypervisor Driver' exists and is not a Hypervisor "
            "driver; seed-manual uses only a driver it uploaded, so rename or remove that driver",
        ),
        (
            "login",
            "a secret named 'manual-sample-hypervisor-login' exists and is not the sample's "
            "login (another type or description); seed-manual builds only on a login it "
            "created, so rename or remove that secret",
        ),
        (
            "hypervisor type",
            "the hypervisor 'Manual sample hypervisor' exists and is not the sample's mock "
            "(another type or endpoint); seed-manual builds only on a hypervisor it created, "
            "so rename or remove that hypervisor",
        ),
        (
            "hypervisor endpoint",
            "the hypervisor 'Manual sample hypervisor' exists and is not the sample's mock "
            "(another type or endpoint); seed-manual builds only on a hypervisor it created, "
            "so rename or remove that hypervisor",
        ),
    ],
)
def test_a_sample_object_of_the_samples_name_it_did_not_make_is_refused(
    populated, monkeypatch, kind, message
):
    stack = populated.clone()
    _plant(stack, kind)
    assert _refusal(stack, monkeypatch, only=("reservation-detail",)) == message
    built = [w for w in _writes(stack) if w[1] in ("/inventory/templates", "/reservations/")]
    assert built == []


# -- purpose-queue: a run stopped anywhere converges on the three -------------------------


@pytest.fixture(scope="module")
def before_queue(populated) -> FakeStack:
    """The story with every piece but purpose-queue in place."""
    stack = populated.clone()
    others = tuple(p.name for p in manual.STORY if p.name != "purpose-queue")
    with pytest.MonkeyPatch.context() as patch:
        code, out, err = _run(stack, patch, only=others)
    assert (code, err) == (0, ""), out
    return stack


def _waiting(stack: FakeStack) -> list[tuple[str, str, bool]]:
    """What Purpose Review holds or will hold once the sweep classifies: every ended
    row whose suggestion is not dismissed, as (owner, purpose, suggested)."""
    names = {u["id"]: u["username"] for u in stack.users.values()}
    return sorted(
        (names[r["user_id"]], r["purpose"], bool(r["purpose_suggestion"]))
        for r in stack.reservations.values()
        if r["status"] in manual.ENDED and not r["purpose_suggestion_dismissed_at"]
    )


def test_a_purpose_queue_run_stopped_before_any_of_its_requests_converges_on_three(
    before_queue, monkeypatch
):
    """Stopped before its first request, its second, and so on to its last (that
    request and every later one answer 503), the next run leaves exactly the three
    queue rows waiting, each suggested, and the run after it sends no write."""
    probe = before_queue.clone()
    sent: list[httpx.Request] = []
    probe.on_request = lambda request: sent.append(request)
    assert _run(probe, monkeypatch, only=("purpose-queue",))[0] == 0
    three = sorted((owner, purpose, True) for owner, purpose, _ in manual.QUEUE_BOOKINGS)
    assert _waiting(probe) == three
    assert len(sent) > 20
    for stop_at in range(1, len(sent) + 1):
        stack = before_queue.clone()
        count = itertools.count(1)

        def stop(request, k=stop_at, count=count):
            if next(count) >= k:
                return httpx.Response(503, json={"detail": "stopped"})
            return None

        stack.on_request = stop
        assert _run(stack, monkeypatch, only=("purpose-queue",))[0] == 1, stop_at
        stack.on_request = None
        code, out, err = _run(stack, monkeypatch, only=("purpose-queue",))
        assert (code, err) == (0, ""), (stop_at, out)
        assert _waiting(stack) == three, (stop_at, out)
        stack.requests.clear()
        assert _run(stack, monkeypatch, only=("purpose-queue",))[0] == 0
        assert _writes(stack) == [], stop_at


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            "not_eligible",
            "reservation {short} (Nightly qa_regression pass on the 9.4 firmware) is not "
            "eligible for classification: the stack did not queue it when it ended; is the "
            "stack's purpose classification on? (GET /ai/status)",
        ),
        (
            "no_such_code",
            "classifying reservation {short}'s purpose answered 409; see the reservations "
            "service's log",
        ),
    ],
)
def test_a_classify_conflict_other_than_already_suggested_is_refused(
    populated, monkeypatch, error, message
):
    stack = populated.clone()

    def conflict(request: httpx.Request):
        if request.method == "POST" and request.url.path.endswith("/classify"):
            return httpx.Response(409, json={"detail": {"error": error}})
        return None

    stack.on_request = conflict
    refusal = _refusal(stack, monkeypatch, only=("purpose-queue",))
    (row,) = _rows_of(stack, *manual.QUEUE_BOOKINGS[0][:2])
    assert refusal == message.format(short=row["id"][:8])


# -- the bell and the sign-ins ------------------------------------------------------------


def test_the_bell_reads_every_page_so_a_rerun_stays_write_free(storied, monkeypatch):
    """More than one page of notifications, the one marked read far down: a rerun
    still sees it and marks nothing, even with an unread one about the story on the
    first page."""
    stack = storied.clone()
    user2 = stack.users["user2"]["id"]
    (drill,) = _rows_of(stack, "user2", FORK_PURPOSE)
    newer = [{"device_id": "x"}] * 250 + [{"reservation_id": drill["id"]}]
    for data in newer:
        stack.notifications.append(
            {
                "id": stack.new_id(),
                "user_id": user2,
                "event_type": "x",
                "title": "Newer",
                "data": data,
                "read_at": None,
                "created_at": "2026-12-13T00:00:00Z",
            }
        )
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("notifications",))
    assert (code, err) == (0, "")
    assert "notifications: nothing to do" in out
    assert _writes(stack) == []


@pytest.mark.parametrize(
    ("username", "piece", "status", "tail"),
    [
        (
            "newcomer",
            "accounts-and-prefs",
            429,
            "the stack's sign-in allowance for this address is spent (IAM-LOGIN-7), so wait a "
            "minute and run again",
        ),
        ("newcomer", "accounts-and-prefs", 503, "see the auth service's log"),
        (
            "user2",
            "story-topologies",
            429,
            "the stack's sign-in allowance for this address is spent (IAM-LOGIN-7), so wait a "
            "minute and run again",
        ),
        ("user2", "story-topologies", 500, "see the auth service's log"),
    ],
    ids=["newcomer 429", "newcomer 503", "user2 429", "user2 500"],
)
def test_a_sign_in_refused_but_not_with_401_is_worded_by_status_and_registers_nothing(
    populated, monkeypatch, username, piece, status, tail
):
    """The newcomer is registered only after a 401; a 429 or a 5xx on its sign-in (or
    any account's) stops the run in words of its own, with no register request."""
    stack = populated.clone()
    email = f"{username}@herd.dev"

    def refuse(request: httpx.Request):
        if (
            request.url.path.endswith("/auth/login")
            and json.loads(request.content)["email"] == email
        ):
            return httpx.Response(status, json={"detail": "SECRET-TEXT"})
        return None

    stack.on_request = refuse
    assert _refusal(stack, monkeypatch, only=(piece,)) == (
        f"{username} could not sign in (POST /api/auth/login answered {status}); {tail}"
    )
    assert ("POST", "/auth/register") not in stack.requests
