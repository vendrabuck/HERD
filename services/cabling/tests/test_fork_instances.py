"""Every instance a live reservation holds is drawn in its fork exactly once, in each canvas
the fork stores, and nothing the reservation does not hold is (TOPO-INST-1 to TOPO-INST-4).

The placement is judged on `canvas_with_instances` alone; the rest goes through the real
routes on SQLite. What two writers at the same moment leave is
`test_fork_instances_live_pg.py`.
"""

import copy
import itertools
import uuid

import pytest
from app.models.fork import ForkVersion, ReservationFork
from app.models.topology import Topology
from app.services.fork_instances import INSTANCES_NOT_DRAWN_DETAIL, canvas_with_instances
from sqlalchemy import select, update

from tests.test_fork_versions import (  # noqa: F401
    TestSessionLocal,
    _hdr,
    _internal_token,
    _make_physical,
    _make_topology_with_version,
    client,
    setup_db,
)

VM = {"topology_type": "CLOUD", "connection_type": "Hypervisor", "template_name": "small vm"}


def _node(device_id, node_id: str, x: float = 0, y: float = 0, **device) -> dict:
    return {
        "id": node_id,
        "type": "deviceNode",
        "position": {"x": x, "y": y},
        "data": {"device": {"id": str(device_id), "name": node_id, **device}},
    }


def _drawn(canvas: dict | None) -> list[str]:
    return sorted(n["data"]["device"]["id"] for n in (canvas or {}).get("nodes", []) if "data" in n)


def _boxes(nodes: list[dict]) -> list[tuple[float, float, float, float]]:
    """Each node's box as a browser draws it: 157 high, and as wide as its name, which takes
    about 7.5 a character."""
    return [
        (
            n["position"]["x"],
            n["position"]["y"],
            (n.get("measured") or {}).get("width")
            or max(140, 30 + 8 * len(n["data"]["device"].get("name") or "")),
            157,
        )
        for n in nodes
    ]


def _overlapping(nodes: list[dict]) -> list[tuple]:
    return [
        (a, b)
        for a, b in itertools.combinations(_boxes(nodes), 2)
        if a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]
    ]


def _held(count: int, name: str = "vm") -> dict[uuid.UUID, dict]:
    return {uuid.uuid4(): {"name": f"{name}-{i:02}", **VM} for i in range(count)}


# --- where the nodes go ---

