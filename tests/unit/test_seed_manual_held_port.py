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
run with one plain sentence. The story runs on a live demo, so every honest change a
person or the sweep can make to the three bookings between runs is enumerated
(`CHANGES`): the next run must leave the story whole, and the run after it must send no
write.

The fake stack models port claims only on the trunk between two devices on the sample
patch switch's template (`FakeStack._trunk_ends`, a `shared` cable never claimed), with
the activation, the sweep, and the lazy fork create of RES-FORK-21 and the notification
of RES-FORK-23; `FakeStack.refusal_reason` stands in for a refusal of another kind.
"""

from __future__ import annotations

import copy
from datetime import timedelta

import httpx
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


def test_a_failover_that_is_wired_after_all_stops_the_run_and_the_next_run_heals(
    storied, monkeypatch
):
    stack = storied.clone()
    _one_live(stack, TRUNK_REFUSED)["status"] = "COMPLETED"
    with monkeypatch.context() as patch:
        patch.setattr(stack, "_held_by_others", lambda rid: set())
        message = _refusal(stack, patch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.startswith("reservation ") and message.endswith(
        "('Failover rehearsal over the transit trunk') shows no wiring refusal after 120 s, "
        "so nothing holds the sample trunk's ports though user8's 'Line-rate soak across "
        "the transit trunk' booking is wired; the next run books all three held-port "
        "bookings again, and if it stops here too, see the cabling service's log"
    )
    # The wired failover the stop left makes the next run end and book all three.
    old = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=2), only=("held-port",))
    assert (code, err) == (0, ""), out
    assert {k: r["status"] for k, r in old.items()} == dict.fromkeys(old, "COMPLETED")
    _assert_whole(stack)


def test_a_refusal_nobody_is_told_of_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    _one_live(stack, TRUNK_REFUSED)["status"] = "COMPLETED"
    monkeypatch.setattr(stack, "_notify", lambda *args, **kwargs: None)
    message = _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.startswith("user5 has no Wiring not set up notification of reservation ")
    assert message.endswith(
        "after 120 s (see the notifications service's log, and the owner's notification settings)"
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


# -- every honest change between runs: the next run heals, the run after writes nothing --


def _assert_whole(stack: FakeStack) -> None:
    """The story's invariant (the module docstring), on the fake stack."""
    hold, save, refused = (_one_live(stack, b) for b in manual.TRUNK_BOOKINGS)
    assert (hold["wiring_refusal"], save["wiring_refusal"]) == (None, None)
    held = stack.forks[hold["id"]]["versions"]
    assert len(held) == 1
    assert stack._trunk_ends(held[0]["canvas_data"]) == _trunk_ends(stack)
    fork = stack.forks[save["id"]]
    assert len(fork["versions"]) == 1
    hosts = {_device(stack, manual.HOST_NAMES[i])["id"] for i in TRUNK_SAVE.hosts}
    assert set(manual.canvas_device_ids(fork["draft"])) == hosts
    assert [(e["id"], e["data"]["layer"]) for e in fork["draft"]["edges"]] == [
        (manual.TRUNK_LINK_ID, "L1")
    ]
    assert stack._trunk_ends(fork["draft"]) == _trunk_ends(stack)
    assert refused["wiring_refusal"]["reason"] == "port_claimed"
    assert refused["id"] not in stack.forks
    assert [n["user_id"] for n in _told(stack, refused)] == [refused["user_id"]]


def _sweep(stack: FakeStack) -> None:
    """The reservations sweep between runs: it retries the fork create of every ACTIVE
    booking refused its wiring, which wires it once nothing holds its ports."""
    for r in list(stack.reservations.values()):
        if r["status"] == "ACTIVE" and r.get("wiring_refusal") is not None:
            stack._activate_fork(r)


def _commit(stack: FakeStack, row: dict, canvas: dict) -> None:
    """A commit the stack accepted: a new fork version holding `canvas`."""
    fork = stack.forks[row["id"]]
    number = len(fork["versions"]) + 1
    fork["versions"].append(
        dict(fork["versions"][-1], id=stack.new_id(), version_number=number, canvas_data=canvas)
    )


