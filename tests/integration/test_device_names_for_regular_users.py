"""The reads a regular user's reservation screens name devices from (issue #2141).

Against a running stack: a regular user owns a reservation of a DUT that a device group
shows them, beside a switch granted to them through the same group, and the DUT is cabled
to that switch and to a second switch they are not granted. The screens' shared name
source (`useDeviceNames`, RES-VIEW-5) walks the device list, which for a non-admin holds
DUTs only (INV-VIS-4), and completes it with one batch read of the ids it lacks, which
applies the caller's visibility with no DUT filter (INV-BATCH-4). This test drives those
exact reads as the user: the list names the DUT and not the granted switch; the batch
names the granted switch and leaves out the switch they may not see, so the screens say
`Hidden device` for it and nothing names it; the user's calendar holds their reservation
(RES-CAL-3), whose devices the two reads name; and the cable list the Inventory tab's
`Connected To` column reads hands the user both far ends by id, the second one a switch
no read of theirs names (the reservation-scoped name for it is not built yet).

Self-seeding: a mock L1 driver and template, the two switches, the DUT (through
`fresh_devices`), the cables, and then a user group holding the session's non-admin user
and a device group granting it the DUT and the first switch (cabling refuses a cable
between devices of different device groups, so the grant comes after the cables).
Teardown follows the contract: the reservation is cancelled first, and every device goes
through `delete_device_checked`, which removes its cables first.
"""

import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ._device_teardown import delete_device_checked

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


@pytest.fixture
async def two_switches(admin_client):
    """Two mock L1 switches with their own driver and template, deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    driver = template = None
    switches: list[dict] = []
    try:
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        data = {
            "name": f"int-2141-l1-{suffix}",
            "connection_type": "Layer 1 Switch",
            "description": "device names integration mock L1 driver",
        }
        resp = await admin_client.post("/inventory/drivers", files=files, data=data)
        resp.raise_for_status()
        driver = resp.json()
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-2141-l1-tmpl-{suffix}",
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
        for role in ("granted", "ungranted"):
            resp = await admin_client.post(
                "/inventory/devices",
                json={
                    "name": f"int-2141-{role}-sw-{suffix}",
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                    "status": "AVAILABLE",
                    "field_data": {"model": "test"},
                },
            )
            resp.raise_for_status()
            switches.append(resp.json())
        yield switches[0], switches[1]
    finally:
        for switch in switches:
            await delete_device_checked(admin_client, switch["id"])
        if template:
            await admin_client.delete(f"/inventory/templates/{template['id']}")
        if driver:
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture
async def grant_to_user(admin_client, user_client):
    """A call that shows the given devices to the session's non-admin user through a
    device group; the groups are deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    me = await user_client.get("/auth/me")
    me.raise_for_status()
    assert me.json()["role"] == "user"
    made: dict[str, str] = {}

    async def grant(device_ids: list[str]) -> None:
        resp = await admin_client.post(
            "/auth/groups", json={"name": f"int-2141-ug-{suffix}", "description": "names"}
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
            json={"name": f"int-2141-dg-{suffix}", "description": "names"},
        )
        resp.raise_for_status()
        made["device_group"] = resp.json()["id"]
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/devices/bulk",
            json={"device_ids": device_ids},
        )
        resp.raise_for_status()
        resp = await admin_client.post(
            f"/inventory/device-groups/{made['device_group']}/permissions/bulk",
            json={"user_group_ids": [made["user_group"]]},
        )
        resp.raise_for_status()

    try:
        yield grant
    finally:
        if "device_group" in made:
            await admin_client.delete(f"/inventory/device-groups/{made['device_group']}")
        if "user_group" in made:
            await admin_client.delete(f"/auth/groups/{made['user_group']}")


async def _cable(admin_client, dut_id: str, dut_port: str, switch_id: str, switch_port: str):
    resp = await admin_client.post(
        "/cabling/connections",
        json={
            "device_a_id": dut_id,
            "port_a": dut_port,
            "device_b_id": switch_id,
            "port_b": switch_port,
            "connection_type": "L1",
        },
    )
    assert resp.status_code in (200, 201), resp.text


