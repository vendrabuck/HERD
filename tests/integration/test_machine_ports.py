"""Integration tests for a dynamic instance's ports and a hypervisor's switch device (issue
#2653; INV-DYN-13 to INV-DYN-15, INV-TPL-36, INV-HYP-18 to INV-HYP-20), through the gateway
against the running stack.

- An instance stored through the internal create with two network cards, as execution will
  store one: its ports are read, and cabled to the hypervisor's switch device, as any other
  port; an admin cannot change them; and the device goes with its ports once its cable is
  gone.
- A booked instance of the checked-in mock recipe, which reports no cards: it is created
  without ports, and while execution tracks it the hypervisor keeps its switch device.

Self-seeding, per the integration convention. Teardown removes cables before devices and
ends the reservation before the template and the hypervisor.
"""

import asyncio
import io
import os
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ._device_teardown import delete_device_checked, remove_device_connections
from ._reservation_teardown import cancel_reservation_checked

pytestmark = pytest.mark.asyncio

INTERNAL_TOKEN = os.getenv("INTERNAL_API_TOKEN", "")
_DRIVERS = Path(__file__).resolve().parents[2] / "drivers"
_SECTIONS = [{"name": "S", "fields": [{"key": "note", "label": "Note", "type": "string"}]}]


async def _ok(resp) -> dict:
    assert resp.is_success, (resp.request.method, resp.request.url, resp.status_code, resp.text)
    return resp.json() if resp.content else {}


async def _driver(client, package: str, connection_type: str) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            if (_DRIVERS / package / name).exists():
                tf.add(_DRIVERS / package / name, arcname=name)
    files = {"file": (f"{package}.tar.gz", buf.getvalue(), "application/gzip")}
    data = {"name": f"int-2653-{uuid.uuid4().hex}", "connection_type": connection_type}
    return (await _ok(await client.post("/inventory/drivers", files=files, data=data)))["id"]


async def _template(client, kind: str, **fields) -> dict:
    body = {
        "name": f"int-2653-{kind}-{uuid.uuid4().hex[:8]}",
        "template_type": kind,
        "sections": _SECTIONS,
        "vendor": "IntegrationVendor",
        "model": "Mock2653",
        **fields,
    }
    return await _ok(await client.post("/inventory/templates", json=body))


@pytest.fixture
async def lab(admin_client):
    """A hypervisor that names its switch device, and a dynamic template that names the port
    template of its instances."""
    made: list[str] = []

    async def keep(path: str, row: dict | str) -> str:
        row_id = row if isinstance(row, str) else row["id"]
        made.append(f"{path}/{row_id}")
        return row_id

    l2 = await keep("/inventory/drivers", await _driver(admin_client, "mock_l2", "Layer 2 Switch"))
    recipe = await keep(
        "/inventory/drivers", await _driver(admin_client, "mock_hypervisor", "Hypervisor")
    )
    l2_template = await keep(
        "/inventory/templates", await _template(admin_client, "device", driver_id=l2)
    )
    port_template = await keep("/inventory/templates", await _template(admin_client, "port"))
    body = {
        "name": f"int-2653-bridge-{uuid.uuid4().hex[:8]}",
        "template_id": l2_template,
        "topology_type": "PHYSICAL",
    }
    bridge = (await _ok(await admin_client.post("/inventory/devices", json=body)))["id"]
    await _ok(
        await admin_client.post(
            f"/inventory/devices/{bridge}/ports",
            json={"name": "vm-1/net1", "template_id": port_template},
        )
    )
    secret = {
        "name": f"int-2653-{uuid.uuid4().hex[:8]}",
        "type": "password",
        "data": {"username": "svc", "password": "integration"},
    }
    secret_id = await keep(
        "/secrets/secrets", await _ok(await admin_client.post("/secrets/secrets", json=secret))
    )
    body = {
        "name": f"int-2653-hv-{uuid.uuid4().hex[:8]}",
        "endpoint": "https://mock-hv.example:8006",
        "hypervisor_type": "mock",
        "secret_id": secret_id,
        "switch_device_id": bridge,
    }
    hypervisor = await _ok(await admin_client.post("/inventory/hypervisors", json=body))
    await keep("/inventory/hypervisors", hypervisor)
    refs = {"driver_id": recipe, "hypervisor_id": hypervisor["id"]}
    template = await _template(admin_client, "dynamic", port_template_id=port_template, **refs)
    await keep("/inventory/templates", template)
    yield {"bridge": bridge, "hypervisor": hypervisor, "template": template, "ports": port_template}
    for path in reversed(made):
        resp = await admin_client.delete(path)
        assert resp.status_code in (204, 404), (path, resp.status_code, resp.text)
        if path.startswith("/inventory/hypervisors"):
            # Nothing names the bridge now.
            await delete_device_checked(admin_client, bridge)