def _end(row: dict, status: str) -> None:
    row["status"] = status
    if status == "COMPLETED":
        row["end_time"] = (T0 + timedelta(minutes=30)).isoformat()


def _holder_live_edited(stack, old, sweep: bool) -> None:
    canvas = stack.forks[old[HOLD]["id"]]["versions"][-1]["canvas_data"]
    _commit(stack, old[HOLD], {**canvas, "edges": []})
    if sweep:
        _sweep(stack)


def _holder_draft_edited(stack, old) -> None:
    stack.forks[old[HOLD]["id"]]["draft"] = {"nodes": [], "edges": []}


def _holder_refused(stack, old) -> None:
    # The failover took the trunk while the holder had no fork, then the holder was
    # retried: the trunk changed hands.
    del stack.forks[old[HOLD]["id"]]
    stack._activate_fork(old[REFUSED])
    stack._activate_fork(old[HOLD])


def _add_on_committed(stack, old) -> None:
    _commit(stack, old[SAVE], copy.deepcopy(stack.forks[old[SAVE]["id"]]["draft"]))


def _add_on_draft_lost_a_host(stack, old) -> None:
    draft = stack.forks[old[SAVE]["id"]]["draft"]
    draft["nodes"] = draft["nodes"][:1]
    draft["edges"] = []


def _add_on_line_deleted(stack, old) -> None:
    stack.forks[old[SAVE]["id"]]["draft"]["edges"] = []


def _refused_for(reason: str):
    def change(stack, old, key) -> None:
        old[key]["wiring_refusal"] = dict(old[key].get("wiring_refusal") or {}, reason=reason)

    return change


def _failover_wired(stack, old) -> None:
    # Wired while the holder still holds the trunk: no product path leads here, which
    # is the point: whatever the cause, a wired failover heals.
    real = stack._held_by_others
    stack._held_by_others = lambda rid: set()
    stack._activate_fork(old[REFUSED])
    stack._held_by_others = real


def _failover_not_told(stack, old) -> None:
    stack.notifications = [n for n in stack.notifications if n not in _told(stack, old[REFUSED])]


ALL = {HOLD, SAVE, REFUSED}
# (what changed between runs, the change, the bookings the next run books again)
CHANGES = [
    (
        "holder live-edited to free the trunk, then swept",
        lambda s, o: _holder_live_edited(s, o, True),
        ALL,
    ),
    ("holder live-edited, not yet swept", lambda s, o: _holder_live_edited(s, o, False), ALL),
    ("holder's draft edited, not committed", _holder_draft_edited, set()),
    (
        "holder released or expired, then swept",
        lambda s, o: (_end(o[HOLD], "COMPLETED"), _sweep(s)),
        ALL,
    ),
    ("holder cancelled, then swept", lambda s, o: (_end(o[HOLD], "CANCELLED"), _sweep(s)), ALL),
    ("holder refused, the failover holding the trunk", _holder_refused, ALL),
    ("add-on's draft line committed", _add_on_committed, {SAVE}),
    ("add-on's draft lost a host", _add_on_draft_lost_a_host, set()),
    ("add-on's draft line deleted", _add_on_line_deleted, set()),
    ("add-on released or expired", lambda s, o: _end(o[SAVE], "COMPLETED"), {SAVE}),
    ("add-on cancelled", lambda s, o: _end(o[SAVE], "CANCELLED"), {SAVE}),
    ("add-on refused", lambda s, o: _refused_for("other")(s, o, SAVE), {SAVE}),
    ("failover wired", _failover_wired, ALL),
    (
        "failover refused for another reason",
        lambda s, o: _refused_for("other")(s, o, REFUSED),
        {REFUSED},
    ),
    ("failover's notification deleted", _failover_not_told, {REFUSED}),
    ("failover released or expired", lambda s, o: _end(o[REFUSED], "COMPLETED"), {REFUSED}),
    ("failover cancelled", lambda s, o: _end(o[REFUSED], "CANCELLED"), {REFUSED}),
]