async def _walk_names(client) -> dict[str, str]:
    """The device list, every page, as the shared name source walks it."""
    names: dict[str, str] = {}
    skip = 0
    while True:
        resp = await client.get("/inventory/devices", params={"skip": skip, "limit": 500})
        resp.raise_for_status()
        items = resp.json()["items"]
        names.update({d["id"]: d["name"] for d in items})
        if len(items) < 500:
            return names
        skip += 500


async def _batch_names(client, ids: list[str]) -> dict[str, str]:
    resp = await client.post("/inventory/devices/batch", json={"device_ids": ids})
    assert resp.status_code == 200, resp.text
    return {d["id"]: d["name"] for d in resp.json()["items"]}


@pytest.mark.timeout(90)
async def test_a_regular_users_reads_name_their_granted_switch_and_not_the_one_they_may_not_see(
    admin_client, user_client, fresh_devices, two_switches, grant_to_user
):
    (dut,) = await fresh_devices(1)
    granted, ungranted = two_switches
    await _cable(admin_client, dut["id"], "eth0", granted["id"], "p1")
    await _cable(admin_client, dut["id"], "eth1", ungranted["id"], "p1")
    await grant_to_user([dut["id"], granted["id"]])

    reservation_id = None
    try:
        # Scheduled two days ahead: created PENDING, nothing provisioned.
        start = datetime.now(timezone.utc) + timedelta(days=2)
        end = start + timedelta(hours=1)
        resp = await user_client.post(
            "/reservations/",
            json={
                "device_ids": [dut["id"]],
                "purpose": "device names integration",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
            },
        )
        assert resp.status_code == 201, resp.text
        reservation_id = resp.json()["id"]

        # The list: the DUT only, never a switch, granted or not (INV-VIS-4).
        walked = await _walk_names(user_client)
        assert walked.get(dut["id"]) == dut["name"]
        assert granted["id"] not in walked
        assert ungranted["id"] not in walked

        # The user's calendar holds their reservation, and the two reads name its device.
        resp = await user_client.get(
            "/reservations/calendar",
            params={
                "range_start": (start - timedelta(hours=1)).isoformat(),
                "range_end": (end + timedelta(hours=1)).isoformat(),
            },
        )
        resp.raise_for_status()
        mine = [r for r in resp.json() if r["id"] == reservation_id]
        assert len(mine) == 1
        assert mine[0]["device_ids"] == [dut["id"]]

        # The Inventory tab's Connected To column: the cables of the DUT, each far end
        # handed over by id.
        resp = await user_client.get(
            "/cabling/connections", params={"device_id": dut["id"], "limit": 500}
        )
        resp.raise_for_status()
        far_ends = {
            c["device_b_id"] if c["device_a_id"] == dut["id"] else c["device_a_id"]
            for c in resp.json()["items"]
        }
        assert far_ends == {granted["id"], ungranted["id"]}

        # The shared source asks the batch read for exactly what the list lacks: it
        # names the granted switch and leaves out the switch the user may not see.
        lacking = sorted(far_ends - walked.keys())
        assert lacking == sorted([granted["id"], ungranted["id"]])
        named = await _batch_names(user_client, lacking)
        assert named == {granted["id"]: granted["name"]}

        # The same switch, read one by one, is visible and hidden the same way: the
        # batch names nothing the user could not read alone.
        assert (await user_client.get(f"/inventory/devices/{granted['id']}")).status_code == 200
        hidden = await user_client.get(f"/inventory/devices/{ungranted['id']}")
        assert hidden.status_code == 404, hidden.text

        # An admin's batch names both, so an admin's screens name every device that exists.
        assert await _batch_names(admin_client, lacking) == {
            granted["id"]: granted["name"],
            ungranted["id"]: ungranted["name"],
        }
    finally:
        if reservation_id:
            resp = await user_client.delete(f"/reservations/{reservation_id}")
            assert resp.status_code in (200, 204, 409), resp.text
