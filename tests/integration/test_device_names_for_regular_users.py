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
that says what a port is connected to names every far end of the DUT, granted or not, and
says which of them the user may read (issue #2154, TOPO-CONN-15); on the granted switch's
own cables the two hidden devices have no name; and every hidden device stays as hidden
from them as before. A second test pins that the cable list names a switch only to
a user who holds a cable to it now: not one they have no cable to, and not one they were
cabled to before.

Self-seeding: a mock L1 driver and template, the two switches, the two DUTs (through
`fresh_devices`), the cables, and then a user group holding the session's non-admin user
and a device group granting it the first DUT and the first switch (cabling refuses a
cable between devices of different device groups, so the grant comes after the cables).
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


async def _cable(admin_client, dut_id: str, dut_port: str, switch_id: str, switch_port: str) -> str:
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
    return resp.json()["id"]


async def _cables(client, **params) -> list[dict]:
    resp = await client.get("/cabling/connections", params={"limit": 500, **params})
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


def _far_ends(cables: list[dict], device_id: str) -> dict[str, tuple]:
    """What a device's cables say of each far end: its port, name, and readability."""
    ends = {}
    for c in cables:
        far = "b" if c["device_a_id"] == device_id else "a"
        ends[c[f"device_{far}_id"]] = (
            c[f"port_{far}"],
            c[f"device_{far}_name"],
            c[f"device_{far}_visible"],
        )
    return ends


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
    # The granted switch reaches both hidden devices too.
    await _cable(admin_client, granted["id"], "p2", other_dut["id"], "eth0")
    await _cable(admin_client, ungranted["id"], "p2", granted["id"], "p3")
    await grant_to_user([dut["id"], granted["id"]])

    future_id = None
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

        # The Connected To column of the device page, the Inventory list, and the
        # Inventory tab: each far end by name, and which one the user may read.
        cables = await _cables(user_client, device_id=dut["id"])
        far_ends = _far_ends(cables, dut["id"])
        assert far_ends == {
            granted["id"]: ("p1", granted["name"], True),
            ungranted["id"]: ("p1", ungranted["name"], False),
            other_dut["id"]: ("eth2", other_dut["name"], False),
        }
        # Nothing else about a device comes with its name.
        assert {k for c in cables for k in c if k.startswith("device_")} == {
            f"device_{side}_{field}" for side in "ab" for field in ("id", "name", "visible")
        }

        # Behind the switch their group shares, the two hidden devices are not named, by
        # the switch's own cables or by any other row of the list (TOPO-CONN-15).
        behind = _far_ends(await _cables(user_client, device_id=granted["id"]), granted["id"])
        assert behind == {
            dut["id"]: ("eth0", dut["name"], True),
            other_dut["id"]: ("eth0", None, False),
            ungranted["id"]: ("p2", None, False),
        }
        admins = _far_ends(await _cables(admin_client, device_id=granted["id"]), granted["id"])
        assert admins == {
            dut["id"]: ("eth0", dut["name"], True),
            other_dut["id"]: ("eth0", other_dut["name"], True),
            ungranted["id"]: ("p2", ungranted["name"], True),
        }

        # The shared source asks the batch read for exactly what the list lacks: it
        # names the granted switch and leaves out the two devices the user may not see.
        lacking = sorted(far_ends.keys() - walked.keys())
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

        # An admin's cables name the same far ends, every one readable.
        admins = _far_ends(await _cables(admin_client, device_id=dut["id"]), dut["id"])
        assert {d: end[1:] for d, end in admins.items()} == {
            d: (end[1], True) for d, end in far_ends.items()
        }
    finally:
        if future_id:
            await _cancel(user_client, future_id)


async def test_the_cable_list_names_a_switch_only_to_a_user_cabled_to_it_now(
    admin_client, user_client, fresh_devices, two_switches, grant_to_user
):
    """TOPO-CONN-15: a name cannot be had by asking for a device's id. The user is cabled
    to one switch; the other is cabled only to a DUT that is not theirs."""
    dut, other_dut = await fresh_devices(2)
    mine, theirs = two_switches
    cable = await _cable(admin_client, dut["id"], "eth0", mine["id"], "p1")
    await _cable(admin_client, other_dut["id"], "eth0", theirs["id"], "p1")
    await grant_to_user([dut["id"]])

    async def names_answered(**params) -> set[str]:
        return {
            c[f"device_{side}_name"]
            for c in await _cables(user_client, **params)
            for side in ("a", "b")
        }

    assert await names_answered(device_id=mine["id"]) == {dut["name"], mine["name"]}
    # The other switch exists, has a cable, and is asked for by its id: nothing.
    assert await names_answered(device_id=theirs["id"]) == set()
    assert await names_answered(device_id=other_dut["id"]) == set()
    everything = await names_answered()
    assert mine["name"] in everything
    assert everything.isdisjoint({theirs["name"], other_dut["name"]})

    # Uncabled, the first switch is as unknown to them as the second.
    resp = await admin_client.delete(f"/cabling/connections/{cable}")
    assert resp.status_code == 204, resp.text
    assert await names_answered(device_id=mine["id"]) == set()
    assert mine["name"] not in await names_answered()
    for hidden in (mine, theirs):
        assert (await user_client.get(f"/inventory/devices/{hidden['id']}")).status_code == 404
        assert await _batch_names(user_client, [hidden["id"]]) == {}