@pytest.mark.parametrize(
    ("change", "rebooked"), [(c, r) for _, c, r in CHANGES], ids=[i for i, _, _ in CHANGES]
)
def test_after_any_honest_change_the_next_run_heals_and_the_one_after_writes_nothing(
    storied, monkeypatch, change, rebooked
):
    stack = storied.clone()
    old = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    change(stack, old)
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert (code, err) == (0, ""), out
    _assert_whole(stack)
    new = {b.key: _one_live(stack, b) for b in manual.TRUNK_BOOKINGS}
    assert {k for k in new if new[k]["id"] != old[k]["id"]} == rebooked
    for key in rebooked:
        assert old[key]["status"] in manual.ENDED
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=2), only=("held-port",))
    assert (code, err) == (0, ""), out
    assert _writes(stack) == []
    _assert_whole(stack)


def test_a_fresh_failover_refused_for_another_reason_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    _end(_one_live(stack, TRUNK_REFUSED), "COMPLETED")
    stack.refusal_reason = "other"
    message = _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",))
    assert message.startswith("reservation ") and message.endswith(
        "'s wiring was refused for 'other', not for a port another booking holds; see the "
        "reservations service's log (the next run books it again)"
    )


def test_a_shared_trunk_is_refused_before_any_write(storied, monkeypatch):
    # No product path shares it (TOPO-SHARE-3 refuses a Layer 1 channel); a shared
    # trunk would hold no claim, so the failover would be wired and the story lost.
    stack = storied.clone()
    t1, t2 = (_device(stack, name)["id"] for name in manual.TRANSIT_NAMES)
    (trunk,) = [
        c
        for c in stack.connections
        if {c["device_a_id"], c["device_b_id"]} == {t1, t2}
        and c["port_a"] == c["port_b"] == manual.TRUNK_PORT
    ]
    trunk["sharing"] = "shared"
    stack.requests.clear()
    assert _refusal(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("held-port",)) == (
        "the sample trunk 0/0/8 between 'Manual sample transit switch 1' and 'Manual sample "
        "transit switch 2' is shared, so no booking can hold its ports and the failover "
        "booking would be wired; seed-manual changes no sharing, so make that cable "
        "exclusive on the Connections page and run again"
    )
    assert _writes(stack) == []
    assert trunk["sharing"] == "shared"
    # Made exclusive again, the next run finds the story whole and writes nothing.
    trunk["sharing"] = "exclusive"
    stack.requests.clear()
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=2), only=("held-port",))
    assert (code, err, _writes(stack)) == (0, "", []), out


def test_an_ended_trunk_booking_leaves_purpose_review(storied, monkeypatch):
    # purpose-queue dismisses the suggestion of every ended row a marker names, the
    # held-port piece's three included (`_story_marked_rows`).
    stack = storied.clone()
    rows = [_one_live(stack, b) for b in manual.TRUNK_BOOKINGS]
    for row in rows:
        _end(row, "COMPLETED")
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("purpose-queue",))
    assert (code, err) == (0, ""), out
    assert all(r["purpose_suggestion_dismissed_at"] for r in rows)


def test_with_classification_off_an_ended_trunk_booking_stops_no_run(storied, monkeypatch):
    # No suggestion ever comes on such a stack, so nothing waits in Purpose Review and
    # there is nothing to dismiss; a stop here would skip every later piece.
    stack = storied.clone()
    stack.classification_enabled = False
    rows = [_one_live(stack, b) for b in manual.TRUNK_BOOKINGS]
    for row in rows:
        _end(row, "COMPLETED")
    code, out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("purpose-queue",))
    assert (code, err) == (0, ""), out
    assert "0 other suggestion(s) of the story dismissed" in out
    assert not any(r["purpose_suggestion_dismissed_at"] for r in rows)


def test_another_503_from_the_classifier_still_stops_the_run(storied, monkeypatch):
    stack = storied.clone()
    (row,) = [_one_live(stack, TRUNK_HOLD)]
    _end(row, "COMPLETED")

    def unavailable(request):
        if request.method == "POST" and request.url.path.endswith(f"/{row['id']}/classify"):
            return httpx.Response(503, json={"detail": "Service unavailable"})
        return None

    stack.on_request = unavailable
    code, _out, err = _run(stack, monkeypatch, at=T0 + timedelta(hours=1), only=("purpose-queue",))
    assert code == 1
    assert f"POST /api/reservations/admin/purpose-review/{row['id']}/classify answered 503" in err
