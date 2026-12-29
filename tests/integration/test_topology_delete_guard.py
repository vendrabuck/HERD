"""Integration coverage for the topology DELETE guard (issue #977).

cabling refuses `DELETE /cabling/topologies/{id}` with 409
`{"error": "topology_in_use", "reservation_ids": [...]}` while a PENDING,
PENDING_PROVISION, or ACTIVE reservation references the topology, asking
reservations' internal by-topology route over X-Internal-Token. A terminal
reservation does not block, and the 403 for a non-owner comes before the
lookup. The fail-closed 503 needs reservations down, so it is pinned by the
cabling unit suite (tests/test_topology_delete_guard.py) rather than here.

The same live reservation drives the canvas edit lock (TOPO-EDIT-4, issue #1658): a
non-admin owner's Save that differs from the stored canvas only in what the editor
derives on load (the device status the booking set, a line's path status) is not a
canvas change, so it is not locked and appends no version; a moved node still is.

Requires a running HERD stack. Self-seeds via the conftest fixtures; every
reservation is cancelled and every topology deleted in try/finally.
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

ACTIVE_POLL_SECONDS = 20


async def _create_topology(client, device_id: str) -> str:
    resp = await client.post(
        "/cabling/topologies", json={"name": f"int-topo-guard-{uuid.uuid4().hex[:8]}"}
    )
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    canvas = {"nodes": [{"id": "n1", "data": {"device": {"id": device_id}}}], "edges": []}
    put = await client.put(f"/cabling/topologies/{topology_id}", json={"canvas_data": canvas})
    put.raise_for_status()
    return topology_id


async def _reserve(client, device_id: str, topology_id: str, *, starts_in: timedelta) -> dict:
    start = datetime.now(timezone.utc) + starts_in
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "topology_id": topology_id,
            "purpose": "topology delete guard integration",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, f"reservation create failed: {resp.status_code} {resp.text}"
    return resp.json()


async def _wait_active(client, reservation_id: str) -> str:
    deadline = time.monotonic() + ACTIVE_POLL_SECONDS
    status = None
    while time.monotonic() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        resp.raise_for_status()
        status = resp.json()["status"]
        if status != "PENDING_PROVISION":
            return status
        await asyncio.sleep(0.5)
    return status


async def _assert_refused(client, topology_id: str, reservation_id: str) -> None:
    resp = await client.delete(f"/cabling/topologies/{topology_id}")
    assert resp.status_code == 409, f"expected 409, got {resp.status_code}: {resp.text}"
    assert resp.json()["detail"] == {
        "error": "topology_in_use",
        "reservation_ids": [reservation_id],
    }
    still = await client.get(f"/cabling/topologies/{topology_id}")
    assert still.status_code == 200, "a refused delete must leave the topology in place"


async def _cancel(client, reservation_id: str) -> None:
    resp = await client.delete(f"/reservations/{reservation_id}")
    assert resp.status_code in (200, 204), f"cancel failed: {resp.status_code} {resp.text}"
    read = await client.get(f"/reservations/{reservation_id}")
    assert read.json()["status"] == "CANCELLED"


async def _assert_deleted(client, topology_id: str) -> None:
    resp = await client.delete(f"/cabling/topologies/{topology_id}")
    assert resp.status_code == 204, f"expected 204, got {resp.status_code}: {resp.text}"
    gone = await client.get(f"/cabling/topologies/{topology_id}")
    assert gone.status_code == 404


async def test_future_pending_reservation_blocks_delete_until_cancelled(admin_client, fresh_device):
    """The defect case: a PENDING booking would otherwise activate with an empty fork."""
    topology_id = await _create_topology(admin_client, fresh_device["id"])
    reservation_id = None
    try:
        reservation = await _reserve(
            admin_client, fresh_device["id"], topology_id, starts_in=timedelta(days=2)
        )
        reservation_id = reservation["id"]
        assert reservation["status"] == "PENDING"

        await _assert_refused(admin_client, topology_id, reservation_id)

        await _cancel(admin_client, reservation_id)
        reservation_id = None
        await _assert_deleted(admin_client, topology_id)
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)


async def test_active_reservation_blocks_delete_until_cancelled(admin_client, fresh_device):
    topology_id = await _create_topology(admin_client, fresh_device["id"])
    reservation_id = None
    try:
        reservation = await _reserve(
            admin_client, fresh_device["id"], topology_id, starts_in=timedelta(0)
        )
        reservation_id = reservation["id"]
        assert await _wait_active(admin_client, reservation_id) == "ACTIVE"

        await _assert_refused(admin_client, topology_id, reservation_id)

        await _cancel(admin_client, reservation_id)
        reservation_id = None
        await _assert_deleted(admin_client, topology_id)
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)


async def test_non_owner_gets_403_not_the_reservation_ids(admin_client, user_client, fresh_device):
    """The 403 runs before the lookup: a non-owner learns nothing about bookings."""
    topology_id = await _create_topology(admin_client, fresh_device["id"])
    reservation_id = None
    try:
        reservation = await _reserve(
            admin_client, fresh_device["id"], topology_id, starts_in=timedelta(days=2)
        )
        reservation_id = reservation["id"]
        resp = await user_client.delete(f"/cabling/topologies/{topology_id}")
        assert resp.status_code == 403, f"expected 403, got {resp.status_code}: {resp.text}"
        assert reservation_id not in resp.text
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)


# Under the suite's 30 s per-test cap: the booking below starts now, so reservations
# sets an exclusive device RESERVED before its create answers; this only rides out a
# slow inventory write.
RESERVED_POLL_SECONDS = 10


async def _wait_device_status(client, device_id: str, wanted: str) -> str:
    deadline = time.monotonic() + RESERVED_POLL_SECONDS
    status = None
    while time.monotonic() < deadline:
        resp = await client.get(f"/inventory/devices/{device_id}")
        resp.raise_for_status()
        status = resp.json()["status"]
        if status == wanted:
            return status
        await asyncio.sleep(0.5)
    return status


async def _create_connection(client, device_a_id: str, device_b_id: str) -> str:
    """A real cable between the two devices, so the line on the canvas below is
    reachable and the reservation's topology gate (validate/internal) passes."""
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": device_a_id,
            "port_a": "eth1",
            "device_b_id": device_b_id,
            "port_b": "eth1",
            "connection_type": "L1",
        },
    )
    resp.raise_for_status()
    return resp.json()["id"]


