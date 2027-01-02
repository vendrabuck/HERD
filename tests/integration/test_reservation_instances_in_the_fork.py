"""The devices a reservation's dynamic requests made are in its topology (RES-FORK-1,
RES-FORK-29, TOPO-INST-1 to TOPO-INST-3, issue #2652), on a running stack.

The instances are those of `drivers/mock_hypervisor`, made by execution through the real
callback. Needs the stack's compose project for the two tests that restart a service.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._purpose_backlog import hold_backlog, release_backlog
from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked
from .conftest import _psql
from .test_consumer_start_retry_live import _compose
from .test_dynamic_resources import (  # noqa: F401
    _poll_device_gone,
    _poll_reservation_status,
    dynamic_template,
    hv_driver,
    hv_secret,
    hypervisor,
)

pytestmark = pytest.mark.asyncio

CASES = ["no topology", "topology named", "physical device too"]


def _node(device: dict) -> dict:
    return {
        "id": f"n-{device['id']}",
        "type": "deviceNode",
        "position": {"x": 100, "y": 100},
        "data": {"device": {"id": device["id"], "name": device["name"]}},
    }


class Booking:
    """A running reservation of two instances, and of a physical device its topology draws."""

    def __init__(self, client, reservation: dict, physical: list[dict]):
        self.client, self.id, self.physical = client, reservation["id"], physical
        self.device_ids = sorted(reservation["device_ids"])
        drawn = {device["id"] for device in physical}
        self.instances = [d for d in self.device_ids if d not in drawn]

    async def fork(self) -> dict:
        answer = await self.client.get(f"/reservations/{self.id}/fork")
        answer.raise_for_status()
        return answer.json()

    async def drawn(self) -> dict[str, dict]:
        """Each node by its device; a device drawn twice fails here."""
        nodes = ((await self.fork())["canvas_data"] or {"nodes": []})["nodes"]
        by_device = {node["data"]["device"]["id"]: node for node in nodes}
        assert len(by_device) == len(nodes), nodes
        return by_device

    async def booked(self) -> list[str]:
        answer = await self.client.get(f"/reservations/{self.id}")
        answer.raise_for_status()
        return sorted(answer.json()["device_ids"])

    async def save(self, *nodes: dict, status: int = 200) -> None:
        canvas = {"canvas_data": {"nodes": list(nodes), "edges": []}}
        answer = await self.client.post(f"/reservations/{self.id}/fork/save", json=canvas)
        assert answer.status_code == status, answer.text


@pytest.fixture
async def book(admin_client, dynamic_template, fresh_device):  # noqa: F811
    topologies, reservations = [], []

    async def _book(case: str) -> Booking:
        physical = [fresh_device] if case == "physical device too" else []
        body: dict = {}
        if case != "no topology":
            made = await admin_client.post(
                "/cabling/topologies", json={"name": f"instances {uuid.uuid4()}"}
            )
            made.raise_for_status()
            topologies.append(made.json()["id"])
            stored = await admin_client.put(
                f"/cabling/topologies/{topologies[-1]}",
                json={"canvas_data": {"nodes": [_node(d) for d in physical], "edges": []}},
            )
            stored.raise_for_status()
            body = {"topology_id": topologies[-1], "topology_revision": stored.json()["revision"]}
        now = datetime.now(timezone.utc)
        booked = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [d["id"] for d in physical],
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
                "dynamic_requests": [{"template_id": dynamic_template["id"]}] * 2,
                **body,
            },
        )
        booked.raise_for_status()
        reservations.append(booked.json()["id"])
        active = await _poll_reservation_status(admin_client, reservations[-1], "ACTIVE")
        assert active is not None, "the reservation never became ACTIVE"
        return Booking(admin_client, active, physical)

    yield _book
    for reservation_id in reservations:
        await cancel_reservation_checked(admin_client, reservation_id)
    for topology_id in topologies:
        await delete_topology_checked(admin_client, topology_id)


@pytest.fixture(scope="module", autouse=True)
def purpose_backlog_held():
    """What `_restart` holds is let go after the last test, long after the last start."""
    yield
    release_backlog()


async def _restart(client, *services: str) -> None:
    hold_backlog()
    done = await _compose("restart", *services, timeout=180.0)
    if done is None or done.returncode != 0:
        pytest.skip("docker compose cannot restart a service of this stack")
    for _ in range(90):
        answers = [
            await client.get(path)
            for path in ("/reservations/?limit=1", "/cabling/topologies?limit=1")
        ]
        if all(answer.status_code == 200 for answer in answers):
            return
        await asyncio.sleep(1)
    pytest.fail("the restarted services did not answer")


@pytest.mark.timeout(120)
@pytest.mark.parametrize("case", CASES)
async def test_each_instance_is_drawn_once_and_no_save_loses_one(book, case):
    booking = await book(case)
    before = await booking.drawn()
    assert sorted(before) == booking.device_ids
    for device_id in booking.instances:
        device = (await booking.client.get(f"/inventory/devices/{device_id}")).json()
        assert before[device_id]["data"]["device"]["name"] == device["name"]

    await booking.save(*[before[d["id"]] for d in booking.physical], status=409)
    await booking.save(*before.values())
    after = await booking.drawn()
    assert sorted(after) == sorted(await booking.booked()) == booking.device_ids
    for device in booking.physical:
        assert after[device["id"]]["position"] == {"x": 100, "y": 100}


@pytest.mark.timeout(120)
async def test_an_instance_given_up_with_edit_resources_goes_and_stays_gone(book):
    booking = await book("no topology")
    gone, stays = booking.instances
    answer = await booking.client.patch(f"/reservations/{booking.id}", json={"device_ids": [stays]})
    assert answer.status_code == 200, answer.text
    for _ in range(30):
        if sorted(await booking.drawn()) == [stays]:
            break
        await asyncio.sleep(1)
    assert await _poll_device_gone(booking.client, gone)
    first = (await booking.fork())["versions"][-1]
    restored = await booking.client.post(
        f"/reservations/{booking.id}/fork/versions/{first['id']}/restore"
    )
    assert restored.status_code == 200, restored.text
    assert sorted(await booking.drawn()) == [stays]


@pytest.mark.timeout(300)
@pytest.mark.parametrize("case", CASES)
async def test_a_fork_from_before_is_completed_at_its_next_read(book, case):
    """The state an upgrade finds: a fork that draws no instance, in a cabling that was told
    of none, and a reservations that has just started."""
    booking = await book(case)
    drawn = await booking.drawn()
    left = [drawn[d["id"]] for d in booking.physical]
    await booking.save(*drawn.values())
    versions = (await booking.fork())["versions"]
    fork = f"(SELECT id FROM cabling.reservation_fork WHERE reservation_id = '{booking.id}')"
    done = _psql(
        f"DELETE FROM cabling.fork_instances WHERE fork_id = {fork};"
        " UPDATE cabling.reservation_fork SET canvas_data = json_build_object("
        "'nodes', json_build_array(), 'edges', json_build_array())"
        f" WHERE reservation_id = '{booking.id}'"
    )
    assert done.returncode == 0, done.stderr
    draft = {"canvas_data": {"nodes": left, "edges": []}}
    put = await booking.client.put(f"/reservations/{booking.id}/fork/canvas", json=draft)
    assert put.status_code == 200, put.text

    await _restart(booking.client, "reservations", "cabling")
    after = await booking.drawn()
    assert sorted(after) == booking.device_ids
    assert [after[node["data"]["device"]["id"]] for node in left] == left
    assert (await booking.fork())["versions"] == versions

    await _restart(booking.client, "reservations", "cabling")
    assert await booking.drawn() == after
    assert await booking.booked() == booking.device_ids


@pytest.mark.timeout(180)
@pytest.mark.parametrize("case", CASES)
async def test_an_ended_reservation_still_names_its_instances(book, case):
    booking = await book(case)
    names = {d: n["data"]["device"]["name"] for d, n in (await booking.drawn()).items()}
    await cancel_reservation_checked(booking.client, booking.id)
    for device_id in booking.instances:
        assert await _poll_device_gone(booking.client, device_id)
    for _ in range(30):
        record = await booking.fork()
        if record["status"] == "ARCHIVED":
            break
        await asyncio.sleep(1)
    assert record["status"] == "ARCHIVED"
    kept = {d: n["data"]["device"]["name"] for d, n in (await booking.drawn()).items()}
    assert kept == names and all(kept.values())
