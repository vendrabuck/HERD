"""A non-admin owner reads the NAME of the switch their wiring is on (issue #2139).

Against a running stack: a regular user reserves two DUTs a device group shows them,
cabled through a mock L1 switch the user cannot see (inventory's device list gives a
non-admin visible DUTs only, so before #2139 the Wiring tab could only show 8
characters of the switch's id). Activation wires the switch; the owner's
`GET /reservations/{id}/wiring-status` carries the switch's name on its row
(WIRE-STATUS-11), and so does an admin's. After the reservation is cancelled, its
wiring released, and the switch deleted from inventory, the same read still answers
200 and the row's `switch_name` is null (WIRE-STATUS-12).

Self-seeding: the mock L1 driver and template, the switch, the two DUTs (through
`fresh_devices`), and, after the cables, a user group holding the session's non-admin
user and a device group granting it the two DUTs. Teardown follows the contract: the
reservation is cancelled before the topology is deleted, and every device goes through
`delete_device_checked`, which removes its cables first.
"""

import asyncio
import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ._device_teardown import delete_device_checked
from ._topology_teardown import delete_topology_checked

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


@pytest.fixture
async def l1_switch(admin_client):
    """A mock L1 switch with its own driver and template; deleted unless the test did."""
    suffix = uuid.uuid4().hex[:8]
    driver = template = switch = None
    try:
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        data = {
            "name": f"int-names-l1-{suffix}",
            "connection_type": "Layer 1 Switch",
            "description": "switch name integration mock L1 driver",
        }
        resp = await admin_client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-names-l1-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "IntegrationVendor",
                "model": "MockL1Switch",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        resp.raise_for_status()
        template = resp.json()
        resp = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-names-core-sw-{suffix}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        resp.raise_for_status()
        switch = resp.json()
        yield switch
    finally:
        if switch:
            await delete_device_checked(admin_client, switch["id"])
        if template:
            await admin_client.delete(f"/inventory/templates/{template['id']}")
        if driver:
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture
async def duts_and_grant(admin_client, user_client, fresh_devices):
    """Two fresh DUTs, and a call that shows them to the session's non-admin user
    through a device group. The call comes after the cables: cabling refuses a cable
    between devices of different device groups (TOPO-BOUND), and the switch stays in
    none the user is granted."""
    duts = await fresh_devices(2)
    suffix = uuid.uuid4().hex[:8]
    me = await user_client.get("/auth/me")
    me.raise_for_status()
    assert me.json()["role"] == "user"
    made: dict[str, str] = {}

    async def grant() -> None:
        resp = await admin_client.post(
            "/auth/groups", json={"name": f"int-names-ug-{suffix}", "description": "names"}
        )
        resp.raise_for_status()
        made["user_group"] = resp.json()["id"]
        resp = await admin_client.post(
            f"/auth/groups/{made['user_group']}/members/bulk",
            json={"user_ids": [me.json()["id"]]},
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            "/inventory/device-groups",
            json={"name": f"int-names-dg-{suffix}", "description": "names"},
        )
        resp.raise_for_status()
        made["device_group"] = resp.json()["id"]
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/devices/bulk",
            json={"device_ids": [d["id"] for d in duts]},
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/permissions/bulk",
            json={"user_group_ids": [made["user_group"]]},
        )
        resp.raise_for_status()

    try:
        yield duts, grant
    finally:
        if "device_group" in made:
            await admin_client.delete(f"/inventory/device-groups/{made['device_group']}")
        if "user_group" in made:
            await admin_client.delete(f"/auth/groups/{made['user_group']}")


async def _cable(admin_client, dut_id: str, switch_id: str, switch_port: str) -> dict:
    resp = await admin_client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": "eth0",
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


def _canvas_edge(a_id: str, b_id: str) -> dict:
    return {
        "nodes": [
            {"id": "nA", "data": {"device": {"id": a_id}}},
            {"id": "nB", "data": {"device": {"id": b_id}}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "nA",
                "target": "nB",
                "data": {"layer": "L1", "isProposal": False},
            }
        ],
    }