LONG = "a-machine-with-a-very-long-name-that-somebody-chose-" * 3
DRAWINGS = {
    "nothing drawn": [],
    "one device": [_node(uuid.uuid4(), "a", 300, 200)],
    "left of and above the origin": [
        _node(uuid.uuid4(), "a", -900, -700),
        _node(uuid.uuid4(), "b", -400, 900),
    ],
    "a device with a long name": [_node(uuid.uuid4(), LONG, 10, 10)],
    "a device measured wide": [{**_node(uuid.uuid4(), "a", 0, 0), "measured": {"width": 900}}],
    "a grid of forty": [
        _node(uuid.uuid4(), f"d{i}", (i % 8) * 200, (i // 8) * 180) for i in range(40)
    ],
    "no place stored": [{k: v for k, v in _node(uuid.uuid4(), "a").items() if k != "position"}],
}


@pytest.mark.parametrize("count", [1, 2, 5, 6, 50])
@pytest.mark.parametrize("name", ["vm", LONG])
@pytest.mark.parametrize("drawing", DRAWINGS)
def test_no_instance_lies_on_another_or_on_the_drawing(drawing, name, count):
    before = {
        "nodes": copy.deepcopy(DRAWINGS[drawing]),
        "edges": [{"id": "e"}],
        "viewport": {"x": 1},
    }
    held = _held(count, name)
    after = canvas_with_instances(copy.deepcopy(before), held)

    made = after["nodes"][len(before["nodes"]) :]
    assert after["nodes"][: len(before["nodes"])] == before["nodes"]
    assert (after["edges"], after["viewport"]) == (before["edges"], before["viewport"])
    assert _drawn({"nodes": made}) == sorted(map(str, held))
    placed = [{"position": {"x": 0, "y": 0}, **n} for n in after["nodes"]]
    old = _overlapping(placed[: len(before["nodes"])])
    assert _overlapping(placed) == old


def test_the_instances_stand_in_rows_of_five_in_the_order_of_their_names():
    held = {uuid.uuid4(): {"name": f"vm-{i:02}"} for i in reversed(range(7))}
    nodes = canvas_with_instances(None, held)["nodes"]
    assert [n["data"]["device"]["name"] for n in nodes] == [f"vm-{i:02}" for i in range(7)]
    rows = [n["position"]["y"] for n in nodes]
    assert rows == [rows[0]] * 5 + [rows[5]] * 2 and rows[5] > rows[0]
    assert nodes[5]["position"]["x"] == nodes[0]["position"]["x"]
    assert canvas_with_instances(None, held) == canvas_with_instances(None, held)


def test_a_node_too_far_out_to_be_seen_takes_no_instance_with_it():
    far = [_node(uuid.uuid4(), "far", 1e300, 5), _node(uuid.uuid4(), "near", 100, 50)]
    (made,) = canvas_with_instances({"nodes": far, "edges": []}, _held(1))["nodes"][2:]
    assert made["position"]["y"] == 50 and 260 <= made["position"]["x"] <= 1000


@pytest.mark.parametrize(
    "position", [None, "there", {"x": "1", "y": 2}, {"x": True, "y": 1}, {"x": 9}]
)
def test_a_place_the_editor_cannot_read_is_the_origin(position):
    odd = {**_node(uuid.uuid4(), "odd"), "position": position}
    (made,) = canvas_with_instances({"nodes": [odd], "edges": []}, _held(1))["nodes"][1:]
    assert made["position"]["y"] == 0 and 160 < made["position"]["x"] < 400


def test_a_node_id_that_is_taken_is_not_used_again():
    held = _held(1)
    (device_id,) = held
    taken = _node(uuid.uuid4(), f"instance-{device_id}")
    nodes = canvas_with_instances({"nodes": [taken], "edges": []}, held)["nodes"]
    assert len({n["id"] for n in nodes}) == 2


# --- exactly once ---


def test_a_canvas_with_nothing_to_add_is_answered_itself():
    held = _held(1)
    (device_id,) = held
    canvas = {"nodes": [_node(device_id, "mine", 7, 7)], "edges": []}
    assert canvas_with_instances(canvas, held) is canvas
    assert canvas_with_instances(canvas, {}) is canvas
    assert canvas_with_instances(None, {}) is None


def test_a_drawn_instance_is_known_however_its_id_is_spelled():
    held = _held(1)
    (device_id,) = held
    canvas = {"nodes": [_node(str(device_id).upper(), "mine")], "edges": []}
    assert canvas_with_instances(canvas, held) is canvas


def test_a_network_element_that_names_the_device_does_not_draw_it():
    held = _held(1)
    (device_id,) = held
    element = {**_node(device_id, "net"), "type": "networkElementNode"}
    assert len(canvas_with_instances({"nodes": [element], "edges": []}, held)["nodes"]) == 2


def test_a_second_node_of_an_instance_goes_and_its_lines_go_to_the_first():
    held = _held(1)
    (vm,) = held
    other = uuid.uuid4()
    canvas = {
        "nodes": [_node(vm, "first", 5, 5), _node(other, "o"), _node(vm, "second")],
        "edges": [
            {"id": "e0", "source": "first", "target": "o"},
            {"id": "e1", "source": "o", "target": "second", "data": {"target_port_name": "p"}},
        ],
    }
    after = canvas_with_instances(canvas, held)
    assert [n["id"] for n in after["nodes"]] == ["first", "o"]
    assert after["edges"] == [
        {"id": "e0", "source": "first", "target": "o"},
        {"id": "e1", "source": "o", "target": "first", "data": {"target_port_name": "p"}},
    ]


def test_a_second_node_of_any_other_device_stays():
    other = uuid.uuid4()
    canvas = {"nodes": [_node(other, "a"), _node(other, "b")], "edges": []}
    assert len(canvas_with_instances(canvas, _held(1))["nodes"]) == 3


def test_an_instance_that_was_given_up_goes_with_its_lines():
    gone, other = uuid.uuid4(), uuid.uuid4()
    canvas = {
        "nodes": [_node(gone, "g"), _node(other, "a"), _node(uuid.uuid4(), "b")],
        "edges": [
            {"id": "e0", "source": "g", "target": "a"},
            {"id": "e1", "source": "a", "target": "b"},
        ],
    }
    after = canvas_with_instances(canvas, {}, {gone})
    assert [n["id"] for n in after["nodes"]] == ["a", "b"]
    assert [e["id"] for e in after["edges"]] == ["e1"]


@pytest.mark.parametrize("stored", [{}, {"name": None}, {"name": ""}])
def test_a_node_sent_without_a_name_gets_the_devices(stored):
    held = _held(1)
    ((device_id, device),) = held.items()
    node = {
        "id": "n",
        "position": {"x": 3, "y": 4},
        "data": {"device": {"id": str(device_id), **stored}},
    }
    (after,) = canvas_with_instances({"nodes": [node], "edges": []}, held)["nodes"]
    assert after == {**node, "data": {"device": {"id": str(device_id), **device}}}


# --- through the routes ---


class Booking:
    """A reservation with one physical device, and two instances nobody drew."""

    def __init__(self, client):  # noqa: F811
        self.client, self.rid = client, uuid.uuid4()
        self.physical, self.stranger = uuid.uuid4(), uuid.uuid4()
        self.vms = [uuid.uuid4(), uuid.uuid4()]
        self.topology: uuid.UUID | None = None
        self.number = 1

    async def from_topology(self, canvas: dict):
        self.topology, _ = await _make_topology_with_version(canvas)
        return self

    def members(self, vms) -> list[str]:
        return [str(self.physical), *map(str, vms)]

    async def create(self, vms=None, instances=None, number=None):
        vms = self.vms if vms is None else vms
        named = [{"id": str(d), "name": f"vm {d}", **VM} for d in vms]
        body = {
            "reservation_id": str(self.rid),
            "parent_topology_id": str(self.topology) if self.topology else None,
            "member_device_ids": self.members(vms),
            "device_set_number": self.number if number is None else number,
            "instances": named if instances is None else instances,
        }
        return await self.client.post("/internal/forks", json=body, headers=_hdr())

    async def created(self, **kwargs):
        answer = await self.create(**kwargs)
        assert answer.status_code == 201, answer.text
        return self

    async def put(self, canvas: dict):
        path = f"/internal/forks/{self.rid}/canvas"
        return await self.client.put(path, json={"canvas_data": canvas}, headers=_hdr())

    async def save(self, canvas: dict, vms=None):
        body = {
            "canvas_data": canvas,
            "member_device_ids": self.members(self.vms if vms is None else vms),
            "device_set_number": self.number,
        }
        path = f"/internal/forks/{self.rid}/save"
        return await self.client.post(path, json=body, headers=_hdr())

    async def restore(self, number: int):
        version = (await self.versions())[number - 1]
        path = f"/internal/forks/{self.rid}/versions/{version.id}/restore"
        return await self.client.post(path, headers=_hdr())

    async def prune(self, *devices: uuid.UUID):
        self.number += 1
        body = {"device_ids": [str(d) for d in devices], "device_set_number": self.number}
        path = f"/internal/forks/{self.rid}/prune-devices"
        return await self.client.post(path, json=body, headers=_hdr())

    async def archive(self):
        return await self.client.post(f"/internal/forks/{self.rid}/archive", headers=_hdr())

    async def answered(self) -> dict | None:
        answer = await self.client.get(f"/internal/forks/{self.rid}", headers=_hdr())
        return answer.json()["canvas_data"]

    async def row(self) -> ReservationFork:
        async with TestSessionLocal() as db:
            return await db.scalar(
                select(ReservationFork).where(ReservationFork.reservation_id == self.rid)
            )

    async def versions(self) -> list[ForkVersion]:
        async with TestSessionLocal() as db:
            rows = await db.scalars(
                select(ForkVersion)
                .join(ReservationFork, ReservationFork.id == ForkVersion.fork_id)
                .where(ReservationFork.reservation_id == self.rid)
                .order_by(ForkVersion.version_number)
            )
            return list(rows)

    def ids(self, *devices) -> list[str]:
        return sorted(map(str, devices))


def _sentence(vms) -> dict[str, str]:
    return {str(d): f"vm {d}" for d in vms}


PARENTS = {
    "no topology": None,
    "an empty drawing": {"nodes": [], "edges": []},
    "a physical device": "physical",
}


async def _booked(client, parent: str) -> tuple[Booking, list[uuid.UUID]]:  # noqa: F811
    booking = Booking(client)
    drawn = [booking.physical] if PARENTS[parent] == "physical" else []
    if PARENTS[parent] is not None:
        nodes = [_node(d, "theirs", 400, 300) for d in drawn]
        await booking.from_topology({"nodes": nodes, "edges": []})
    return booking, drawn


@pytest.mark.parametrize("parent", PARENTS)
async def test_a_new_fork_draws_each_instance_once_and_its_first_version_too(client, parent):  # noqa: F811
    booking, drawn = await _booked(client, parent)
    await booking.created()
    fork, (version,) = await booking.row(), await booking.versions()
    for canvas in (fork.canvas_data, version.canvas_data, await booking.answered()):
        assert _drawn(canvas) == booking.ids(*drawn, *booking.vms)
        names = {n["data"]["device"]["id"]: n["data"]["device"]["name"] for n in canvas["nodes"]}
        assert _sentence(booking.vms).items() <= names.items()
        if drawn:
            assert canvas["nodes"][0]["position"] == {"x": 400, "y": 300}
    for _ in range(2):
        await booking.created()
    assert (await booking.row()).canvas_data == fork.canvas_data
    assert len(await booking.versions()) == 1


@pytest.mark.parametrize("parent", PARENTS)
async def test_the_parent_topology_is_never_written(client, parent):  # noqa: F811
    booking, _ = await _booked(client, parent)
    if booking.topology is None:
        return
    async with TestSessionLocal() as db:
        before = copy.deepcopy((await db.get(Topology, booking.topology)).canvas_data)
    await booking.created()
    await booking.save({"nodes": [], "edges": []})
    async with TestSessionLocal() as db:
        assert (await db.get(Topology, booking.topology)).canvas_data == before


async def test_a_physical_device_nobody_drew_is_not_drawn(client):  # noqa: F811
    booking = await Booking(client).from_topology({"nodes": [], "edges": []})
    await booking.created()
    assert str(booking.physical) not in _drawn(await booking.answered())


async def test_an_instance_the_reservation_does_not_hold_is_not_drawn(client):  # noqa: F811
    booking = Booking(client)
    named = [{"id": str(d), "name": "vm"} for d in (*booking.vms, booking.stranger)]
    await booking.created(instances=named)
    assert _drawn(await booking.answered()) == booking.ids(*booking.vms)
    await booking.created(instances=named)
    assert _drawn(await booking.answered()) == booking.ids(*booking.vms)


@pytest.mark.parametrize("parent", PARENTS)
async def test_a_reservation_with_no_instance_gets_the_fork_it_always_got(client, parent):  # noqa: F811
    booking, _ = await _booked(client, parent)
    await booking.created(vms=[])
    stored = None
    if booking.topology is not None:
        async with TestSessionLocal() as db:
            stored = (await db.get(Topology, booking.topology)).canvas_data
    (version,) = await booking.versions()
    assert (await booking.row()).canvas_data == version.canvas_data == stored
    for canvas in ({}, {"nodes": []}, {"nodes": [_node(booking.physical, "p")], "edges": []}):
        await booking.put(canvas)
        assert (await booking.row()).canvas_data == canvas


# --- a fork that was made before its instances were known ---

ARRANGED = ("untouched", "an edited draft", "a committed version")


async def _old_fork(client, state: str) -> tuple[Booking, dict]:  # noqa: F811
    """A fork of before the instances were known, and the draft a person left in it."""
    booking = await Booking(client).from_topology({"nodes": [], "edges": []})
    await booking.from_topology({"nodes": [_node(booking.physical, "theirs", 40, 60)], "edges": []})
    await booking.created(instances=[])
    if state == "untouched":
        return booking, copy.deepcopy((await booking.row()).canvas_data)
    peer = {
        "id": "net",
        "type": "networkElementNode",
        "position": {"x": 500, "y": 500},
        "data": {"element": {"id": "e", "label": "wan"}},
    }
    line = {"id": "l", "source": "theirs", "target": "net", "data": {"source_port_name": "eth0"}}
    draft = {"nodes": [_node(booking.physical, "theirs", 77, -12), peer], "edges": [line]}
    await (booking.put if state == "an edited draft" else booking.save)(copy.deepcopy(draft))
    return booking, draft


@pytest.mark.parametrize("state", ARRANGED)
async def test_an_existing_fork_gets_them_and_keeps_what_the_person_left(client, state):  # noqa: F811
    booking, draft = await _old_fork(client, state)
    versions = [(v.id, v.canvas_data) for v in await booking.versions()]
    for _ in range(3):
        await booking.created()
        canvas = (await booking.row()).canvas_data
        assert canvas["nodes"][: len(draft["nodes"])] == draft["nodes"]
        assert canvas["edges"] == draft["edges"]
        devices = [n for n in canvas["nodes"] if "device" in n["data"]]
        assert _drawn({"nodes": devices}) == booking.ids(booking.physical, *booking.vms)
    assert [(v.id, v.canvas_data) for v in await booking.versions()] == versions


async def test_an_existing_fork_with_no_canvas_gets_them(client):  # noqa: F811
    booking = await Booking(client).created(instances=[])
    assert await booking.answered() is None
    await booking.created()
    assert _drawn(await booking.answered()) == booking.ids(*booking.vms)
    assert (await booking.versions())[0].canvas_data is None


async def test_an_instance_the_person_placed_stays_where_it_is(client):  # noqa: F811
    booking = await Booking(client).created(instances=[])
    await booking.put({"nodes": [_node(booking.vms[0], "mine", 9, 8)], "edges": []})
    await booking.created()
    nodes = (await booking.row()).canvas_data["nodes"]
    assert nodes[0] == _node(booking.vms[0], "mine", 9, 8)
    assert _drawn({"nodes": nodes}) == booking.ids(*booking.vms)


async def test_an_archived_fork_is_left_as_it_is(client):  # noqa: F811
    booking, draft = await _old_fork(client, "an edited draft")
    await booking.archive()
    await booking.created()
    assert (await booking.row()).canvas_data == draft


async def test_a_create_for_an_older_device_set_draws_nothing(client):  # noqa: F811
    booking, draft = await _old_fork(client, "untouched")
    booking.number = 5
    await booking.save(draft, vms=[])
    answer = await booking.create(number=4)
    assert (answer.status_code, answer.json()["detail"]["error"]) == (
        409,
        "fork_device_set_changed",
    )
    assert (await booking.row()).canvas_data == draft


UNREADABLE = {"nodes": "no list", "edges": []}


async def _break_draft(booking: Booking) -> None:
    async with TestSessionLocal() as db:
        await db.execute(
            update(ReservationFork)
            .where(ReservationFork.reservation_id == booking.rid)
            .values(canvas_data=UNREADABLE)
        )
        await db.commit()


async def test_a_draft_that_cannot_be_read_is_left_and_the_answer_draws_them(client):  # noqa: F811
    booking, _ = await _old_fork(client, "untouched")
    await _break_draft(booking)
    await booking.created()
    assert (await booking.row()).canvas_data == UNREADABLE
    assert _drawn(await booking.answered()) == booking.ids(booking.physical, *booking.vms)


async def test_a_fork_with_no_canvas_that_can_be_read_still_says_so(client):  # noqa: F811
    booking = await Booking(client).created(instances=[])
    await _break_draft(booking)
    await booking.created()
    assert await booking.answered() is None


# --- every canvas a person or a script sends ---

SENT = {
    "nothing": lambda b: {},
    "no nodes": lambda b: {"nodes": [], "edges": []},
    "the physical device": lambda b: {"nodes": [_node(b.physical, "p", 3, 4)], "edges": []},
    "one instance": lambda b: {"nodes": [_node(b.vms[1], "v", 3, 4)], "edges": []},
    "both instances": lambda b: {
        "nodes": [_node(d, f"v{i}", i * 400, 4) for i, d in enumerate(b.vms)],
        "edges": [],
    },
    "an instance twice": lambda b: {
        "nodes": [_node(b.vms[0], "v", 3, 4), _node(b.vms[0], "w", 900, 4)],
        "edges": [],
    },
}


@pytest.mark.parametrize("sent", SENT)
@pytest.mark.parametrize("way", ["draft", "save"])
async def test_a_canvas_is_stored_with_every_instance(client, way, sent):  # noqa: F811
    booking = await (await Booking(client).from_topology({"nodes": [], "edges": []})).created()
    canvas, before = SENT[sent](booking), (await booking.row()).canvas_data
    answer = await (booking.put if way == "draft" else booking.save)(copy.deepcopy(canvas))
    if way == "save" and not set(map(str, booking.vms)) <= set(_drawn(canvas)):
        # A save that lacks one is refused, and stores nothing (TOPO-INST-7).
        assert (answer.status_code, answer.json()["detail"]) == (409, INSTANCES_NOT_DRAWN_DETAIL)
        assert ((await booking.row()).canvas_data, len(await booking.versions())) == (before, 1)
        return
    assert answer.status_code == 200, answer.text

    stored = [(await booking.row()).canvas_data]
    if way == "save":
        stored.append((await booking.versions())[-1].canvas_data)
    for kept in stored:
        physical = [d for d in _drawn(canvas) if d == str(booking.physical)]
        assert _drawn(kept) == sorted([*physical, *map(str, booking.vms)])
        for node in canvas.get("nodes", [])[:1]:
            assert node in kept["nodes"]


async def test_a_save_that_draws_an_instance_twice_is_stored_with_it_once(client):  # noqa: F811
    booking = await (await Booking(client).from_topology({"nodes": [], "edges": []})).created()
    nodes = [_node(d, f"n{i}", i * 400) for i, d in enumerate([*booking.vms, booking.vms[0]])]
    assert (await booking.save({"nodes": nodes, "edges": []})).status_code == 200
    assert (await booking.versions())[-1].canvas_data["nodes"] == nodes[:2]


@pytest.mark.parametrize("state", ARRANGED)
async def test_a_restored_version_without_them_is_stored_with_them(client, state):  # noqa: F811
    booking, _ = await _old_fork(client, state)
    await booking.created()
    before = [(v.id, v.canvas_data) for v in await booking.versions()]
    assert (await booking.restore(1)).status_code == 200
    draft = (await booking.row()).canvas_data
    assert _drawn(draft) == booking.ids(booking.physical, *booking.vms)
    assert draft["nodes"][0] == _node(booking.physical, "theirs", 40, 60)
    assert [(v.id, v.canvas_data) for v in await booking.versions()] == before


async def test_a_restored_version_of_no_canvas_is_stored_with_them(client):  # noqa: F811
    booking = await Booking(client).created(instances=[])
    await booking.created()
    assert (await booking.restore(1)).status_code == 200
    assert _drawn((await booking.row()).canvas_data) == booking.ids(*booking.vms)


# --- an instance that was given up ---


@pytest.mark.parametrize("wired", [False, True])
async def test_an_instance_given_up_goes_and_no_older_canvas_brings_it_back(client, wired):  # noqa: F811
    booking = await (await Booking(client).from_topology({"nodes": [], "edges": []})).created()
    gone, stays = booking.vms
    full = copy.deepcopy((await booking.row()).canvas_data)
    if wired:
        await _make_physical(gone, "eth0", stays, "eth0")
        full["edges"] = [{"id": "e", "source": f"instance-{gone}", "target": f"instance-{stays}"}]
    await booking.save(full)
    answer = await booking.prune(gone)
    assert (answer.status_code, answer.json()["changed"]) == (200, wired)
    assert _drawn((await booking.row()).canvas_data) == [str(stays)]

    await booking.put(copy.deepcopy(full))
    assert _drawn((await booking.row()).canvas_data) == [str(stays)]
    await booking.restore(1)
    assert _drawn((await booking.row()).canvas_data) == [str(stays)]
    await booking.created(vms=[stays])
    assert _drawn((await booking.row()).canvas_data) == [str(stays)]
    refused = await booking.save(full, vms=[stays])
    assert refused.json()["detail"]["error"] == "fork_device_not_member"


async def test_a_save_for_the_set_without_it_does_not_draw_it_before_the_prune(client):  # noqa: F811
    booking = await Booking(client).created()
    gone, stays = booking.vms
    booking.number = 2
    canvas = {"nodes": [_node(stays, "v")], "edges": []}
    assert (await booking.save(canvas, vms=[stays])).status_code == 200
    assert _drawn((await booking.row()).canvas_data) == [str(stays)]


async def test_an_instance_that_joins_again_is_drawn_again(client):  # noqa: F811
    booking = await Booking(client).created()
    await booking.prune(booking.vms[0])
    booking.number += 1
    await booking.created()
    assert _drawn((await booking.row()).canvas_data) == booking.ids(*booking.vms)
