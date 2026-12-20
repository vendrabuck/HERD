"""The reads a regular user's reservation screens name devices from (issue #2141).

Against a running stack: a regular user owns reservations of a DUT that a device group
shows them, beside a switch granted to them through the same group, and the DUT is cabled
to that switch, to a second switch they are not granted, and to a second DUT they are not
granted. The screens' shared name source (`useDeviceNames`, RES-VIEW-5) walks the device
list, which for a non-admin holds DUTs only (INV-VIS-4), and completes it with one batch
read of the ids it lacks, which applies the caller's visibility with no DUT filter
(INV-BATCH-4). This test drives those exact reads as the user: the list names the DUT and
not the granted switch; the batch names the granted switch and leaves out the two devices
they may not see; the user's calendar holds their reservation (RES-CAL-3); the cable list
the Inventory tab's `Connected To` column reads hands the user every far end by id. The
reservation-scoped read of the DUT's cable far ends (RES-VIEW-9) names nothing while the
booking does not hold its devices (PENDING, and CANCELLED once cancelled); on a booking
that holds them it names both switches, the second one a switch no other read of theirs
names, and leaves out the second DUT, while every hidden device stays as hidden from
them as before. A second test pins that the scoped read tells a user who does not own
the reservation nothing, in a status in which the owner reads names.

Self-seeding: a mock L1 driver and template, the two switches, the two DUTs (through
`fresh_devices`), the cables, and then a user group holding the session's non-admin user
and a device group granting it the first DUT and the first switch (cabling refuses a
cable between devices of different device groups, so the grant comes after the cables).
Teardown follows the contract: each reservation is cancelled first, and every device goes
through `delete_device_checked`, which removes its cables first.
"""

import asyncio
import io
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ._device_teardown import delete_device_checked

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"

# How long a reservation that starts now may take to leave PENDING_PROVISION.
ACTIVE_POLL_SECONDS = 30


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


async def _book(client, device_id: str, start: datetime, purpose: str) -> str:
    resp = await client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": purpose,
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _wait_held(client, reservation_id: str) -> str:
    """The owner's read of a booking that starts now, once it has left
    PENDING_PROVISION (or the last status seen when the time ran out)."""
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


async def _cancel(client, reservation_id: str) -> None:
    resp = await client.delete(f"/reservations/{reservation_id}")
    assert resp.status_code in (200, 204, 409), resp.text


