"""Integration coverage for editing a running reservation's topology.

This exercises the cross-service flow that lets the owner of a live reservation
edit the topology behind it while keeping it consistent, and that blocks an
unrelated user from mutating the wiring out from under that reservation:

- Phase 1 (reservations -> cabling): PATCH /reservations/{id} with a changed
  device set re-runs the topology connectivity gate via the cabling service's
  /topologies/{id}/validate/internal. An edit that strands a topology edge is
  rejected with 400 (mirrors the create-path gate in
  test_topology_validate_gate.py, which surfaces as 422 on create).
- Phase 2 (cabling reservation lock): PUT /cabling/topologies/{id} with a
  canvas_data change is blocked with 409 for a non-owner when the topology has a
  live reservation owned by someone else, and allowed for the reservation owner
  (the owner carve-out). A name-only edit never touches live wiring, so it is
  not gated even for a non-owner.

The service-side unit tests prove the gate logic; this file proves the services
actually wire together over HTTP. Tests self-seed via the conftest fixtures and
clean up their reservations, topologies, and connections in try/finally. They
require a running HERD stack; without one they error at connect time, which is
expected.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._reservation_teardown import cancel_reservation_checked
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio


def _canvas_with_edge(device_a_id: str, device_b_id: str) -> dict:
    """Minimal React Flow canvas: two device nodes joined by one L2 edge.

    node.data.device.id is the inventory device id the cabling validator
    resolves against the physical Connection graph.
    """
    return {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": device_a_id}}},
            {"id": "nB", "data": {"device": {"id": device_b_id}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "nA",
                "target": "nB",
                "data": {"layer": "L2", "isProposal": False},
            }
        ],
    }


async def _create_topology(client, name_prefix: str = "int-live-edit") -> str:
    resp = await client.post(
        "/cabling/topologies",
        json={"name": f"{name_prefix}-{uuid.uuid4().hex[:8]}"},
    )
    resp.raise_for_status()
    return resp.json()["id"]


async def _set_canvas(client, topology_id: str, canvas: dict):
    """Read the topology, then PUT a canvas naming the revision read (TOPO-EDIT-7, as
    the editor does); returns the PUT's raw response (callers assert)."""
    read = await client.get(f"/cabling/topologies/{topology_id}")
    read.raise_for_status()
    return await client.put(
        f"/cabling/topologies/{topology_id}",
        json={"canvas_data": canvas, "expected_revision": read.json()["revision"]},
    )


async def _create_connection(client, device_a_id: str, device_b_id: str) -> str:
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


