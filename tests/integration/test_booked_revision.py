"""A booking that names the topology revision its caller read, on the running services
(issue #2427; RES-TOPO-7, RES-TOPO-9, INTEG-FACADE-3).

The topology is read, saved by somebody else, and then booked with the revision that was
read, through reservations' own route and through `/api/v1`: 409, and no reservation refers
to the topology. The booking of the revision that is stored is made, and its drawing is that
revision's. The same moment of the two is raced on Postgres in
`services/reservations/tests/test_booked_revision_live_pg.py`.

A booking beside the delete of its topology is refused or has its drawing (issue #2669;
RES-TOPO-10), here with every service in place; the rounds that decide it are those of
`services/reservations/tests/test_booking_beside_topology_delete_live_pg.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._reservation_teardown import cancel_reservations_checked
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

ROUTES = ["/reservations/", "/v1/reservations"]


def _canvas(*devices: dict) -> dict:
    return {
        "nodes": [{"id": f"n-{d['id']}", "data": {"device": {"id": d["id"]}}} for d in devices],
        "edges": [],
    }


async def _save(client, topology_id: str, revision: int, **body) -> int:
    path = f"/cabling/topologies/{topology_id}"
    saved = await client.put(path, json={**body, "expected_revision": revision})
    assert saved.status_code == 200, saved.text
    return saved.json()["revision"]


def _booking(devices: list[dict], topology_id: str, revision: int | None) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "device_ids": [d["id"] for d in devices],
        "topology_id": topology_id,
        "topology_revision": revision,
        "purpose": "booked-revision integration",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }


@pytest.fixture
async def topology(admin_client):
    """A fresh topology's id. The reservations made of it are cancelled before it goes."""
    name = f"int-booked-revision-{uuid.uuid4().hex[:8]}"
    made = await admin_client.post("/cabling/topologies", json={"name": name})
    made.raise_for_status()
    topology_id = made.json()["id"]
    try:
        yield topology_id
    finally:
        await cancel_reservations_checked(admin_client, await _booked_of(admin_client, topology_id))
        await delete_topology_checked(admin_client, topology_id)


async def _booked_of(client, topology_id: str) -> list[str]:
    """The ids of the caller's live reservations that refer to the topology."""
    ids: list[str] = []
    skip = 0
    while True:
        page = await client.get("/reservations/", params={"skip": skip, "limit": 200})
        page.raise_for_status()
        items = page.json()["items"]
        ids += [
            r["id"]
            for r in items
            if r["topology_id"] == topology_id
            and r["status"] in ("PENDING", "PENDING_PROVISION", "ACTIVE")
        ]
        skip += len(items)
        if not items or skip >= page.json()["total"]:
            return ids


@pytest.mark.parametrize("route", ROUTES)
async def test_a_topology_changed_since_it_was_read_is_not_booked(
    admin_client, fresh_devices, topology, route
):
    a, b = await fresh_devices(2)
    read = await _save(admin_client, topology, 0, canvas_data=_canvas(a, b))
    stored = await _save(admin_client, topology, read, canvas_data=_canvas(a))

    refused = await admin_client.post(route, json=_booking([a, b], topology, read))
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    name = (await admin_client.get(f"/cabling/topologies/{topology}")).json()["name"]
    assert (detail["error"], detail["current_revision"]) == ("topology_changed", stored)
    assert f"'{name}'" in detail["message"] and topology not in detail["message"]
    assert await _booked_of(admin_client, topology) == []

    # Read again and booked: the revision that is stored now.
    made = await admin_client.post(route, json=_booking([a, b], topology, stored))
    assert made.status_code == 201, made.text
    assert await _booked_of(admin_client, topology) == [made.json()["id"]]