@pytest.mark.timeout(120)
async def test_a_regular_users_reads_name_the_granted_switch_and_the_one_they_may_not_see(
    admin_client, user_client, fresh_devices, two_switches, grant_to_user
):
    dut, other_dut = await fresh_devices(2)
    granted, ungranted = two_switches
    await _cable(admin_client, dut["id"], "eth0", granted["id"], "p1")
    await _cable(admin_client, dut["id"], "eth1", ungranted["id"], "p1")
    await _cable(admin_client, dut["id"], "eth2", other_dut["id"], "eth2")
    await grant_to_user([dut["id"], granted["id"]])

    future_id = held_id = None
    try:
        # Scheduled two days ahead: created PENDING, nothing held.
        start = datetime.now(timezone.utc) + timedelta(days=2)
        end = start + timedelta(hours=1)
        future_id = await _book(user_client, dut["id"], start, "device names integration")

        # The list: the DUT only, never a switch, granted or not (INV-VIS-4).
        walked = await _walk_names(user_client)
        assert walked.get(dut["id"]) == dut["name"]
        assert granted["id"] not in walked
        assert ungranted["id"] not in walked
        assert other_dut["id"] not in walked

        # The user's calendar holds their reservation, and the two reads name its device.
        resp = await user_client.get(
            "/reservations/calendar",
            params={
                "range_start": (start - timedelta(hours=1)).isoformat(),
                "range_end": (end + timedelta(hours=1)).isoformat(),
            },
        )
        resp.raise_for_status()
        mine = [r for r in resp.json() if r["id"] == future_id]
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
        assert far_ends == {granted["id"], ungranted["id"], other_dut["id"]}

        # The shared source asks the batch read for exactly what the list lacks: it
        # names the granted switch and leaves out the two devices the user may not see.
        lacking = sorted(far_ends - walked.keys())
        assert lacking == sorted([granted["id"], ungranted["id"], other_dut["id"]])
        named = await _batch_names(user_client, lacking)
        assert named == {granted["id"]: granted["name"]}

        # The same switch, read one by one, is visible and hidden the same way: the
        # batch names nothing the user could not read alone.
        assert (await user_client.get(f"/inventory/devices/{granted['id']}")).status_code == 200
        for hidden_id in (ungranted["id"], other_dut["id"]):
            hidden = await user_client.get(f"/inventory/devices/{hidden_id}")
            assert hidden.status_code == 404, hidden.text

        # An admin's batch names all three, so an admin's screens name every device that
        # exists.
        assert await _batch_names(admin_client, lacking) == {
            granted["id"]: granted["name"],
            ungranted["id"]: ungranted["name"],
            other_dut["id"]: other_dut["name"],
        }

        # The reservation-scoped read (RES-VIEW-9) on the booking that does not yet hold
        # its devices: no names, and the same once it is cancelled.
        future_path = f"/reservations/{future_id}/devices/{dut['id']}/cable-peer-names"
        resp = await user_client.get(future_path)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"reservation_id": future_id, "device_id": dut["id"], "peers": []}
        await _cancel(user_client, future_id)
        resp = await user_client.get(future_path)
        assert resp.status_code == 200, resp.text
        assert resp.json()["peers"] == []
        future_id = None

        # A booking that starts now holds its devices: the scoped read names the two
        # switches at the far ends of the DUT's cables, by name only, and leaves out the
        # far end that is a DUT.
        held_id = await _book(
            user_client, dut["id"], datetime.now(timezone.utc), "device names, held"
        )
        assert await _wait_held(user_client, held_id) == "ACTIVE"
        held_path = f"/reservations/{held_id}/devices/{dut['id']}/cable-peer-names"
        resp = await user_client.get(held_path)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "reservation_id": held_id,
            "device_id": dut["id"],
            "peers": sorted(
                [
                    {"device_id": granted["id"], "name": granted["name"]},
                    {"device_id": ungranted["id"], "name": ungranted["name"]},
                ],
                key=lambda p: p["device_id"],
            ),
        }
        assert other_dut["name"] not in resp.text

        # Visibility did not widen: each hidden device is still a 404 one by one, still
        # out of the batch, and still out of the list.
        for hidden_id in (ungranted["id"], other_dut["id"]):
            assert (await user_client.get(f"/inventory/devices/{hidden_id}")).status_code == 404
            assert hidden_id not in await _batch_names(user_client, [hidden_id])
            assert hidden_id not in await _walk_names(user_client)

        # A device the reservation does not hold is refused, and names nothing.
        resp = await user_client.get(
            f"/reservations/{held_id}/devices/{ungranted['id']}/cable-peer-names"
        )
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Device not in this reservation"}

        # Once cancelled, the booking no longer holds its devices: no names.
        await _cancel(user_client, held_id)
        resp = await user_client.get(held_path)
        assert resp.status_code == 200, resp.text
        assert resp.json()["peers"] == []
        held_id = None
    finally:
        for reservation_id in (future_id, held_id):
            if reservation_id:
                await _cancel(user_client, reservation_id)


@pytest.mark.timeout(120)
async def test_the_cable_peer_names_read_tells_anyone_else_nothing(
    admin_client, user_client, fresh_devices, two_switches
):
    """RES-VIEW-9: the scoped read answers the reservation's owner or an admin. On an
    admin's booking that holds its devices, the session's regular user gets the 404 an
    unknown reservation gets, the same body, and no name; the admin owner reads it."""
    (dut,) = await fresh_devices(1)
    switch, _ = two_switches
    await _cable(admin_client, dut["id"], "eth0", switch["id"], "p1")

    reservation_id = None
    try:
        reservation_id = await _book(
            admin_client, dut["id"], datetime.now(timezone.utc), "device names, admin owner"
        )
        assert await _wait_held(admin_client, reservation_id) == "ACTIVE"
        path = f"/reservations/{reservation_id}/devices/{dut['id']}/cable-peer-names"

        foreign = await user_client.get(path)
        unknown = await user_client.get(
            f"/reservations/{uuid.uuid4()}/devices/{dut['id']}/cable-peer-names"
        )
        assert foreign.status_code == 404
        assert foreign.json() == {"detail": "Reservation not found"}
        assert (unknown.status_code, unknown.json()) == (404, foreign.json())
        assert switch["name"] not in foreign.text

        owner = await admin_client.get(path)
        assert owner.status_code == 200, owner.text
        assert owner.json()["peers"] == [{"device_id": switch["id"], "name": switch["name"]}]
    finally:
        if reservation_id:
            await _cancel(admin_client, reservation_id)