def _reservation_body(device_ids: list[str], topology_id: str | None) -> dict:
    now = datetime.now(timezone.utc)
    body: dict = {
        "device_ids": device_ids,
        "purpose": "live-edit topology integration",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    if topology_id is not None:
        body["topology_id"] = topology_id
    return body


async def _create_reservation(client, device_ids: list[str], topology_id: str | None) -> str:
    resp = await client.post("/reservations/", json=_reservation_body(device_ids, topology_id))
    assert resp.status_code == 201, f"reservation create failed: {resp.status_code}: {resp.text}"
    return resp.json()["id"]


async def test_owner_can_edit_canvas_of_reserved_topology(admin_client, fresh_devices):
    """Owner carve-out: the reservation owner may PUT a canvas change on a topology
    that has their own live reservation.

    Build a connected, reachable topology (real cable between the two devices),
    reserve it, then have the owner re-PUT the canvas with one node moved. The
    reservation lock only blocks *other* users, so the owner's edit returns 200.
    """
    devices = await fresh_devices(2)
    a_id, b_id = devices[0]["id"], devices[1]["id"]

    connection_id = await _create_connection(admin_client, a_id, b_id)
    topology_id = await _create_topology(admin_client)
    reservation_id: str | None = None
    try:
        canvas = _canvas_with_edge(a_id, b_id)
        first = await _set_canvas(admin_client, topology_id, canvas)
        first.raise_for_status()

        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        # Owner re-edits the canvas while the reservation is live: allowed.
        edited = _canvas_with_edge(a_id, b_id)
        # Move a node: a change cabling's save projection keeps (TOPO-STRIP-4), so
        # the lock is consulted and the carve-out is what lets it through. A
        # device field or a device node's label is load-derived and dropped by
        # the projection (issue #1658), so an edit there would never reach the lock.
        edited["nodes"][0]["position"] = {"x": 40, "y": 0}
        resp = await _set_canvas(admin_client, topology_id, edited)
        assert resp.status_code == 200, (
            f"owner carve-out must allow the edit, got {resp.status_code}: {resp.text}"
        )
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{connection_id}")


async def test_non_owner_canvas_edit_of_reserved_topology_is_blocked_409(
    admin_client, user_client, fresh_devices
):
    """The topology creator cannot rewire a topology that a DIFFERENT user holds a
    live reservation on; the cabling reservation lock returns 409.

    Topology RBAC (creator-or-admin) runs before the reservation lock, so the
    lock is only reachable by a non-admin who created the topology. The realistic
    scenario it guards: the intuser creates a shared topology, the admin reserves
    it, and the intuser then tries to change its wiring out from under that live
    reservation. Two ungrouped fresh devices avoid the cross-group cabling guard.
    """
    devices = await fresh_devices(2)
    a_id, b_id = devices[0]["id"], devices[1]["id"]

    connection_id = await _create_connection(admin_client, a_id, b_id)
    # The intuser creates and owns the topology (so it passes the creator RBAC
    # check on edit); the admin owns the live reservation on it.
    topology_id = await _create_topology(user_client)
    reservation_id: str | None = None
    try:
        first = await _set_canvas(user_client, topology_id, _canvas_with_edge(a_id, b_id))
        first.raise_for_status()

        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        # The topology creator (intuser), who does NOT own the reservation, tries
        # to change the wiring: blocked by the reservation lock.
        edited = _canvas_with_edge(a_id, b_id)
        # A node move, for the same reason as the owner test above.
        edited["nodes"][1]["position"] = {"x": 40, "y": 0}
        resp = await _set_canvas(user_client, topology_id, edited)
        assert resp.status_code == 409, (
            f"canvas edit by a non-reservation-owner must 409, got {resp.status_code}: {resp.text}"
        )
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(user_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{connection_id}")


async def test_non_owner_name_only_edit_of_reserved_topology_is_allowed(
    admin_client, user_client, fresh_devices
):
    """A name-only topology edit by the creator during someone else's live
    reservation is not gated: the lock only guards canvas (wiring) changes.

    Same actors as the 409 test (intuser owns the topology, admin owns the
    reservation), but the intuser PUTs a name change with no canvas_data, so
    canvas_changed is false, the lock does not apply, and the edit succeeds.
    """
    devices = await fresh_devices(2)
    a_id, b_id = devices[0]["id"], devices[1]["id"]

    connection_id = await _create_connection(admin_client, a_id, b_id)
    topology_id = await _create_topology(user_client)
    reservation_id: str | None = None
    try:
        first = await _set_canvas(user_client, topology_id, _canvas_with_edge(a_id, b_id))
        first.raise_for_status()

        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        new_name = f"int-renamed-{uuid.uuid4().hex[:8]}"
        resp = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"name": new_name},
        )
        assert resp.status_code == 200, (
            f"name-only edit must not be gated by the reservation lock, "
            f"got {resp.status_code}: {resp.text}"
        )
        assert resp.json()["name"] == new_name
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(user_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{connection_id}")


async def test_patch_device_set_revalidates_topology_and_succeeds_when_connected(
    admin_client, fresh_devices
):
    """Phase 1, happy path: PATCH the reservation's device set on a fully cabled
    topology re-runs the connectivity gate and returns 200.

    The two topology devices are physically cabled, so the validate/internal gate
    passes; adding a third (uncabled) device that is not part of any topology edge
    leaves every edge reachable, so the edit is accepted.
    """
    devices = await fresh_devices(3)
    a_id, b_id, c_id = devices[0]["id"], devices[1]["id"], devices[2]["id"]

    connection_id = await _create_connection(admin_client, a_id, b_id)
    topology_id = await _create_topology(admin_client)
    reservation_id: str | None = None
    try:
        first = await _set_canvas(admin_client, topology_id, _canvas_with_edge(a_id, b_id))
        first.raise_for_status()

        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        new_ids = [a_id, b_id, c_id]
        resp = await admin_client.patch(
            f"/reservations/{reservation_id}",
            json={"device_ids": new_ids},
        )
        assert resp.status_code == 200, (
            f"device-set PATCH on a connected topology must pass the gate, "
            f"got {resp.status_code}: {resp.text}"
        )
        assert sorted(resp.json()["device_ids"]) == sorted(new_ids)
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)
        await admin_client.delete(f"/cabling/connections/{connection_id}")