async def test_a_topology_deleted_since_it_was_read_is_not_booked(admin_client, fresh_device):
    made = await admin_client.post(
        "/cabling/topologies", json={"name": f"int-booked-gone-{uuid.uuid4().hex[:8]}"}
    )
    topology_id = made.json()["id"]
    await delete_topology_checked(admin_client, topology_id)
    refused = await admin_client.post(
        "/reservations/", json=_booking([fresh_device], topology_id, 0)
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["error"] == "topology_gone"
    assert await _booked_of(admin_client, topology_id) == []


async def test_the_drawing_is_the_revision_booked_though_it_was_saved_again(
    admin_client, fresh_devices, topology
):
    """The save is sent with the booking, so it lands before the judgment (the booking is then
    refused), or after it: then the drawing still holds both devices."""
    a, b = await fresh_devices(2)
    read = await _save(admin_client, topology, 0, canvas_data=_canvas(a, b))
    booked, _ = await asyncio.gather(
        admin_client.post("/reservations/", json=_booking([a, b], topology, read)),
        _save(admin_client, topology, read, canvas_data=_canvas(a)),
    )
    if booked.status_code == 409:
        assert booked.json()["detail"]["error"] == "topology_changed"
        assert await _booked_of(admin_client, topology) == []
        return
    assert booked.status_code == 201, booked.text
    fork = await admin_client.get(f"/reservations/{booked.json()['id']}/fork")
    assert fork.status_code == 200, fork.text
    drawn = {n["data"]["device"]["id"] for n in fork.json()["canvas_data"]["nodes"]}
    assert drawn == {a["id"], b["id"]}


@pytest.mark.parametrize("revision", [0, None], ids=["revision", "no revision"])
async def test_a_deleted_topology_is_not_booked_whatever_the_caller_names(
    admin_client, fresh_device, revision
):
    made = await admin_client.post(
        "/cabling/topologies", json={"name": f"int-booked-gone-{uuid.uuid4().hex[:8]}"}
    )
    topology_id = made.json()["id"]
    await delete_topology_checked(admin_client, topology_id)
    for route in ROUTES:
        refused = await admin_client.post(
            route, json=_booking([fresh_device], topology_id, revision)
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["error"] == "topology_gone"


PAIRS = 24


async def test_a_booking_beside_the_delete_of_its_topology_is_refused_or_has_its_drawing(
    admin_client, fresh_device
):
    """Exactly one of the two wins, and the exclusive device is RESERVED by a booking that won
    and AVAILABLE after one that did not."""
    device_id = fresh_device["id"]
    for number in range(PAIRS):
        made = await admin_client.post(
            "/cabling/topologies", json={"name": f"int-beside-delete-{uuid.uuid4().hex[:8]}"}
        )
        made.raise_for_status()
        topology_id = made.json()["id"]
        read = await _save(admin_client, topology_id, 0, canvas_data=_canvas(fresh_device))
        body = _booking([fresh_device], topology_id, read if number % 2 else None)
        scheduled = number % 4 > 1
        if scheduled:
            start = datetime.now(timezone.utc) + timedelta(days=1)
            body["start_time"] = start.isoformat()
            body["end_time"] = (start + timedelta(hours=1)).isoformat()

        async def delete_soon(path=f"/cabling/topologies/{topology_id}", after=number * 0.004):
            await asyncio.sleep(after)
            return await admin_client.delete(path)

        booked, deleted = await asyncio.gather(
            admin_client.post("/reservations/", json=body), delete_soon()
        )
        live = await _booked_of(admin_client, topology_id)
        try:
            device = (await admin_client.get(f"/inventory/devices/{device_id}")).json()
            if booked.status_code == 409:
                assert booked.json()["detail"]["error"] == "topology_gone"
                assert (deleted.status_code, live) == (204, []), deleted.text
                assert device["status"] == "AVAILABLE"
                continue
            assert (booked.status_code, deleted.status_code) == (201, 409), (
                booked.text,
                deleted.text,
            )
            assert live == [booked.json()["id"]]
            assert device["status"] == ("AVAILABLE" if scheduled else "RESERVED")
            if not scheduled:
                fork = await admin_client.get(f"/reservations/{live[0]}/fork")
                assert fork.status_code == 200, fork.text
                nodes = fork.json()["canvas_data"]["nodes"]
                assert [n["data"]["device"]["id"] for n in nodes] == [device_id]
        finally:
            await cancel_reservations_checked(admin_client, live)
            await delete_topology_checked(admin_client, topology_id)
