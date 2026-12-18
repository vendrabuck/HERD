"""`make seed-manual`'s `held-port` piece (seedtools/manual.py): a booking refused its
wiring, and a draft whose commit a held port refuses.

The invariant: after a run that exits 0, user8's "Trunk soak" booking is ACTIVE and
wired and its fork holds both ends of the sample transit trunk; user5's "Trunk add-on"
booking is ACTIVE and wired, its fork holds only its activation snapshot, and its draft
carries one L1 line whose only path runs over that trunk; and user5's "Trunk failover"
booking is ACTIVE with its wiring refused for a held port and its owner told once. A
run on a stack that holds all of it sends no write (pinned with every piece in
test_seed_manual_story.py); a run that finds any of the three no longer the story's
ends and books what it must, the holder first; a stack the piece cannot use stops the
run with one plain sentence.

The fake stack models port claims only on the trunk between two devices on the sample
patch switch's template (`FakeStack._trunk_ends`), with the activation, the sweep, and
the lazy fork create of RES-FORK-21 and the notification of RES-FORK-23.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from seedtools import manual
from seedtools.manual import (
    TRUNK_HOLD,
    TRUNK_REFUSED,
    TRUNK_SAVE,
    Plan,
    plan_trunk,
    trunk_canvas_refusal,
)

from .seed_fake_stack import FakeStack
from .test_seed_failures import _main, no_waits, small_catalog  # noqa: F401 (fixtures)
from .test_seed_manual_story import T0, _device, _refusal, _row, _rows_of, _run, _writes


@pytest.fixture(scope="module")
def populated() -> FakeStack:
    stack = FakeStack()
    with pytest.MonkeyPatch.context() as patch:
        code, _out, err = _main(stack, patch)
    assert (code, err) == (0, "")
    stack.add_story_population()
    return stack


@pytest.fixture(scope="module")
def storied(populated) -> FakeStack:
    stack = populated.clone()
    with pytest.MonkeyPatch.context() as patch:
        code, out, err = _run(stack, patch)
    assert (code, err) == (0, ""), out
    return stack


HOLD, SAVE, REFUSED = TRUNK_HOLD.key, TRUNK_SAVE.key, TRUNK_REFUSED.key
REFUSED_EVENT = "reservation.wiring_refused"


def _live(stack: FakeStack, booking: manual.TrunkBooking) -> list[dict]:
    rows = _rows_of(stack, booking.owner, booking.purpose)
    return [r for r in rows if r["status"] == "ACTIVE"]


def _one_live(stack: FakeStack, booking: manual.TrunkBooking) -> dict:
    (row,) = _live(stack, booking)
    return row


def _told(stack: FakeStack, reservation: dict) -> list[dict]:
    return [
        n
        for n in stack.notifications
        if n["data"].get("event") == REFUSED_EVENT
        and n["data"]["reservation_id"] == reservation["id"]
    ]


def _trunk_ends(stack: FakeStack) -> set[tuple[str, str]]:
    return {(_device(stack, name)["id"], manual.TRUNK_PORT) for name in manual.TRANSIT_NAMES}


def _owned_topology(stack: FakeStack, booking: manual.TrunkBooking) -> dict:
    uid = stack.users[booking.owner]["id"]
    (found,) = [
        t
        for t in stack.topologies.values()
        if t["name"] == booking.topology and t["created_by"] == uid
    ]
    return found


# -- the pure rules ----------------------------------------------------------------------


def _fits(**unfit: bool) -> dict:
    return {key: (lambda r, k=key: not unfit.get(k, False)) for key in (HOLD, SAVE, REFUSED)}


def _marked() -> dict[str, list[dict]]:
    return {key: [_row(key)] for key in (HOLD, SAVE, REFUSED)}


def test_three_rows_that_are_still_the_story_s_are_all_kept():
    marked = _marked()
    plans = plan_trunk(marked, T0 + timedelta(hours=1), _fits())
    assert {k: (p.reuse, p.release, p.cancel) for k, p in plans.items()} == {
        k: (rows[0], (), ()) for k, rows in marked.items()
    }


@pytest.mark.parametrize("unfit", [SAVE, REFUSED])
def test_an_unfit_row_beside_a_fit_holder_is_released_alone(unfit):
    marked = _marked()
    plans = plan_trunk(marked, T0 + timedelta(hours=1), _fits(**{unfit: True}))
    assert plans[unfit] == Plan(reuse=None, release=(marked[unfit][0],), cancel=())
    for key in {HOLD, SAVE, REFUSED} - {unfit}:
        assert plans[key].reuse is marked[key][0]


def test_an_unfit_holder_ends_all_three_even_the_fit_ones():
    marked = _marked()
    plans = plan_trunk(marked, T0 + timedelta(hours=1), _fits(hold=True))
    assert {k: p for k, p in plans.items()} == {
        k: Plan(reuse=None, release=(rows[0],), cancel=()) for k, rows in marked.items()
    }


def test_no_holder_at_all_ends_the_other_two():
    marked = {**_marked(), HOLD: []}
    plans = plan_trunk(marked, T0 + timedelta(hours=1), _fits())
    assert plans[HOLD] == Plan(reuse=None, release=(), cancel=())
    for key in (SAVE, REFUSED):
        assert plans[key] == Plan(reuse=None, release=(marked[key][0],), cancel=())


def test_the_fit_check_is_asked_only_of_a_row_the_week_rule_keeps():
    asked = []
    near_end = _row("n", days=1)
    marked = {**_marked(), SAVE: [near_end]}
    fits = {k: (lambda r, k=k: asked.append(k) or True) for k in (HOLD, SAVE, REFUSED)}
    plans = plan_trunk(marked, T0 + timedelta(hours=12), fits)
    assert sorted(asked) == [HOLD, REFUSED]
    assert plans[SAVE] == Plan(reuse=None, release=(near_end,), cancel=())


def _node(i: int, device: str, mark: str = manual.TOPOLOGY_MARK) -> dict:
    return {"id": f"{mark}n{i}", "data": {"device": {"id": device}}}


def _edge(layer: str = "L1") -> dict:
    return {
        "id": "e",
        "source": f"{manual.TOPOLOGY_MARK}n0",
        "target": f"{manual.TOPOLOGY_MARK}n1",
        "data": {"layer": layer},
    }


@pytest.mark.parametrize(
    ("booking", "canvas", "why"),
    [
        (TRUNK_REFUSED, {"nodes": [_node(0, "a"), _node(1, "b")], "edges": [_edge()]}, ""),
        (TRUNK_SAVE, {"nodes": [_node(0, "a"), _node(1, "b")], "edges": []}, ""),
        (
            TRUNK_REFUSED,
            {"nodes": [_node(0, "a", mark=""), _node(1, "b", mark="")], "edges": []},
            "is not the story's (no node of it carries the story's mark)",
        ),
        (
            TRUNK_REFUSED,
            {"nodes": [_node(0, "a"), _node(1, "c")], "edges": [_edge()]},
            "does not name exactly the story's two hosts",
        ),
        (
            TRUNK_REFUSED,
            {"nodes": [_node(0, "a"), _node(1, "b")], "edges": []},
            "does not have the story's lines",
        ),
        (
            TRUNK_REFUSED,
            {"nodes": [_node(0, "a"), _node(1, "b")], "edges": [_edge("L2")]},
            "does not have the story's lines",
        ),
        (
            TRUNK_SAVE,
            {"nodes": [_node(0, "a"), _node(1, "b")], "edges": [_edge()]},
            "does not have the story's lines",
        ),
    ],
    ids=[
        "linked, the story's",
        "unlinked, the story's",
        "unmarked",
        "another host",
        "line missing",
        "an L2 line",
        "a line on the unlinked one",
    ],
)
def test_a_found_trunk_topology_must_be_the_story_s(booking, canvas, why):
    assert trunk_canvas_refusal(canvas, booking, ["a", "b"]) == why


# -- the piece over the fake stack -------------------------------------------------------


def test_a_fresh_run_cables_the_transit_gear_in_pairs_over_one_trunk(storied):
    t1, t2 = (_device(storied, name) for name in manual.TRANSIT_NAMES)
    hosts = [_device(storied, name) for name in manual.HOST_NAMES]
    (patch,) = [t for t in storied.templates.values() if t["name"] == manual.PATCH_TEMPLATE_NAME]
    assert {t1["template_id"], t2["template_id"]} == {patch["id"]}
    assert not any((d.get("field_data") or {}).get(manual.FAIL_KNOB) for d in (t1, t2))
    ours = {d["id"] for d in (t1, t2, *hosts)}
    cables = {
        frozenset({(c["device_a_id"], c["port_a"]), (c["device_b_id"], c["port_b"])})
        for c in storied.connections
        if {c["device_a_id"], c["device_b_id"]} & ours
    }
    expected = {frozenset(_trunk_ends(storied))}
    for k in range(3):
        expected.add(frozenset({(hosts[2 * k]["id"], "eth1"), (t1["id"], f"0/0/{k + 1}")}))
        expected.add(frozenset({(hosts[2 * k + 1]["id"], "eth1"), (t2["id"], f"0/0/{k + 1}")}))
    assert cables == expected
    assert ours <= set(storied.device_groups["Lab Bravo"]["devices"])


def test_a_fresh_run_gives_each_booker_its_marked_topology(storied):
    for booking in manual.TRUNK_BOOKINGS:
        topology = _owned_topology(storied, booking)
        hosts = [_device(storied, manual.HOST_NAMES[i])["id"] for i in booking.hosts]
        assert trunk_canvas_refusal(topology["canvas_data"], booking, hosts) == "", booking.key


def test_a_fresh_run_holds_the_trunk_wires_the_add_on_and_refuses_the_failover(storied):
    hold, save, refused = (_one_live(storied, b) for b in manual.TRUNK_BOOKINGS)
    assert hold["user_id"] == storied.users["user8"]["id"]
    assert save["user_id"] == refused["user_id"] == storied.users["user5"]["id"]
    # Nothing of the piece reaches user2, whose bell and list are in figures.
    ours = {hold["id"], save["id"], refused["id"]}
    user2 = storied.users["user2"]["id"]
    assert not [
        n
        for n in storied.notifications
        if n["user_id"] == user2 and n["data"]["reservation_id"] in ours
    ]
    assert not [
        r for r in storied.reservations.values() if r["id"] in ours and r["user_id"] == user2
    ]
    assert (hold["wiring_refusal"], save["wiring_refusal"]) == (None, None)
    held = storied.forks[hold["id"]]["versions"][-1]["canvas_data"]
    assert storied._trunk_ends(held) == _trunk_ends(storied)
    assert refused["id"] not in storied.forks
    assert refused["wiring_refusal"]["reason"] == "port_claimed"
    assert [n["user_id"] for n in _told(storied, refused)] == [refused["user_id"]]
    assert _told(storied, hold) == _told(storied, save) == []
    fork = storied.forks[save["id"]]
    assert len(fork["versions"]) == 1
    assert fork["versions"][0]["canvas_data"]["edges"] == []
    assert [(e["id"], e["data"]["layer"]) for e in fork["draft"]["edges"]] == [
        (manual.TRUNK_LINK_ID, "L1")
    ]
    # The draft's line needs the very ports the holder's fork holds: its commit is refused.
    assert storied._trunk_ends(fork["draft"]) == _trunk_ends(storied)


def test_a_run_near_the_end_of_the_week_books_all_three_again_holder_first(storied, monkeypatch):
    stack = storied.clone()
    old = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    later = T0 + timedelta(days=6, hours=12)
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=later, only=("held-port",))
    assert (code, err) == (0, ""), out
    assert {k: r["status"] for k, r in old.items()} == dict.fromkeys(old, "COMPLETED")
    new = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    assert [manual.parse_time(r["start_time"]) for r in new.values()] == [later] * 3
    assert [r["id"] for r in sorted(new.values(), key=lambda r: r["id"])] == [
        new[HOLD]["id"],
        new[SAVE]["id"],
        new[REFUSED]["id"],
    ]
    assert new[REFUSED]["wiring_refusal"]["reason"] == "port_claimed"
    assert len(_told(stack, new[REFUSED])) == 1
    releases = [w for w in _writes(stack) if w[0] == "PUT" and w[1].endswith("/release")]
    assert [w[1].split("/")[2] for w in releases] == [
        old[REFUSED]["id"],
        old[SAVE]["id"],
        old[HOLD]["id"],
    ]


def test_a_holder_that_ended_books_all_three_again(storied, monkeypatch):
    stack = storied.clone()
    old = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    old[HOLD]["status"] = "COMPLETED"
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert (code, err) == (0, ""), out
    assert old[SAVE]["status"] == old[REFUSED]["status"] == "COMPLETED"
    new = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    assert not {r["id"] for r in new.values()} & {r["id"] for r in old.values()}
    assert new[REFUSED]["wiring_refusal"]["reason"] == "port_claimed"


def test_an_add_on_whose_draft_was_committed_is_booked_again_alone(storied, monkeypatch):
    stack = storied.clone()
    old = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    fork = stack.forks[old[SAVE]["id"]]
    fork["versions"].append(dict(fork["versions"][-1], id=stack.new_id(), version_number=2))
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert (code, err) == (0, ""), out
    assert old[SAVE]["status"] == "COMPLETED"
    assert _one_live(stack, TRUNK_HOLD) is old[HOLD]
    assert _one_live(stack, TRUNK_REFUSED) is old[REFUSED]
    new_save = _one_live(stack, TRUNK_SAVE)
    assert new_save is not old[SAVE]
    assert [e["id"] for e in stack.forks[new_save["id"]]["draft"]["edges"]] == [
        manual.TRUNK_LINK_ID
    ]


def test_a_failover_whose_notification_was_deleted_is_booked_again(storied, monkeypatch):
    stack = storied.clone()
    refused = _one_live(stack, TRUNK_REFUSED)
    stack.notifications = [n for n in stack.notifications if n not in _told(stack, refused)]
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert (code, err) == (0, ""), out
    assert refused["status"] == "COMPLETED"
    again = _one_live(stack, TRUNK_REFUSED)
    assert len(_told(stack, again)) == 1


def test_a_transit_switch_with_the_failure_knob_set_is_refused_and_left(storied, monkeypatch):
    stack = storied.clone()
    switch = _device(stack, manual.TRANSIT_NAMES[1])
    switch["field_data"] = {**switch["field_data"], manual.FAIL_KNOB: manual.FAIL_ACTIONS}
    before = dict(switch)
    assert _refusal(stack, monkeypatch, only=("held-port",)) == (
        "the device 'Manual sample transit switch 2' has mock_fail_actions set, so it would "
        "refuse the holder's cross-connects; seed-manual changes no device, so clear it or "
        "remove the device and run again"
    )
    assert _device(stack, manual.TRANSIT_NAMES[1]) == before


def test_the_piece_needs_the_sample_patch_template(populated, monkeypatch):
    stack = populated.clone()
    assert _refusal(stack, monkeypatch, only=("held-port",)) == (
        "the stack has no template 'Manual sample patch switch'; run the sample-gear piece first"
    )
    assert _writes(stack) == []


def test_a_trunk_topology_that_is_not_the_story_s_is_refused_before_any_booking(
    storied, monkeypatch
):
    stack = storied.clone()
    topology = _owned_topology(stack, TRUNK_REFUSED)
    topology["canvas_data"] = {**topology["canvas_data"], "edges": []}
    stack.requests.clear()
    assert _refusal(stack, monkeypatch, only=("held-port",)) == (
        "user5's topology 'Trunk failover' does not have the story's lines; seed-manual books "
        "only a topology it made, so rename or delete that topology and run again"
    )
    assert [w for w in _writes(stack) if w[1].startswith("/reservations")] == []


def test_a_failover_that_is_wired_after_all_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    _one_live(stack, TRUNK_REFUSED)["status"] = "COMPLETED"
    monkeypatch.setattr(stack, "_held_by_others", lambda rid: set())
    message = _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.startswith("reservation ") and message.endswith(
        "('Failover rehearsal over the transit trunk') shows no wiring refusal after 30 s; "
        "the holder's fork should hold the trunk (see the reservations service's log)"
    )


def test_a_refusal_nobody_is_told_of_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    _one_live(stack, TRUNK_REFUSED)["status"] = "COMPLETED"
    monkeypatch.setattr(stack, "_notify", lambda *args, **kwargs: None)
    message = _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.startswith("user5 has no Wiring not set up notification of reservation ")
    assert message.endswith(
        "after 30 s (see the notifications service's log, and the owner's notification settings)"
    )


def test_a_holder_refused_its_wiring_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    for booking in manual.TRUNK_BOOKINGS:
        _one_live(stack, booking)["status"] = "COMPLETED"
    # Someone else's live fork already holds the trunk.
    intruder = dict(_one_live(storied, TRUNK_HOLD), id=stack.new_id(), purpose="Someone else's")
    stack.reservations[intruder["id"]] = intruder
    stack.forks[intruder["id"]] = storied.forks[_one_live(storied, TRUNK_HOLD)["id"]]
    message = _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.endswith(
        "('Line-rate soak across the transit trunk') was refused its wiring; another booking "
        "holds a port of the sample trunk, so end it and run again"
    )
    assert intruder["status"] == "ACTIVE"