async def test_patch_device_set_rejected_when_topology_edge_unreachable(
    admin_client, fresh_devices
):
    """Phase 1, gate path: PATCH the reservation's device set when the topology has
    an edge between two uncabled devices is rejected with 400.

    The topology edge a-b has no physical cable, so the validate/internal gate
    reports it unreachable. The reservation is created first while the cable
    exists, then the cable is dropped so the live topology strands an edge; the
    subsequent device-set PATCH must fail the re-validation. This mirrors the
    create-path gate in test_topology_validate_gate.py (which returns 422 on
    create; the PATCH path surfaces the same ValueError as 400).
    """
    devices = await fresh_devices(3)
    a_id, b_id, c_id = devices[0]["id"], devices[1]["id"], devices[2]["id"]

    connection_id: str | None = await _create_connection(admin_client, a_id, b_id)
    topology_id = await _create_topology(admin_client)
    reservation_id: str | None = None
    try:
        first = await _set_canvas(admin_client, topology_id, _canvas_with_edge(a_id, b_id))
        first.raise_for_status()

        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        # Strand the topology edge by removing the only physical cable. The live
        # topology now has an unreachable edge.
        del_resp = await admin_client.delete(f"/cabling/connections/{connection_id}")
        assert del_resp.status_code == 204
        connection_id = None

        # Any change to the device set re-runs the connectivity gate, which now fails.
        resp = await admin_client.patch(
            f"/reservations/{reservation_id}",
            json={"device_ids": [a_id, b_id, c_id]},
        )
        assert resp.status_code == 400, (
            f"device-set PATCH must be rejected when a topology edge is unreachable, "
            f"got {resp.status_code}: {resp.text}"
        )
        detail = resp.json().get("detail", "")
        assert "unreachable" in detail.lower(), (
            f"400 detail must explain the connectivity gate, got: {detail!r}"
        )
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)
        if connection_id:
            await admin_client.delete(f"/cabling/connections/{connection_id}")


async def test_patch_device_set_is_judged_by_the_forks_lines_not_the_topologys(
    admin_client, fresh_devices
):
    """RES-PATCH-8 (issue #2240): the topology's only line lost its cable, and the
    reservation's fork no longer draws that line, so adding a device is accepted."""
    devices = await fresh_devices(3)
    a_id, b_id, c_id = devices[0]["id"], devices[1]["id"], devices[2]["id"]

    connection_id: str | None = await _create_connection(admin_client, a_id, b_id)
    topology_id = await _create_topology(admin_client)
    reservation_id: str | None = None
    try:
        drawn = _canvas_with_edge(a_id, b_id)
        (await _set_canvas(admin_client, topology_id, drawn)).raise_for_status()
        reservation_id = await _create_reservation(admin_client, [a_id, b_id], topology_id)

        del_resp = await admin_client.delete(f"/cabling/connections/{connection_id}")
        assert del_resp.status_code == 204
        connection_id = None
        save = await admin_client.post(
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": {**drawn, "edges": []}},
        )
        assert save.status_code == 200, save.text

        resp = await admin_client.patch(
            f"/reservations/{reservation_id}", json={"device_ids": [a_id, b_id, c_id]}
        )
        assert resp.status_code == 200, resp.text
        assert sorted(resp.json()["device_ids"]) == sorted([a_id, b_id, c_id])
    finally:
        if reservation_id:
            await cancel_reservation_checked(admin_client, reservation_id)
        await delete_topology_checked(admin_client, topology_id)
        if connection_id:
            await admin_client.delete(f"/cabling/connections/{connection_id}")
