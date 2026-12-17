"""Integration: two reservations share one recorded trunk, and no wiring call names it
(ADR 0019 phase 1, BB-SHARE-1 and BB-PROT-2 to BB-PROT-4; WIRE-PROT-3 and WIRE-PROT-6).

Two Layer 2 switches running the checked-in mock L2 driver are joined by one cable
marked `shared`. Reservation one wires a device on the first switch to a device on the
second; reservation two does the same with two other devices on two other ports. Both
fork saves are accepted (a shared cable is not claimed), each reservation's two access
ports join its VLAN, the two VLAN numbers differ, and no execution run of either
reservation, at activation, save, or teardown, names a trunk port, because both trunk
ends are protected ports that never join a VLAN.

Needs a running stack with NATS reachable from the host, and the cabling half of ADR
0019 phase 1 (the `sharing` field on a connection and `GET /internal/protected-ports`):
without it the second save is refused 409 and execution defers wiring, so the test
fails until that half is on main.
"""

import asyncio
import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked
from ._nats_helpers import probe_nats
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

_MOCK_L2_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l2"
TRUNK = "48"


def _tarball(driver_dir: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(driver_dir / name, arcname=name)
    return buf.getvalue()


@pytest.fixture(scope="session")
async def backbone_switch_template(base_url, admin_token):
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as client:
        files = {"file": ("mock_l2.tar.gz", _tarball(_MOCK_L2_DIR), "application/gzip")}
        data = {
            "name": f"mock-l2-backbone-{uuid.uuid4().hex[:8]}",
            "connection_type": "Layer 2 Switch",
            "description": "Shared trunk integration mock L2 switch driver",
        }
        resp = await client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        payload = {
            "name": f"mock-l2-backbone-tmpl-{uuid.uuid4().hex[:8]}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "IntegrationVendor",
            "model": "MockL2SwitchBackbone",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        }
        resp = await client.post("/inventory/templates", json=payload)
        resp.raise_for_status()
        template = resp.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")
        await client.delete(f"/inventory/drivers/{driver['id']}")


async def _create_switch(client, template_id: str) -> dict:
    resp = await client.post(
        "/inventory/devices",
        json={
            "name": f"mock-l2-backbone-sw-{uuid.uuid4().hex[:8]}",
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _connect(client, a_id, a_port, b_id, b_port, **extra) -> dict:
    resp = await client.post(
        "/cabling/connections",
        json={
            "device_a_id": a_id,
            "port_a": a_port,
            "device_b_id": b_id,
            "port_b": b_port,
            "connection_type": "L1",
            **extra,
        },
    )
    assert resp.status_code == 201, resp.text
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


async def _create_topology(client) -> str:
    resp = await client.post(
        "/cabling/topologies", json={"name": f"int-backbone-{uuid.uuid4().hex[:8]}"}
    )
    resp.raise_for_status()
    topology_id = resp.json()["id"]
    put = await client.put(
        f"/cabling/topologies/{topology_id}", json={"canvas_data": {"nodes": [], "edges": []}}
    )
    put.raise_for_status()
    return topology_id


async def _reserve(client, device_ids: list[str], topology_id: str) -> str:
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": device_ids,
            "purpose": "Shared trunk integration test",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
            "topology_id": topology_id,
        },
    )
    resp.raise_for_status()
    return resp.json()["id"]


async def _poll_active(client, reservation_id: str, *, timeout: float = 15.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/reservations/{reservation_id}")
        if resp.status_code == 200 and resp.json().get("status") == "ACTIVE":
            return True
        await asyncio.sleep(0.5)
    return False


async def _runs(client, reservation_id: str) -> list[dict]:
    resp = await client.get(
        "/execution/runs", params={"reservation_id": reservation_id, "limit": 300}
    )
    assert resp.status_code == 200, resp.text
    return resp.json().get("items", [])


async def _poll_join(client, reservation_id, switch_id, port, *, timeout=25.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for run in await _runs(client, reservation_id):
            if (
                run["action"] == "add_to_vlan"
                and run["status"] == "SUCCESS"
                and run["device_id"] == switch_id
                and run.get("port_a") == port
            ):
                return True
        await asyncio.sleep(0.5)
    return False


async def _poll_leave(client, reservation_id, switch_id, port, *, timeout=25.0) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        for run in await _runs(client, reservation_id):
            if (
                run["action"] == "remove_from_vlan"
                and run["status"] == "SUCCESS"
                and run["device_id"] == switch_id
                and run.get("port_a") == port
            ):
                return True
        await asyncio.sleep(0.5)
    return False


def _names_trunk(run: dict, trunk_switches: set[str]) -> bool:
    return run["device_id"] in trunk_switches and TRUNK in (run.get("port_a"), run.get("port_b"))


async def _l2_vlans(client, reservation_id) -> set:
    resp = await client.get(f"/reservations/{reservation_id}/wiring-status")
    assert resp.status_code == 200, resp.text
    rows = [r for r in resp.json()["connections"] if r.get("layer") == "l2"]
    assert all(r.get("port") != TRUNK for r in rows), rows
    return {r.get("vlan") for r in rows if r.get("status") == "ACTIVE"}


async def test_two_reservations_share_a_trunk_and_no_call_names_its_ports(
    admin_client, fresh_devices, backbone_switch_template
):
    nats_err = await probe_nats()
    if nats_err:
        pytest.skip(nats_err)
    dut_a, dut_b, dut_c, dut_d = await fresh_devices(4)
    s1 = await _create_switch(admin_client, backbone_switch_template["id"])
    s2 = await _create_switch(admin_client, backbone_switch_template["id"])
    switches = {s1["id"], s2["id"]}
    connections: list[dict] = []
    reservations: list[str] = []
    topologies: list[str] = []
    reservations_ended = False
    try:
        connections.append(
            await _connect(admin_client, s1["id"], TRUNK, s2["id"], TRUNK, sharing="shared")
        )
        assert connections[0].get("sharing") == "shared", connections[0]
        connections.append(await _connect(admin_client, dut_a["id"], "eth0", s1["id"], "1"))
        connections.append(await _connect(admin_client, dut_b["id"], "eth0", s2["id"], "1"))
        connections.append(await _connect(admin_client, dut_c["id"], "eth0", s1["id"], "2"))
        connections.append(await _connect(admin_client, dut_d["id"], "eth0", s2["id"], "2"))

        pairs = [(dut_a, dut_b, "1"), (dut_c, dut_d, "2")]
        for left, right, _port in pairs:
            topologies.append(await _create_topology(admin_client))
            reservations.append(
                await _reserve(admin_client, [left["id"], right["id"]], topologies[-1])
            )
            assert await _poll_active(admin_client, reservations[-1]), "never activated"
        for rid, (left, right, _port) in zip(reservations, pairs, strict=True):
            saved = await admin_client.post(
                f"/reservations/{rid}/fork/save",
                json={"canvas_data": _canvas_edge(left["id"], right["id"])},
            )
            assert saved.status_code == 200, saved.text

        for rid, (_left, _right, port) in zip(reservations, pairs, strict=True):
            for switch_id in (s1["id"], s2["id"]):
                assert await _poll_join(admin_client, rid, switch_id, port), (rid, switch_id)

        vlans = [await _l2_vlans(admin_client, rid) for rid in reservations]
        assert all(len(v) == 1 for v in vlans), vlans
        assert vlans[0] != vlans[1], "each reservation has its own VLAN across the trunk"

        for rid in reservations:
            named = [r for r in await _runs(admin_client, rid) if _names_trunk(r, switches)]
            assert named == [], f"a wiring call named a trunk port: {named}"

        # The terminal teardown removes each access port from its VLAN, and still names
        # no trunk port.
        for rid in reservations:
            cancelled = await admin_client.delete(f"/reservations/{rid}")
            assert cancelled.status_code in (200, 204), cancelled.text
        for rid, (_left, _right, port) in zip(reservations, pairs, strict=True):
            for switch_id in (s1["id"], s2["id"]):
                assert await _poll_leave(admin_client, rid, switch_id, port), (rid, switch_id)
            named = [r for r in await _runs(admin_client, rid) if _names_trunk(r, switches)]
            assert named == [], f"teardown named a trunk port: {named}"
        reservations_ended = True
    finally:
        if not reservations_ended:
            for rid in reservations:
                await admin_client.delete(f"/reservations/{rid}")
        for topology_id in topologies:
            await delete_topology_checked(admin_client, topology_id)
        for conn in connections:
            await admin_client.delete(f"/cabling/connections/{conn['id']}")
        for switch in (s1, s2):
            await delete_device_checked(admin_client, switch["id"])
