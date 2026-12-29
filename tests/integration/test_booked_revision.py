"""A booking that names the topology revision its caller read, on the running services
(issue #2427; RES-TOPO-7, RES-TOPO-9, INTEG-FACADE-3).

The topology is read, saved by somebody else, and then booked with the revision that was
read, through reservations' own route and through `/api/v1`: 409, and no reservation refers
to the topology. The booking of the revision that is stored is made, and its drawing is that
revision's. The same moment of the two is raced on Postgres in
`services/reservations/tests/test_booked_revision_live_pg.py`.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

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


def _booking(devices: list[dict], topology_id: str, revision: int) -> dict:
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
        for reservation_id in await _booked_of(admin_client, topology_id):
            cancelled = await admin_client.delete(f"/reservations/{reservation_id}")
            assert cancelled.status_code in (204, 404, 409), cancelled.text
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