def _device_node(node_id: str, device: dict, x: int) -> dict:
    return {
        "id": node_id,
        "type": "deviceNode",
        "position": {"x": x, "y": 0},
        "data": {
            "device": {
                "id": device["id"],
                "name": device["name"],
                "topology_type": device["topology_type"],
                "status": device["status"],
            },
            "label": device["name"],
            "topologyType": device["topology_type"],
        },
    }


def _editor_canvas(a: dict, b: dict, *, a_x: int = 0, path_valid: bool = True) -> dict:
    """The canvas the editor saves for two cabled devices and the line between
    them, carrying each device's fields as inventory answered and the line's path
    status as the path check answered."""
    return {
        "nodes": [_device_node("nA", a, a_x), _device_node("nB", b, 300)],
        "edges": [
            {
                "id": "e1",
                "source": "nA",
                "target": "nB",
                "data": {
                    "layer": "L2",
                    "isProposal": False,
                    "pathValid": path_valid,
                    "pathHopCount": 1,
                },
            }
        ],
        "selectedEdgeLayer": "L2",
    }


async def _device(client, device_id: str) -> dict:
    resp = await client.get(f"/inventory/devices/{device_id}")
    resp.raise_for_status()
    return resp.json()


async def test_owner_no_op_save_under_another_users_reservation_is_not_locked(
    admin_client, user_client, fresh_devices
):
    """Issue #1658 (TOPO-EDIT-4, TOPO-TVER-1): a non-admin owner saved a topology;
    another user's live reservation then set its devices RESERVED in inventory. The
    owner's Save with the fresh statuses and a new path status, and nothing else
    changed, is 200 with no new version; a Save that moves a node is still 409.

    The same actors as `test_live_edit_topology.py`'s 409 test: the intuser owns
    the topology (so it passes the creator check), the admin owns the reservation,
    and two ungrouped fresh devices joined by a real cable keep the reservation's
    topology gate green. Teardown: the reservation is cancelled, then the topology
    is deleted, then the cable, before `fresh_devices` deletes the devices."""
    a, b = await fresh_devices(2)
    connection_id = await _create_connection(admin_client, a["id"], b["id"])
    create = await user_client.post(
        "/cabling/topologies", json={"name": f"int-topo-noop-{uuid.uuid4().hex[:8]}"}
    )
    create.raise_for_status()
    topology_id = create.json()["id"]
    reservation_id = None
    try:
        first = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": _editor_canvas(a, b)},
        )
        assert first.status_code == 200, first.text

        reservation = await _reserve_devices(admin_client, [a["id"], b["id"]], topology_id)
        reservation_id = reservation["id"]
        assert reservation["status"] in ("PENDING_PROVISION", "ACTIVE"), reservation
        for device in (a, b):
            assert await _wait_device_status(admin_client, device["id"], "RESERVED") == "RESERVED"
        fresh_a = await _device(admin_client, a["id"])
        fresh_b = await _device(admin_client, b["id"])

        no_op = _editor_canvas(fresh_a, fresh_b, path_valid=False)
        assert no_op != _editor_canvas(a, b)
        resp = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": no_op, "expected_revision": first.json()["revision"]},
        )
        assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
        assert resp.json()["canvas_data"] == no_op
        versions = await user_client.get(f"/cabling/topologies/{topology_id}/versions")
        versions.raise_for_status()
        assert versions.json()["total"] == 1

        # The 409 shows the reservation still held the topology after the no-op
        # Save, so the 200 above was the projection's doing, not a lapsed lock.
        moved = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={
                "canvas_data": _editor_canvas(fresh_a, fresh_b, a_x=40, path_valid=False),
                "expected_revision": resp.json()["revision"],
            },
        )
        assert moved.status_code == 409, f"expected 409, got {moved.status_code}: {moved.text}"
        # The topology's owner sees neither device, so the holder is its status only.
        (holder,) = moved.json()["detail"]["reservations"]
        assert set(holder) == {"status"}, holder
        assert holder["status"] in ("PENDING_PROVISION", "ACTIVE"), holder
        versions = await user_client.get(f"/cabling/topologies/{topology_id}/versions")
        assert versions.json()["total"] == 1
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{connection_id}")


async def _reserve_devices(client, device_ids: list[str], topology_id: str) -> dict:
    start = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "topology_id": topology_id,
            "purpose": "topology no-op save integration",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, f"reservation create failed: {resp.status_code} {resp.text}"
    return resp.json()