async def _status(client, reservation_id: str) -> dict:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _poll_status(client, reservation_id: str, predicate, *, timeout: float = 25.0):
    """The first wiring status `predicate` accepts, or None on timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await _status(client, reservation_id)
        if predicate(status):
            return status
        await asyncio.sleep(0.5)
    return None


@pytest.mark.timeout(120)
async def test_a_non_admin_owner_reads_the_switch_name_and_a_deleted_switch_reads_null(
    admin_client, user_client, l1_switch, duts_and_grant
):
    (dut_a, dut_b), grant = duts_and_grant
    switch = l1_switch
    await _cable(admin_client, dut_a["id"], switch["id"], "p1")
    await _cable(admin_client, dut_b["id"], switch["id"], "p2")
    await grant()

    # The case broken before #2139: the owner may read the DUTs and not the switch, so
    # the browser's name map never had the switch's name. The switch is proved hidden
    # by its own read, which answers a device the caller may not see as an unknown one
    # (INV-VIS-6), so the proof does not depend on how the device list pages.
    listed = await user_client.get("/inventory/devices", params={"limit": 200})
    listed.raise_for_status()
    listed_ids = {d["id"] for d in listed.json()["items"]}
    assert {dut_a["id"], dut_b["id"]} <= listed_ids
    hidden = await user_client.get(f"/inventory/devices/{switch['id']}")
    assert hidden.status_code == 404, hidden.text
    assert hidden.json()["detail"] == "Device not found"
    topology_id = reservation_id = None
    try:
        resp = await user_client.post(
            "/cabling/topologies", json={"name": f"int-names-{uuid.uuid4().hex[:8]}"}
        )
        resp.raise_for_status()
        topology_id = resp.json()["id"]
        resp = await user_client.put(
            f"/cabling/topologies/{topology_id}",
            json={"canvas_data": _canvas_edge(dut_a["id"], dut_b["id"])},
        )
        resp.raise_for_status()
        now = datetime.now(timezone.utc)
        resp = await user_client.post(
            "/reservations/",
            json={
                "device_ids": [dut_a["id"], dut_b["id"]],
                "topology_id": topology_id,
                "purpose": "switch name integration",
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        reservation_id = resp.json()["id"]

        wired = await _poll_status(
            user_client,
            reservation_id,
            lambda s: any(c["status"] == "ACTIVE" for c in s["connections"]),
        )
        assert wired is not None, "activation never wired the switch"
        rows = [c for c in wired["connections"] if c["switch_device_id"] == switch["id"]]
        assert rows, wired
        assert {c["layer"] for c in rows} == {"l1"}
        assert {c["switch_name"] for c in rows} == {switch["name"]}

        # An admin reads the same name on the same rows.
        admin_view = await _status(admin_client, reservation_id)
        assert {
            c["switch_name"]
            for c in admin_view["connections"]
            if c["switch_device_id"] == switch["id"]
        } == {switch["name"]}

        # Cancel, wait for the release to finish on the switch, then delete the
        # switch (its cables first, through the checked delete).
        resp = await user_client.delete(f"/reservations/{reservation_id}")
        assert resp.status_code in (200, 204), resp.text
        released = await _poll_status(
            user_client,
            reservation_id,
            lambda s: s["connections"] and all(c["status"] == "RELEASED" for c in s["connections"]),
        )
        assert released is not None, "the cancel never released the cross-connect"
        await delete_device_checked(admin_client, switch["id"])
        gone = await admin_client.get(f"/inventory/devices/{switch['id']}")
        assert gone.status_code == 404

        after = await _status(user_client, reservation_id)
        rows = [c for c in after["connections"] if c["switch_device_id"] == switch["id"]]
        assert rows, after
        assert all(c["switch_name"] is None for c in rows)
        assert all(c["status"] == "RELEASED" for c in rows)
    finally:
        if reservation_id:
            await user_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