async def test_an_instances_cards_are_cabled_like_any_port(admin_client, lab):
    if not INTERNAL_TOKEN:
        pytest.skip("INTERNAL_API_TOKEN not available; cannot drive the internal route")
    headers = {"X-Internal-Token": INTERNAL_TOKEN}
    body = {
        "template_id": lab["template"]["id"],
        "reservation_id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
        "ports": [{"name": "net1"}, {"name": "net2"}],
    }
    url = "/inventory/devices/internal"
    machine = await _ok(await admin_client.post(url, json=body, headers=headers))
    try:
        assert machine["port_count"] == 2
        again = await _ok(await admin_client.post(url, json=body, headers=headers))
        assert (again["id"], again["port_count"]) == (machine["id"], 2)
        path = f"/inventory/devices/{machine['id']}"
        ports = await _ok(await admin_client.get(f"{path}/ports"))
        assert sorted(port["name"] for port in ports) == ["net1", "net2"]
        assert {port["template_id"] for port in ports} == {lab["ports"]}

        card = {"name": "net3", "template_id": lab["ports"]}
        refused = await admin_client.post(f"{path}/ports", json=card)
        assert refused.status_code == 409, refused.text
        refused = await admin_client.delete(f"/inventory/ports/{ports[0]['id']}")
        assert refused.status_code == 409, refused.text
        assert "its recipe reported" in refused.json()["detail"]

        # The instance and the bridge are both in "No Pool", so the ordinary route takes it.
        cable = {
            "device_a_id": machine["id"],
            "port_a": "net1",
            "device_b_id": lab["bridge"],
            "port_b": "vm-1/net1",
        }
        await _ok(await admin_client.post("/cabling/connections", json=cable))
        refused = await admin_client.delete(path)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"]["error"] == "device_cabled"
        assert await remove_device_connections(admin_client, machine["id"]) == 1
        gone = await admin_client.delete(f"{path}/internal", headers=headers)
        assert gone.status_code == 204, gone.text
        assert await _ok(await admin_client.get(f"{path}/ports")) == []
        for port in ports:
            read = await admin_client.get(f"/inventory/ports/{port['id']}")
            assert read.status_code == 404
    finally:
        await delete_device_checked(admin_client, machine["id"])


async def test_a_named_switch_device_is_held(admin_client, lab):
    """By the hypervisor, and its type with it."""
    resp = await admin_client.delete(f"/inventory/devices/{lab['bridge']}")
    assert resp.status_code == 409, resp.text
    name = lab["hypervisor"]["name"]
    assert resp.json()["detail"] == (
        f"Cannot delete device: hypervisor '{name}' names it as its switch"
    )
    body = {"name": f"second-{uuid.uuid4().hex[:8]}", "switch_device_id": lab["bridge"]}
    keys = ("endpoint", "hypervisor_type", "secret_id")
    body |= {key: lab["hypervisor"][key] for key in keys}
    resp = await admin_client.post("/inventory/hypervisors", json=body)
    assert resp.status_code == 409, resp.text


@pytest.mark.timeout(180)
async def test_a_live_instance_keeps_its_hypervisors_switch_device(admin_client, lab):
    now = datetime.now(timezone.utc)
    booking = {
        "device_ids": [],
        "purpose": "a hypervisor keeps its switch device",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "dynamic_requests": [{"template_id": lab["template"]["id"]}],
    }
    booked = await _ok(await admin_client.post("/reservations/", json=booking))
    path = f"/inventory/hypervisors/{lab['hypervisor']['id']}"
    device_id = None
    try:
        for _ in range(60):
            read = await _ok(await admin_client.get(f"/reservations/{booked['id']}"))
            if read["status"] == "ACTIVE":
                break
            await asyncio.sleep(1)
        assert read["status"] == "ACTIVE", read
        (device_id,) = read["device_ids"]
        machine = await _ok(await admin_client.get(f"/inventory/devices/{device_id}"))
        # The mock recipe reports no cards.
        assert machine["port_count"] == 0
        resp = await admin_client.put(path, json={"switch_device_id": None})
        assert resp.status_code == 409, resp.text
        assert "still tracks an instance on it" in resp.json()["detail"]
        kept = await _ok(await admin_client.put(path, json={"description": "kept"}))
        assert kept["switch_device_id"] == lab["bridge"]
    finally:
        await cancel_reservation_checked(admin_client, booked["id"])
        for _ in range(60):
            if device_id is None:
                break
            if (await admin_client.get(f"/inventory/devices/{device_id}")).status_code == 404:
                break
            await asyncio.sleep(1)
    for _ in range(30):
        resp = await admin_client.put(path, json={"switch_device_id": None})
        if resp.status_code == 200:
            break
        await asyncio.sleep(1)
    assert (resp.status_code, resp.json()["switch_device_id"]) == (200, None), resp.text
